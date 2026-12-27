"""Only the assembled worker imports this module. One relay and one OS lock."""
import logging
import time

from app import pilot
from app.db import SessionLocal
from app.reception_v3.worker import Scheduler as Incumbent
from app.reception_pilot.worker import Scheduler as Candidate
from app.reception_pilot.service import RUN_RELEASE

logger = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, environment):
        if environment != 'live':
            raise ValueError('pilot_requires_live_scheduler')
        self.incumbent = Incumbent(environment)
        self.candidate = Candidate(environment, concurrency=2)
        self.next_sweep = 0
        self.sweep_after = 0

    def tick(self):
        self.incumbent.tick()
        try:
            if time.monotonic() >= self.next_sweep:
                with SessionLocal() as db:
                    next_id = pilot.sweep_page(db, RUN_RELEASE, self.sweep_after)
                    db.commit()
                    self.sweep_after = next_id
                self.next_sweep = time.monotonic() + 3
            self.candidate.tick()
        except Exception as exc:
            # Do not starve relay, receipts and the incumbent on a pilot error.
            logger.error("pilot_tick_failed code=%s", type(exc).__name__)

    def close(self):
        try:
            self.candidate.close()
        finally:
            self.incumbent.close()
