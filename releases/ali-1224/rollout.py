"""Guarded worker-only 1.0 release. Credentials, shared app and database are preserved."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time

if not __debug__ or os.geteuid() != 0:
    raise RuntimeError("Run as root with assertions enabled")

ROOT = Path('/opt/china2go-ai')
LIVE = '8457813ecb5f236c7167bb77986880995ebd2a6c'
APP = '290713465368ffc283ef255fe4edc9f2ce4326ea'
RESTORE = '018d8d5ee93086915289ab87be9ee050081355df'
TARGET = 968938
ENV = Path('/etc/china2go-ai/credentials/live-primary-restore-018d8d5e.env')
DROP = Path('/etc/systemd/system/china2go-worker.service.d/live-primary.conf')
CONFIG = f'[Service]\nEnvironmentFile={ENV}\n'.encode()
REC = ROOT/'releases/recovery-29071346/releases/recovery-1223'
PIN, MODE = sys.argv[1:]
assert MODE in ('preflight', 'deploy')
assert len(PIN) == 40 and all(c in '0123456789abcdef' for c in PIN)
HERE = Path(__file__).resolve().parent
assert HERE == ROOT/'releases'/('ali24-'+PIN[:8])/'releases/ali-1224'
ACTIVE = ROOT/'releases/ali-8457813e/releases/ali-1222'
prior = ROOT/'backups/restore-018d8d5e'
import assemble
sys.path.insert(0, str(ACTIVE))
sys.argv[1:] = [LIVE, 'deploy']
import release as r

unit = r.unit
r.temp = 'china2go-worker-ali24-' + PIN[:8]
dest = ROOT/'backups'/('ali24-' + PIN[:8])
pre = dest.with_name(dest.name + '-test')
r.back = r.base.BACK = pre if MODE == 'preflight' else dest
sig = json.loads((prior/'progress.json').read_bytes())
assert sig['status'] == 'passed' and sig['operations'] == RESTORE and sig['pid'] == TARGET and sig['app'] == APP
recovery = json.loads((ROOT/'backups/recovery-29071346/progress.json').read_bytes())
assert recovery['status'] == 'passed' and recovery['commit'] == APP and recovery['digest'] == sig['digest']
previous = json.loads((REC/'manifest.json').read_bytes())
assert all(sig['digest'][n] == v for n, v in previous.items())
OLD_MOUNTS = {**r.MOUNTS, **{n:ACTIVE/path for n,path in r.CHANGES.items()},
              **{n:REC/'built'/n for n in previous}}
assert set(OLD_MOUNTS) == set(sig['digest'])
manifest = json.loads((HERE/'manifest.json').read_bytes())
assert 'reception_v3/runtime.py' in manifest
for n in manifest:
    path = r.app/n
    assert n.startswith('reception_v3/') and not set(' :\n\t%').intersection(n)
    assert path.resolve() == path and path.is_file(), n
# Include formerly unmounted files in the protected snapshot and rollback checks.
extra = {n:r.sha(r.app/n) for n in manifest if n not in OLD_MOUNTS}
old = {**sig['digest'], **extra}
candidate = {**old, **manifest}
NEW_MOUNTS = {**OLD_MOUNTS, **{n:HERE/'built'/n for n in manifest}}
RECOVERY_DROP = DROP.parent/'zz-recovery.conf'
OVERLAY = DROP.parent/'zzz-ali24.conf'
record = r.backend/'data/china2go-worker-march.json'


def fingerprint(raw):
    return hashlib.sha256(raw).hexdigest()[:12]


def key_for(pid):
    pairs = Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
    return [p.split(b'=', 1)[1] for p in pairs if p.startswith(b'DEEPSEEK_API_KEY=')]


def bindings(new):
    files = NEW_MOUNTS if new else OLD_MOUNTS
    return ' '.join(f'{path}:{r.app/n}' for n,path in files.items())


def worker(pid, new):
    root = Path(f'/proc/{pid}/root')/str(r.app).lstrip('/')
    assert all(r.sha(root/k) == v for k,v in (candidate if new else old).items())
    assert key_for(pid) == [secret()]


def runtime(new):
    return (candidate if new else old)['reception_v3/runtime.py']


def secret():
    assert ENV.resolve() == ENV and ENV.stat().st_uid == 0 and ENV.stat().st_mode & 0o777 == 0o600
    raw = ENV.read_bytes()
    name, value = raw.strip().split(b'=', 1)
    assert name == b'DEEPSEEK_API_KEY' and fingerprint(value) == '10721281ca5c'
    assert raw == name + b'=' + value + b'\n'
    return value


def config():
    return ('[Service]\nBindReadOnlyPaths=\nBindReadOnlyPaths='+bindings(True)+'\n').encode()


def check_config(new):
    assert DROP.read_bytes() == CONFIG
    assert r.prop(unit,'EnvironmentFiles') == str(ENV)+' (ignore_errors=no)'
    assert RECOVERY_DROP.read_bytes() == ('[Service]\nBindReadOnlyPaths=\nBindReadOnlyPaths='+bindings(False)+'\n').encode()
    secret()
    assert r.sha(r.drop) == 'e457534ffe0d530e1ef00f31993a764373d9da92ba5e4c14f9ab800e16009398'
    names = set(r.dropins) | {r.drop.name, DROP.name, RECOVERY_DROP.name} | ({OVERLAY.name} if new else set())
    assert set(r.prop(unit,'DropInPaths').split()) == {str(DROP.parent/n) for n in names}
    assert all(r.sha(DROP.parent/n)==digest for n,digest in r.dropins.items())
    assert OVERLAY.exists() == new and (not new or OVERLAY.read_bytes() == config())
    assert all(r.sha(path)==old[n] for n,path in OLD_MOUNTS.items())
    assert all(r.sha(r.app/n)==v for n,v in extra.items())
    if new:
        assert all(r.sha(path)==candidate[n] for n,path in NEW_MOUNTS.items())
    actual = r.prop(unit,'BindReadOnlyPaths').split()
    assert sorted(x.removesuffix(':rbind') for x in actual) == sorted(bindings(new).split())
    assert r.sha(r.backend/'.env') == shared


def install(new):
    if new:
        assert not OVERLAY.exists()
        r.atomic(OVERLAY, config())
    else:
        assert OVERLAY.read_bytes() == config()
        OVERLAY.unlink()
    r.cmd('systemd-analyze', 'verify', unit+'.service')
    r.cmd('systemctl', 'daemon-reload')
    check_config(new)


def launch(new, mode, *command):
    secret()
    args = ['systemd-run', '-p', 'User=china2go', '-p', 'Group=china2go',
            '-p', 'WorkingDirectory='+str(r.backend), '-p', 'BindReadOnlyPaths='+bindings(new),
            '-p', 'EnvironmentFile='+str(ENV)]
    if mode == 'probe':
        args += ['--pipe', '--collect', '--wait', '-q', '-p', 'RuntimeMaxSec=70', '-p', 'MemoryMax=550M']
    else:
        args += ['--unit='+r.temp, '-p', 'KillSignal=SIGINT', '-p', 'KillMode=mixed',
                 '-p', 'TimeoutStopSec=300', '-p', 'SendSIGKILL=no', '-p', 'SuccessExitStatus=SIGINT',
                 '-p', 'MemoryMax=1250M']
    return r.cmd(*args, r.python, '-B', *command)


def isolated(phase):
    p = subprocess.run(['systemd-run','-q','--wait','--pipe','--collect','--uid=china2go',
        '-p','WorkingDirectory='+str(r.backend),'-p','BindReadOnlyPaths='+bindings(True),
        '-p','PrivateNetwork=yes','-p','RuntimeMaxSec=260','-p','MemoryMax=700M',
        r.python,'-B',str(HERE/'verify.py'),phase],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=290)
    (r.back/('isolated-'+phase+'.log')).write_bytes(p.stdout)
    p.check_returncode()
    assert b'PASS verified ali24' in p.stdout
    r.log(isolated='passed',phase=phase)


def drain(db, current, standby, new):
    def report():
        return db.execute('select refreshed_at,unixepoch()-unixepoch(refreshed_at) from bi_refresh where id=1').fetchone()
    assert report()[0]
    r.log(waiting_for_report=True,old=current,standby=standby)
    until = time.monotonic()+2400
    while time.monotonic()<until:
        _, age = report()
        if 0 <= age < 45 and not r.backlog(db) and not db.execute(
                "select 1 from automation_runs where id>(select max(id)-200 from automation_runs) "
                "and status in ('running','processing','leased','pending') limit 1").fetchone() and not db.execute(
                "select 1 from outbound_messages where id>(select max(id)-200 from outbound_messages) "
                "and status in ('sending','submitting') limit 1").fetchone():
            break
        time.sleep(.35)
    else:
        raise TimeoutError('BI/queue did not reach a safe drain point')
    assert r.pid(unit)==current and r.pid(r.temp)==standby and r.ownership(current)
    worker(current, not new)
    worker(standby, new)
    check_config(new)
    r.stop(unit,current)


def probe(phase):
    # Use the production transport and require a true primary completion, not fallback.
    code = """
