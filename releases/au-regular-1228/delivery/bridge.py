"""AU-only market/worker handover. The active worker releases its OS lock after draining."""
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys

ROOT = Path('/opt/china2go-ai')
BACK = ROOT/'backend'
HERE = Path(__file__).resolve().parent
SCRIPTS = ROOT/'releases/pilot-au-f58db2caf8eb/source/scripts'
sys.path[:0] = [str(HERE), str(SCRIPTS), str(BACK)]

import guard
from guard import require, prior
import pilot_shared_rollout as s
import publication
from app import pilot, pilot_market, pilot_worker, live_reply, live_reply_worker
from app.db import SessionLocal, engine
from app.models import InboxBinding
from app.reception_pilot import service, pilot_config, markets, requested_material
from app.reception_v3 import runtime, skills as incumbent
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

DATABASE = prior.audit.DATABASE


def probe(db, revision, before, pin):
    live_reply.assert_worker_ready(db)
    live_reply.assert_armed(db)
    params = pilot_config.settings
    require(live_reply_worker.Scheduler is pilot_worker.Scheduler and service.RUN_RELEASE == guard.release(revision)
            and params.deepseek_model in ('deepseek-flash', 'deepseek-v4-flash') and params.deepseek_api_key
            and not params.gemini_fallback_enabled and not params.reception_route_understanding_enabled, 'engine')
    require(Path(pilot_market.__file__).samefile(Path(os.environ['CHINA2GO_PILOT_BUNDLE'])/'backend/app/pilot_market.py')
            and Path('app/jiangnan/route-package.json').is_file(), 'asset_identity')
    inbox = db.get(InboxBinding, 4)
    require(inbox and inbox.tenant_id == 1 and inbox.chatwoot_inbox_id == 150774
            and inbox.ai_enabled and inbox.status == 'active', 'binding')
    source = db.connection().connection.driver_connection
    n = guard.check_rows(source, expected=before)
    raw = pilot.read(db)
    cfg = pilot.current(raw)
    require(cfg and cfg.status == 'running' and cfg.release == prior.OWNER_RELEASE
            and cfg.binding_id == 4 and cfg.tenant_id == 1 and cfg.inbox_id == 150774 and cfg.account_id == 180474,
            'inactive_page')
    products = guard.INFO['rates'] + (guard.INFO['regular'] if revision == 2 else [])
    plan = publication.preview(db, inbox, products, guard.INFO['rates'], guard.offer(revision))
    pilot_market._check_assets(plan)
    projection = raw if before == revision else publication.planned_batch(raw, revision, plan['digest'])
    require(pilot.execution_matches(pilot.current(projection), service.RUN_RELEASE)
            and os.environ[prior.ENV] == guard.grant(revision), 'execution_mismatch')
    if before == revision:
        require(pilot_market.authorized(db, inbox, cfg)
                and all(pilot_market.authorized(db, inbox, cfg, row) for row in publication.sessions(db, cfg)),
                'member_authority')
    if revision == 2:
        records = markets.for_market('au_page')['products']
        for key in guard.INFO['regular']:
            p = records[key]
            require(p.get('regular_service',{}).get('fare_status')=='pending_confirmation'
                    and not p.get('fare_scope') and not p.get('price_revision'), 'regular_rate')
            for lang in ('zh-Hans', 'zh-Hant', 'en'):
                route_text, scope = requested_material._itinerary(p, lang)
                require(scope in ('daily','qualified_days'), 'route_scope')
                require('D1' in route_text and 'D'+str(p['days']) in route_text, 'route_days')
    current = set(incumbent.compile_skills(db)['routes'])
    require({'jiangnan_micro_5d', *guard.INFO['rates']} <= current, 'lost_incumbent_product')
    if before != revision:
        import rehearse
        require(rehearse.run(source, pin, revision, before, plan) == n, 'planned_owner_mismatch')
    return dict(ok=True, revision=revision, previous=before, workers=service.RUN_RELEASE,
                members=n, products=len(products), priced=len(plan['shared_rates']))


def readonly(pin, revision, before):
    ro = create_engine('sqlite://', creator=lambda:sqlite3.connect(
        DATABASE.as_uri()+'?mode=ro', uri=True, timeout=4))
    with Session(ro, autoflush=False) as db:
        db.connection().exec_driver_sql('PRAGMA query_only=ON')
        db.connection().exec_driver_sql('BEGIN')
        require(db.connection().exec_driver_sql('PRAGMA query_only').scalar()==1, 'not_readonly')
        result = probe(db, revision, before, pin)
        db.rollback()
    ro.dispose()
    return result


def transition(pin, revision, before):
    # One short, serializable publication. A later webhook is processed in
    # the new worker. No replacement of the DB, customer events or tasks.
    with SessionLocal() as db:
        db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        conn = db.connection().connection.driver_connection
        n = guard.check_rows(conn, expected=before)
        require(prior.idle(conn), 'inflight_au')
        inbox = db.get(InboxBinding, 4)
        products = guard.INFO['rates'] + (guard.INFO['regular'] if revision == 2 else [])
        plan = publication.preview(db, inbox, products, guard.INFO['rates'], guard.offer(revision))
        raw = pilot.read(db)
        require(before == revision - 1 and n == publication.apply(db, inbox, raw, revision, plan, pin),
                'member_count')
        require(guard.check_rows(conn, expected=revision) == n and prior.idle(conn), 'post_revision')
        db.commit()


def serve(pin, revision, before):
    require(revision in (2,3) and before == revision-1, 'transition')
    signal.signal(signal.SIGINT, signal.default_int_handler)
    readonly(pin, revision, before)

    def ready(state):
        temp = s.READY.with_suffix('.tmp')
        temp.write_text(json.dumps(dict(pid=os.getpid(), state=state, runtime_sha256=s.sha(Path(runtime.__file__)))))
        os.replace(temp, s.READY)

    def own():
        fd = (BACK/'data/live-reply.lock').open('a+b')
        fcntl.flock(fd, fcntl.LOCK_EX)
        transition(pin, revision, before)
        ready('active')
        return fd

    live_reply_worker.acquire_lock = own
    live_reply_worker.reporting_tick = lambda *a: None
    ready('prepared')
    live_reply_worker.run()


if __name__ == '__main__':
    mode, pin, rev, previous = sys.argv[1:]
    require(__debug__ and os.geteuid()!=0 and os.getcwd()==str(BACK) and sys.flags.isolated
            and sys.dont_write_bytecode and re.fullmatch('[a-f0-9]{40}',pin)
            and Path(engine.url.database).samefile(DATABASE)
            and HERE.parents[2] == ROOT/'releases'/('pilot-au-'+pin[:12]), 'bridge_environment')
    if mode == 'probe':
        print(json.dumps(readonly(pin,int(rev),int(previous))))
    else:
        require(mode=='bridge','not_bridge')
        serve(pin,int(rev),int(previous))
