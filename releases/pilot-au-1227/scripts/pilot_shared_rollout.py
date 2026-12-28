"""Live scheduler only. No changes to the API, web root, channel policy or shared source.
Initial activation is separate. A continuous replacement preserves one exact existing admission.
Run the pinned script with isolated Python inside a managed, bounded release unit.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import stage_pilot_worker as stage
from stage_pilot_worker import audit, require, read, save, ROOT

LIVE = 'china2go-worker'
BACK = audit.BACKEND
APP = BACK / 'app'
HOME = HERE.parents[1]
WORK = HOME / 'worker'
EVID = ROOT / 'backups' / HOME.name
RECORD = BACK / 'data/china2go-worker-march.json'
ENV = Path('/etc/china2go-ai/credentials/live-primary-restore-018d8d5e.env')
BOOT = ROOT / 'releases/contact-e0a9b040/releases/context-budget-20261126/worker_bootstrap.py'
PY = ROOT / 'venv/bin/python'
DROP = Path('/etc/systemd/system/china2go-worker.service.d/zzzzzzzz-au-shared.conf')
TEMP = 'china2go-au-bridge-' + HOME.name[-12:]
READY = BACK / 'data' / (TEMP + '.json')
NEW = f'{WORK}/backend/app:{APP}'
TEXT = (f'[Service]\nBindReadOnlyPaths=\nBindReadOnlyPaths={NEW}\n'
        f'Environment=CHINA2GO_PILOT_BUNDLE={WORK}\nEnvironment=PYTHONDONTWRITEBYTECODE=1\n').encode()


def run(*cmd, timeout=25):
    return stage.run(*cmd, timeout=timeout).decode().strip()


def prop(unit, field):
    return run('systemctl', 'show', unit, '--property=' + field, '--value')


def pid(unit):
    return int(prop(unit, 'MainPID') or 0)


def log(action, **info):
    event = dict(at=int(time.time()), action=action, **info)
    with (EVID / 'switch.jsonl').open('a') as out:
        out.write(json.dumps(event, sort_keys=True)+'\n')
        out.flush()
        os.fsync(out.fileno())
    print(json.dumps(event, sort_keys=True), flush=True)


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def previous():
    receipt = read(EVID/'receipt.json')
    if 'upgrade_from' not in receipt:
        return None
    if 'retained_authorization' in receipt:
        prior = stage.upgrade_module('continuous')
        require(receipt['retained_authorization'] == prior.AUTH and 'closed_authorization' not in receipt
                and receipt['previous_release'] == prior.PREVIOUS_RELEASE and receipt['existing_members'] >= prior.MIN_MEMBERS
                and receipt['active_members'] == receipt['existing_members'], 'continuous_receipt')
    else:
        prior = stage.upgrade_module(True)
        require(receipt['closed_authorization'] == prior.CLOSED, 'closed_receipt')
    require(receipt['upgrade_from']==prior.PIN
            and receipt['worker']['output_sha']==prior.AFTER and receipt['probe']['worker_release']==prior.RELEASE,
            'upgrade_receipt')
    return prior


def continuous(prior):
    return prior is not None and hasattr(prior, 'grant')


def drop_in(prior):
    if continuous(prior):
        return TEXT + f'Environment={prior.ENV}={prior.grant()}\n'.encode()
    return TEXT


def previous_drop(prior):
    previous = TEXT.replace(str(WORK).encode(), str(prior.PRE).encode())
    if continuous(prior):
        return previous + f'Environment={prior.ENV}={prior.previous_grant()}\n'.encode()
    return previous


def precheck(pin, expected):
    require(sys.flags.isolated and sys.dont_write_bytecode and __debug__ and os.geteuid() == 0, 'operator')
    require(audit.host_matches() and HOME == ROOT / 'releases' / ('pilot-au-' + pin[:12])
            and HERE == HOME / 'source/scripts' and not EVID.is_symlink(), 'scope')
    receipt = read(EVID/'receipt.json')
    require(receipt['pin'] == pin and receipt['state'] == 'staged_offline'
            and receipt['worker']['output_sha'] == expected and receipt['original_revision'] == audit.GUARD_REV,
            'pin')
    stage.source_pin(HOME/'source', pin, receipt['source_sha'])
    if prior := previous():
        prior.pinned(stage, HOME)
        require(stage.git('rev-parse','--verify',pin+'^1').decode().strip()==prior.PIN, 'upgrade_parent')
    audit.check_bundle(WORK, expected)
    require(stage.content_hash(HOME/'runtime') == receipt['installed_runtime_sha'], 'runtime')
    require(sha(BOOT) == '2088a25be327c912b65c4c3a3de2991044a2c0d33554a04810fa8119f17b560e', 'bootstrap')
    require(ENV.resolve() == ENV and ENV.stat().st_mode & 0o777 == 0o600 and ENV.stat().st_uid == 0
            and str(ENV) in prop(LIVE, 'EnvironmentFiles'), 'runtime_environment')
    require(str(BOOT) in prop(LIVE, 'ExecStart') and str(RECORD) in prop(LIVE, 'ExecStart')
            and prop(LIVE, 'TimeoutStopUSec') == '5min' and prop(LIVE, 'User') == 'china2go', 'unit')
    return receipt


def bridge():
    """Hold the same flock for the short bridge. Only defer the long BI scan."""
    require(os.geteuid() != 0 and os.getcwd() == str(BACK), 'bridge_user')
    sys.path.insert(0, str(BACK))
    from app import live_reply_worker, live_reply
    from app.db import SessionLocal, engine
    from app.reception_v3 import runtime
    import signal
    signal.signal(signal.SIGINT, signal.default_int_handler)
    require(Path(engine.url.database).samefile(audit.DATABASE), 'database')
    keep = stage.upgrade_module('continuous') if sys.argv[4:] == ['continuous'] else None
    with SessionLocal() as db:
        live_reply.assert_armed(db)
        if os.environ.get('CHINA2GO_PILOT_BUNDLE'):
            from app import pilot_worker
            from app.reception_pilot import service, pilot_config, skills, market_release
            from app.models import InboxBinding
            cfg = pilot_config.settings
            require(live_reply_worker.Scheduler == pilot_worker.Scheduler and service.RUN_RELEASE == sys.argv[2]
                    and cfg.deepseek_model in ('deepseek-flash', 'deepseek-v4-flash') and cfg.deepseek_api_key
                    and not cfg.gemini_fallback_enabled and not cfg.reception_route_understanding_enabled, 'candidate')
            release = market_release.Selection(inbox_binding_id=4, revision=0, market='au_page', locale='en',
                products=['peach_9d_2027', 'peach_11d_2027'], channels=[])
            inbox = db.get(InboxBinding, 4)
            require(inbox and inbox.tenant_id == 1 and inbox.chatwoot_inbox_id == 150774, 'binding')
            preview = market_release._prepare(inbox, release, skills.compile_skills(db))
            require(preview['shared_rates'] == release.products and preview['digest'] == sys.argv[3], 'market')
            if keep:
                from app import pilot
                cfg = pilot.current(pilot.read(db))
                require(cfg and cfg.status == 'running' and preview['digest'] == keep.OFFER, 'inactive_page')
                keep.check_rows(db.connection().connection.driver_connection)
                expected = {keep.RELEASE: keep.grant(), keep.PREVIOUS_RELEASE: keep.previous_grant()}
                require(cfg.release == keep.OWNER_RELEASE and service.RUN_RELEASE in expected
                        and pilot.execution_matches(cfg, service.RUN_RELEASE)
                        and os.environ.get(keep.ENV) == expected[service.RUN_RELEASE], 'wrong_execution')
    def ready(state):
        temp = READY.with_suffix('.tmp')
        temp.write_text(json.dumps(dict(pid=os.getpid(), state=state, runtime_sha256=sha(Path(runtime.__file__)))))
        os.replace(temp, READY)
    def own():
        fd = (BACK/'data/live-reply.lock').open('a+b')
        fcntl.flock(fd, fcntl.LOCK_EX)
        if keep:
            # Re-check after the old scheduler drained. A callback arriving in
            # the handover stays on the normal durable queue. A half-sent card
            # must never be resumed by an incompatible renderer.
            with sqlite3.connect(audit.DATABASE.as_uri() + '?mode=ro', uri=True, timeout=2) as conn:
                conn.execute('PRAGMA query_only=ON')
                conn.execute('BEGIN')
                keep.check_rows(conn)
                require(keep.no_inflight(conn), 'delivery_raced_handoff')
        ready('active')
        return fd
    live_reply_worker.acquire_lock = own
    live_reply_worker.reporting_tick = lambda *a: None
    ready('prepared')
    live_reply_worker.run()


def check_process(who, new):
    proc = Path('/proc') / str(who)
    app = proc / 'root' / str(APP).lstrip('/')
    require((proc / 'root' / str(audit.DATABASE).lstrip('/')).samefile(audit.DATABASE), 'mount_database')
    if new:
        desired = audit.source_inventory(WORK/'backend/app')
        require(app.samefile(WORK/'backend/app') and audit.source_inventory(app) == desired, 'app_overlay')
        paths = [(s.split()[4], s.split()[5]) for s in (proc/'mountinfo').read_text().splitlines()
                 if s.split()[4] == str(APP) or s.split()[4].startswith(str(APP)+'/')]
        require(len(paths) == 1 and paths[0][0] == str(APP) and 'ro' in paths[0][1].split(','), 'overlay_readonly')
        environ = (proc/'environ').read_bytes().split(b'\0')
        require(('CHINA2GO_PILOT_BUNDLE='+str(WORK)).encode() in environ, 'root')
        prior = previous()
        if continuous(prior):
            require([v for v in environ if v.startswith((prior.ENV + '=').encode())] ==
                    [(prior.ENV + '=' + prior.grant()).encode()], 'execution_env')
    elif prior := previous():
        prior.baseline_mount(who)
    else:
        require(audit.source_inventory(app) == (115, audit.GUARD_SOURCE)
                and audit.mounts_match(proc, read(audit.GUARD_RECEIPT/'progress.json')['digest'], count=19),
                'incumbent')
    line = ENV.read_bytes().strip()
    require(line.startswith(b'DEEPSEEK_API_KEY=') and line in (proc/'environ').read_bytes().split(b'\0'), 'profile')


def ready(unit, new, state, expected=0, seconds=52):
    path = RECORD if unit == LIVE else READY
    end = time.monotonic()+seconds
    while time.monotonic() < end:
        current = pid(unit)
        if expected:
            require(current == expected, 'pid_changed')
        if current and path.exists():
            data = read(path)
            if data['pid'] == current and data['state'] == state:
                check_process(current, new)
                require((state == 'active') == audit.owns_lock(current), 'lock_state')
                return current
        if prop(unit, 'ActiveState') in ('inactive', 'failed'):
            raise RuntimeError('scheduler_not_running')
        time.sleep(.25)
    raise TimeoutError('worker_not_ready')


def install(new):
    prior=previous()
    if prior:
        before, after=previous_drop(prior), drop_in(prior)
        if not new:
            before, after=after, before
        require(DROP.is_file() and not DROP.is_symlink() and DROP.read_bytes()==before, 'release_changed')
        candidate=DROP.with_suffix('.new-'+HOME.name)
        with candidate.open('xb') as out:
            out.write(after)
            out.flush()
            os.fsync(out.fileno())
        require(DROP.read_bytes()==before,'concurrent_mount_edit')
        os.replace(candidate,DROP)
    elif new:
        with DROP.open('xb') as f:
            f.write(TEXT)
            f.flush()
            os.fsync(f.fileno())
    else:
        require(DROP.is_file() and not DROP.is_symlink() and DROP.read_bytes() == TEXT, 'release_changed')
        DROP.unlink()
    run('systemctl', 'daemon-reload', timeout=45)
    expected = NEW if new else read(EVID/'incumbent.json')['mounts']
    require(prop(LIVE,'BindReadOnlyPaths').replace(':rbind','').split() == expected.split(), 'effective_mounts')


def stop(unit, who):
    require(pid(unit) == who and who > 1 and prop(unit, 'KillSignal') == '2'
            and prop(unit, 'SendSIGKILL') == 'no', 'refuse_wrong_stop')
    run('systemctl','stop',unit,timeout=315)
    require(not pid(unit) and not Path('/proc', str(who)).exists(), 'not_drained')


def idle(db, prior=None):
    if continuous(prior) and not prior.idle(db):
        return False
    return all(db.execute(sql).fetchone() is None for sql in [
        "select 1 from webhook_events where status in ('pending','retry','dead') limit 1",
        "select 1 from automation_runs where id > (select max(id)-300 from automation_runs) "
        "and status in ('running','leased','pending','processing') limit 1",
        "select 1 from outbound_messages where id > (select max(id)-300 from outbound_messages) "
        "and status in ('sending','submitting') limit 1"])


def quiet(a, b, reporting=True):
    # The live scheduler waits 60s *after* the previous reporting commit.
    # Never use its start time as proof of quiescence.
    prior = previous()
    end = time.monotonic() + (2350 if reporting else 75)
    with sqlite3.connect(audit.DATABASE.as_uri()+'?mode=ro', uri=True, timeout=1, isolation_level=None) as db:
        db.execute('PRAGMA query_only=ON')
        while time.monotonic() < end:
            age = db.execute("select unixepoch()-unixepoch(refreshed_at) from bi_refresh where id=1").fetchone()[0]
            if (not reporting or age is not None and 0 <= age <= 35) and idle(db, prior):
                if pid(LIVE) == a and pid(TEMP) == b and audit.owns_lock(a if reporting else b):
                    return
                raise RuntimeError('ownership_changed')
            time.sleep(.4)
    raise TimeoutError('no_quiet_window')


def prepare(new, receipt, digest):
    mounts = NEW if new else read(EVID/'incumbent.json')['mounts']
    properties = ('User=china2go', 'Group=china2go','WorkingDirectory='+str(BACK),
        'EnvironmentFile='+str(ENV), 'PrivateTmp=yes','NoNewPrivileges=yes','ProtectSystem=strict',
        'ReadWritePaths='+str(BACK/'data'), 'BindReadOnlyPaths='+mounts, 'KillSignal=SIGINT',
        'KillMode=mixed','SuccessExitStatus=SIGINT','SendSIGKILL=no','TimeoutStopSec=300',
        'Environment=PYTHONDONTWRITEBYTECODE=1','MemoryMax=1350M','TasksMax=100')
    release=receipt['probe']['worker_release']
    prior = previous()
    if new:
        properties += ('Environment=CHINA2GO_PILOT_BUNDLE='+str(WORK),)
        if continuous(prior):
            properties += (f'Environment={prior.ENV}={prior.grant()}',)
    elif prior:
        properties += ('Environment=CHINA2GO_PILOT_BUNDLE='+str(prior.PRE),)
        if continuous(prior):
            properties += (f'Environment={prior.ENV}={prior.previous_grant()}',)
        release=prior.PREVIOUS_RELEASE
    run('systemd-run','--collect','--quiet','--unit='+TEMP, *['-p'+p for p in properties],
        PY,'-IB',str(Path(__file__).resolve()),'bridge',release,digest, *(['continuous'] if continuous(prior) else []))
    return ready(TEMP,new,'prepared')


def switch(new, receipt, digest):
    incumbent = pid(LIVE)
    check_process(incumbent, not new)
    require(audit.owns_lock(incumbent) and not pid(TEMP), 'exclusive')
    changed = False
    try:
        standby = prepare(new, receipt, digest)
        log('prepared', pid=standby, new=new, previous=incumbent)
        install(new)
        changed = True
        quiet(incumbent,standby)
        check_process(incumbent, not new)
        check_process(standby, new)
        verify_others(receipt)
        require(sha(BOOT) == read(EVID/'incumbent.json')['bootstrap']
                and read(EVID/'incumbent.json')['env'] == sha(ENV), 'base_changed')
        if new:
            require(stage.process_sample()[0] == receipt['processes'], 'pid_drift')
            require(audit.check_bundle(WORK, receipt['worker']['output_sha']), 'bundle_drift')
        db_gate()
        quiet(incumbent, standby)
        log('draining', pid=incumbent)
        stop(LIVE, incumbent)
        ready(TEMP,new,'active',standby)
        log('bridge_active', pid=standby)
        run('systemctl','start',LIVE)
        final = ready(LIVE,new,'prepared')
        quiet(final, standby, reporting=False)
        stop(TEMP, standby)
        ready(LIVE,new,'active',final)
        log('active', pid=final, new=new)
        return final
    except BaseException as exc:
        log('handover_error', kind=type(exc).__name__)
        prior=previous()
        active = pid(LIVE)
        if active and active != incumbent and audit.owns_lock(active):
            # Do not revert the drop-in behind an already active new process.
            # Reverse through the same prepared, single-lock handoff instead.
            require(not pid(TEMP) and DROP.read_bytes() ==
                    (drop_in(prior) if new else previous_drop(prior)), 'live_reverse_scope')
            log('final_requires_reverse', pid=active)
            if new:
                switch(False, receipt, digest)
                verify_others(receipt)
                check_process(pid(LIVE), False)
            raise
        if prior:
            current=DROP.read_bytes()
            before,after=(previous_drop(prior),drop_in(prior)) if new else (drop_in(prior),previous_drop(prior))
            require(current in (before,after),'unrecognized_drop_in')
            if current==after:
                install(not new)
        elif changed or DROP.exists() == new:
            install(not new)
        active = pid(LIVE)
        other = pid(TEMP)
        if active == incumbent and audit.owns_lock(active):
            if other:
                stop(TEMP,other)
        elif other and audit.owns_lock(other):
            if active:
                stop(LIVE,active)
            run('systemctl','start',LIVE)
            restored = ready(LIVE,not new,'prepared')
            quiet(restored, other, reporting=False)
            stop(TEMP,other)
            ready(LIVE,not new,'active',restored)
        elif not active and not other:
            run('systemctl','start',LIVE)
            ready(LIVE,not new,'active')
        elif active and audit.owns_lock(active):
            # Already on the new worker. The caller uses the normal reverse handoff.
            log('final_requires_reverse',pid=active)
        require(audit.owns_lock(pid(LIVE)), 'operator_recovery_required')
        raise


def db_gate():
    r = audit.read_db(audit.DATABASE)
    prior = previous()
    checks = (audit._database_checks(r, continuous_admission=prior.guard) if continuous(prior)
              else audit._database_checks(r, closed_admission=prior.guard if prior else None))
    require(all(checks.values()) and not r['reused_external_inboxes'], 'unsafe_queue')
    require(r['unknown_receipts'] <= 16, 'new_unknown_delivery')


def verify_others(receipt):
    units = audit.units()
    require(all(units[k] == v for k,v in receipt['processes'].items() if k != LIVE), 'other_process_changed')
    old = read(audit.GUARD_RECEIPT / 'after.json')
    require(audit.shared_matches(ROOT, old['files']) == (True,791), 'shared_changed')
    require(audit.nginx_matches(old['nginx']) and audit.tunnel_matches(Path('/etc/cloudflared/config.yml').read_text())
            and Path('/etc/cloudflared/config.yml').read_text() == old['tunnel'], 'proxy_changed')
    for name in ('china2go-api','china2go-playground'):
        view = Path('/proc') / str(units[name]['pid']) / 'root' / str(APP).lstrip('/')
        require(audit.source_inventory(view) == (115,stage.SHARED),'other_view')
    for path in ('/v1/health', '/v1/health/ready'):
        require(json.loads(run('curl','--disable','--noproxy','*','-fsS','--max-time','6',
                    'http://127.0.0.1:8000'+path)).get('status') == 'ok','health')


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['verify','deploy','undo'])
    parser.add_argument('pin')
    parser.add_argument('expected')
    parser.add_argument('digest')
    a=parser.parse_args()
    os.umask(0o077)
    require(re.fullmatch('[0-9a-f]{64}',a.digest), 'review_pin')
    with (ROOT / 'deploy.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        receipt=precheck(a.pin,a.expected)
        prior = previous()
        if continuous(prior):
            require(a.digest == prior.OFFER, 'changed_offer')
        if a.action=='verify':
            if continuous(prior):
                require(DROP.read_bytes() == drop_in(prior) and not pid(TEMP), 'config_changed')
                prior.guard(audit.read_db(audit.DATABASE))
            verify_others(receipt)
            check_process(pid(LIVE),True)
            require(audit.owns_lock(pid(LIVE)), 'owner')
            log('verified', pid=pid(LIVE))
            return
        db_gate()
        if a.action=='deploy':
            prior=previous()
            if prior:
                require(not DROP.is_symlink() and DROP.read_bytes()==previous_drop(prior)
                        and max(DROP.parent.glob('*.conf'))==DROP,'config_collision')
            else:
                require(not DROP.exists() and not DROP.is_symlink()
                        and max(DROP.parent.glob('*.conf')).name < DROP.name,'config_collision')
            before,_,_=stage.evaluate_host(receipt['site_sha'],upgrade='continuous' if continuous(prior) else bool(prior))
            require(before['processes'] == receipt['processes'], 'old_pid_changed')
            if not (EVID/'incumbent.json').exists():
                save(EVID/'incumbent.json',dict(bootstrap=sha(BOOT),env=sha(ENV),
                    mounts=prop(LIVE,'BindReadOnlyPaths').replace(':rbind',''),
                    files={v:sha(Path(v)) for v in prop(LIVE,'DropInPaths').split()},
                    previous=before, target=a.pin, config=drop_in(prior).decode()))
            snap=read(EVID/'incumbent.json')
            require(snap['mounts'] == prop(LIVE,'BindReadOnlyPaths').replace(':rbind','')
                    and snap['files']=={v:sha(Path(v)) for v in prop(LIVE,'DropInPaths').split()},
                    'old_config_changed')
            if prior:
                require(snap['mounts']==f'{prior.PRE}/backend/app:{APP}' and a.digest==prior.OFFER,'scope_drift')
        else:
            require(DROP.read_bytes()==drop_in(prior), 'wrong_rollback')
        value = a.action == 'deploy'
        who = switch(value,receipt,a.digest)
        try:
            for _ in range(30):
                report=audit.read_db(audit.DATABASE)
                if report['heartbeats_s']['live-reply-worker'] < 3 and audit._database_checks(report)['heartbeats']:
                    break
                time.sleep(.6)
            else:
                raise RuntimeError('heartbeat')
            verify_others(receipt)
            check_process(who,value)
            if continuous(prior):
                prior.guard(report)
                require(DROP.read_bytes() == (drop_in(prior) if value else previous_drop(prior)), 'wrong_active_config')
            require(audit.owns_lock(who) and not pid(TEMP) and pid(LIVE)==who,'owner')
            log('verified',pid=who,new=value,heartbeats=report['heartbeats_s'])
        except BaseException:
            if value:
                switch(False,receipt,a.digest)
                verify_others(receipt)
            raise


if __name__=='__main__':
    bridge() if sys.argv[1:2]==['bridge'] else main()