import os,json,hashlib
from app.config import settings as s
from app.model_metering import calls
from app.model_transport import _post_with_deadline,gemini_available
assert s.deepseek_base_url.rstrip('/')=='https://api.deepseek.com' and s.deepseek_model=='deepseek-flash'
assert hashlib.sha256(s.deepseek_api_key.encode()).hexdigest().startswith('10721281ca5c')
assert gemini_available() and s.gemini_model=='qwen-plus'
calls.set([])
p={'model':s.deepseek_model,'messages':[{'role':'user','content':'Reply only OK'}],
   'thinking':{'type':'disabled'},'max_tokens':16,'stream':True,'stream_options':{'include_usage':True}}
import httpx
from decimal import Decimal
with httpx.Client(timeout=10,trust_env=False) as c:
    b=c.get('https://api.deepseek.com/user/balance',headers={'Authorization':'Bearer '+s.deepseek_api_key})
    b.raise_for_status()
    data=b.json()
    assert data['is_available'] and any(i['currency']=='CNY' and Decimal(i['total_balance'])>0 for i in data['balance_infos'])
resp=_post_with_deadline(p,36)
assert resp.status_code==200 and 'OK' in resp.json()['choices'][0]['message']['content'].upper()
a,=calls.get()
assert a['status']=='completed' and a['provider']=='deepseek' and not a.get('fallback_reason')
print(json.dumps(dict(provider=a['provider'],model=s.deepseek_model,ms=a['duration_ms'],http=resp.status_code,
                      standby_model=s.gemini_model)))
