"""Separate model and delivery pools; a slow customer never stops other timers."""
import logging
from concurrent.futures import ThreadPoolExecutor
from sqlalchemy import select
from sqlalchemy.orm.exc import StaleDataError
from app.automation_models import AutomationSession
from app.config import settings
from app.db import SessionLocal
from app.models import utcnow
from app.reception_v3 import service, LIVE_ENGINE

logger = logging.getLogger(__name__)


def clock_due(row, now):
    """Do not rewrite every idle conversation just to persist a ticking clock."""
    simulation = row.controls.get('simulation', {})
    value = service.state(row)
    # A pending evaluation has its own clock owner. Only dispatch actual
    # timers or the existing live hand-off cleanup on the delivery pool.
    if value.get('pending_event') and (value.get('handoff') or row.controls.get('human')):
        return True
    current = service.date(service.clock_at(row, now))
    timers = [value.get(k) for k in ('delivery_due_at', 'intake_deadline', 'next_check_at')]
    timers.extend([(value.get('interaction_pending') or {}).get('due_at'), simulation.get('end_virtual_at')])
    return any(service.date(t) <= current for t in timers if t)


def model_turn(session_id, environment):
    with SessionLocal() as db:
        return service.tick(db, session_id=session_id, model_only=True, environment=environment)


def delivery_turn(session_id, environment):
    for attempt in range(3):
        try:
            with SessionLocal() as db:
                row = db.get(AutomationSession, session_id)
                if not row or row.environment != environment:
                    return
                if environment == 'live':
                    if row.engine_version != LIVE_ENGINE:
                        return
                    if LIVE_ENGINE == 'pilot3':
                        from app.pilot import valid
                        if not valid(db, row, service.RUN_RELEASE):
                            return
                service.advance(row, deliver=environment == 'playground')
                db.commit()
                if environment == 'live':
                    from app.reception_v3.live import deliver_one
                    deliver_one(db, row)
                return
        except StaleDataError:
            if attempt == 2:
                raise


class Scheduler:
    def __init__(self, environment, concurrency=None):
        self.environment = environment
        self.capacity = concurrency or settings.live_reply_concurrency
        self.models = ThreadPoolExecutor(max_workers=self.capacity, thread_name_prefix='v3-model')
        self.delivery = ThreadPoolExecutor(max_workers=max(2, self.capacity), thread_name_prefix='v3-delivery')
        self.model_jobs, self.delivery_jobs = {}, {}

    @staticmethod
    def collect(jobs):
        for key, future in list(jobs.items()):
            if future.done():
                del jobs[key]
                try:
                    future.result()
                except Exception:
                    logger.exception('v3_task_failed session=%s', key)

    def tick(self):
        self.collect(self.model_jobs)
        self.collect(self.delivery_jobs)
        with SessionLocal() as db:
            # Poll only scheduling metadata. Loading complete histories here
            # retained large read snapshots and copied GBs on every tick.
            rows = db.execute(select(AutomationSession.id, AutomationSession.controls,
                AutomationSession.virtual_now).where(AutomationSession.environment == self.environment,
                AutomationSession.engine_version == (LIVE_ENGINE if self.environment == 'live' else 'v3')
            ).order_by(AutomationSession.due_at, AutomationSession.id)).all()
            now = utcnow()
            for row in rows:
                if row.controls.get('simulation', {}).get('status') != 'running':
                    continue
                if row.id not in self.delivery_jobs and clock_due(row, now):
                    self.delivery_jobs[row.id] = self.delivery.submit(delivery_turn, row.id, self.environment)
                value = service.state(row)
                if (row.id not in self.model_jobs and len(self.model_jobs) < self.capacity
                    and value.get('pending_event') and not value.get('failed_event')
                    and value.get('delivery_kind') != 'opening'
                    and (not value.get('retry_at') or service.date(value['retry_at']) <= service.date(utcnow()))
                    and (not value.get('model_not_before') or service.date(value['model_not_before']) <= service.date(utcnow()))):
                    self.model_jobs[row.id] = self.models.submit(model_turn, row.id, self.environment)

    def close(self):
        self.models.shutdown(wait=True)
        self.delivery.shutdown(wait=True)