"""
    result = json.loads(launch(True,'probe', '-c', code).splitlines()[-1])
    r.log(probe=phase, **result)


def switch(db, new):
    old = r.pid(unit)
    assert r.ownership(old) and not r.pid(r.temp)
    if new:
        assert old == TARGET
    worker(old, not new)
    check_config(not new)
    tmp = r.backend/'data'/(r.temp+'.json')
    launch(new,'standby', str(r.ctx/'standby.py'), 'live', '--ready', str(tmp))
    standby = r.pid(r.temp)
    assert standby > 0
    try:
        assert r.ready(tmp, standby, runtime(new))['state']=='prepared'
        worker(standby, new)
        assert r.pid(unit) == old and r.ownership(old) and r.pid(r.temp) == standby
        install(new)
        with r.monitor():
            # Reporting finishes before SIGINT; executor shutdown waits for in-flight work.
            drain(db, old, standby, new)
            r.ready(tmp, standby, runtime(new), True)
            assert r.ownership(standby)
            r.log(standby_active=standby, old_result=r.prop(unit, 'Result'))
            r.cmd('systemctl', 'start', unit)
            final = r.pid(unit)
            assert r.ready(record, final, runtime(new))['state']=='prepared'
            worker(final, new)
            assert r.ownership(standby) and r.pid(r.temp) == standby
            r.stop(r.temp, standby)
            r.ready(record, final, runtime(new), True)
            assert r.ownership(final) and r.prop(unit,'ActiveState') == 'active' and r.prop(unit,'Result') == 'success'
            r.log(active=final, ali24=new)
            r.heartbeat(db, time.time())
    except Exception:
        if r.pid(unit) == old and r.ownership(old):
            if OVERLAY.exists() == new:
                install(not new)
            if r.pid(r.temp) == standby:
                r.stop(r.temp, standby)
        elif r.pid(r.temp) == standby and r.ownership(standby):
            if r.pid(unit):
                r.stop(unit, r.pid(unit))
            install(not new)
            r.cmd('systemctl', 'start', unit)
            restored = r.pid(unit)
            assert r.ready(record, restored, runtime(not new))['state']=='prepared'
            worker(restored, not new)
            r.stop(r.temp, standby)
            r.ready(record, restored, runtime(not new), True)
            assert r.ownership(restored)
            r.heartbeat(db, time.time())
        elif not r.pid(unit) and not r.pid(r.temp):
            if OVERLAY.exists() == new:
                install(not new)
            check_config(not new)
            r.cmd('systemctl','start',unit)
            restored=r.pid(unit)
            r.ready(record, restored, runtime(not new), True)
            worker(restored, not new)
            assert r.ownership(restored)
            r.heartbeat(db,time.time())
        raise


def inventory(phase):
    data = r.inventory()
    assert '127.0.0.1:8080' in data['nginx'] and '127.0.0.1:8000' in data['tunnel']
    assert 'ai.luoxuecong.asia' in data['nginx'] and 'api.luoxuecong.asia' in data['tunnel']
    data['worker_start'] = r.prop(unit, 'ExecMainStartTimestamp')
    (r.back/(phase+'.json')).write_text(json.dumps(data))
    return data


def assert_preserved(before, after):
    for k in ('nginx','tunnel','files','schema','settings','api_pid','assets'):
        assert after[k] == before[k], k
    for u in ('china2go-playground','china2go-api'):
        assert before['units'][u] == after['units'][u] and r.view(r.pid(u)) == r.SHARED
    assert r.ownership(r.pid(unit))


def run(db):
    assert db.execute('select version_num from alembic_version').fetchall() == [('a039_business_labels',)]
    assert db.execute('select id,base_url,account_id from chatwoot_connections').fetchall() == [(1,'https://app.chatwoot.com',180474)]
    for path, expected in ((HERE, PIN), (ACTIVE, LIVE), (REC, APP)):
        assert r.cmd('git','-C',str(path),'rev-parse','HEAD') == expected
        assert not r.cmd('git','-C',str(path),'status','--porcelain','--untracked-files=no')
    r.readiness()
    check_config(False)
    assert r.pid(unit) == TARGET
    worker(TARGET, False)
    r.cmd('nginx','-t')
    before = inventory('before')
    assert before['files'] == json.loads((prior/'after.json').read_bytes())['files']
    for path in (DROP, RECOVERY_DROP, r.drop):
        shutil.copy2(path, r.back/path.name)
    assets = json.loads((prior/'assets.json').read_bytes())
    assert [(a['key'],a['aid'],a['mid']) for a in assets] == [('ali15_kora_map_2d',346,353),('ali15_kora_north_wall',347,354)]
    for asset in assets:
        assert db.execute('select file_hash,available from material_assets where id=? and asset_key=?',
                          (asset['aid'],asset['key'])).fetchone() == (asset['hash'],1)
    shutil.copy2(prior/'assets.json', r.back/'assets.json')
    active = Path(f'/proc/{TARGET}/root')/str(r.app).lstrip('/')
    for n,expected in old.items():
        out = r.back/'previous'/n
        out.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(active/n,out)
        assert r.sha(out)==expected
    origin = dict(pid=TARGET, start=before['worker_start'], bindings=bindings(False), digest=old)
    (r.back/'old-worker.json').write_text(json.dumps(origin))
    r.log(app=APP, operations=PIN, pid=TARGET, prepared=True)
    if MODE=='preflight':
        os.umask(0o022)
        try:
            assert not (HERE/'built').exists()
            assert assemble.build(r.back/'previous', HERE/'built') == manifest
        finally:
            os.umask(0o077)
    else:
        assert json.loads((pre/'progress.json').read_text()) == dict(status='preflight_passed',commit=PIN,digest=candidate)
        assert json.loads((pre/'old-worker.json').read_text()) == origin
    assert all(r.sha(p)==candidate[k] for k,p in NEW_MOUNTS.items())
    isolated('registered')
    if MODE=='preflight':
        r.readiness()
        check_config(False)
        assert r.pid(unit) == TARGET
        worker(TARGET,False)
        r.log(status='preflight_passed',commit=PIN,digest=candidate)
        return
    probe('before')
    r.check('before')
    r.readiness()
    try:
        switch(db, True)
        r.readiness()
        check_config(True)
        worker(r.pid(unit), True)
        probe('after')
        isolated('live')
        r.check('after')
        after = inventory('after')
        assert_preserved(before, after)
        r.heartbeat(db, time.time())
        r.log(status='passed', base=APP, commit=PIN, digest=candidate, pid=r.pid(unit), backlog=r.backlog(db),
              heartbeat=r.live_beat(db), unchanged_files=len(after['files']))
    except Exception:
        if OVERLAY.exists() and r.pid(unit) and r.ownership(r.pid(unit)) and not r.pid(r.temp):
            r.log(rollback=True)
            switch(db, False)
        if not OVERLAY.exists() and r.ownership(r.pid(unit)):
            check_config(False)
            worker(r.pid(unit), False)
            r.check('after')
            assert_preserved(before,inventory('rolled-back'))
            r.heartbeat(db,time.time())
            r.log(status='rolled_back', pid=r.pid(unit))
        raise


os.umask(0o077)
with (ROOT/'deploy.lock').open('a') as lock, sqlite3.connect(
        'file:'+str(r.dbfile)+'?mode=ro', uri=True, isolation_level=None) as db:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    shared = r.sha(r.backend/'.env')
    r.back.mkdir(mode=0o700)
    run(db)
