"""Restore the original funded 1.0 account. Keep the 29071346 mounts and shared files."""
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
TARGET = 961598
ENV = Path('/etc/china2go-ai/credentials/live-primary-20261223-0825.env')
DROP = Path('/etc/systemd/system/china2go-worker.service.d/live-primary.conf')
from dotenv import dotenv_values
APP = '290713465368ffc283ef255fe4edc9f2ce4326ea'
REC = ROOT/'releases/recovery-29071346/releases/recovery-1223'
PIN, = sys.argv[1:]
NEW = ENV.with_name('live-primary-restore-' + PIN[:8] + '.env')
AUTH = {False:'a30a0a9e65b7',True:'10721281ca5c'}
assert len(PIN) == 40 and PIN.isalnum()
HERE = Path(__file__).resolve().parent
ACTIVE = ROOT/'releases/ali-8457813e/releases/ali-1222'
prior = ROOT/'backups/ali-8457813e'
sys.path.insert(0, str(ACTIVE))
sys.argv[1:] = [LIVE, 'deploy']
import release as r

unit = r.unit
r.temp = 'china2go-worker-restore-' + PIN[:8]
r.back = r.base.BACK = ROOT/'backups'/('restore-' + PIN[:8])
base = ROOT/'backups/recovery-29071346'
sig = json.loads((base/'progress.json').read_bytes())
assert sig['status']=='passed' and sig['commit']==APP and sig['pid']==TARGET
digest = sig['digest']
manifest = json.loads((REC/'manifest.json').read_bytes())
assert all(digest[n]==v for n,v in manifest.items())
mounts = {**r.MOUNTS, **{n:ACTIVE/path for n,path in r.CHANGES.items()},
          **{n:REC/'built'/n for n in manifest}}
assert set(mounts)==set(digest)
OVERLAY = DROP.parent/'zz-recovery.conf'
record = r.backend/'data/china2go-worker-march.json'


def fingerprint(raw):
    return hashlib.sha256(raw).hexdigest()[:12]


def key_for(pid):
    pairs = Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
    return [p.split(b'=', 1)[1] for p in pairs if p.startswith(b'DEEPSEEK_API_KEY=')]


def bindings():
    return ' '.join(f'{path}:{r.app/n}' for n,path in mounts.items())


def credential(new):
    p = NEW if new else ENV
    assert p.resolve()==p and p.stat().st_uid==0 and p.stat().st_mode & 0o777==0o600
    raw = p.read_bytes()
    name,value = raw.strip().split(b'=',1)
    assert name==b'DEEPSEEK_API_KEY' and fingerprint(value)==AUTH[new]
    assert raw==name+b'='+value+b'\n'
    return value


def prepare():
    assert NEW.parent.stat().st_uid==0 and NEW.parent.stat().st_mode & 0o777==0o700
    value = dotenv_values(r.backend/'.env',interpolate=False)['DEEPSEEK_API_KEY'].encode()
    assert fingerprint(value)==AUTH[True] and value!=credential(False)
    with NEW.open('xb') as f:
        f.write(b'DEEPSEEK_API_KEY='+value+b'\n')
        f.flush()
        os.fsync(f.fileno())
    assert credential(True)==value


def worker(pid,new):
    root=Path(f'/proc/{pid}/root')/str(r.app).lstrip('/')
    assert all(r.sha(root/k)==v for k,v in digest.items())
    assert key_for(pid)==[credential(new)]


def config(new):
    return f'[Service]\nEnvironmentFile={NEW if new else ENV}\n'.encode()


def check_config(new):
    assert DROP.read_bytes()==config(new)
    assert r.prop(unit,'EnvironmentFiles')==str(NEW if new else ENV)+' (ignore_errors=no)'
    assert r.sha(r.drop)=='e457534ffe0d530e1ef00f31993a764373d9da92ba5e4c14f9ab800e16009398'
    names=set(r.dropins)|{r.drop.name, DROP.name, OVERLAY.name}
    assert set(r.prop(unit,'DropInPaths').split())=={str(DROP.parent/n) for n in names}
    assert all(r.sha(DROP.parent/n)==h for n,h in r.dropins.items())
    assert OVERLAY.read_bytes()==('[Service]\nBindReadOnlyPaths=\nBindReadOnlyPaths='+bindings()+'\n').encode()
    assert all(r.sha(p)==digest[n] for n,p in mounts.items())
    actual=r.prop(unit,'BindReadOnlyPaths').split()
    assert sorted(x.removesuffix(':rbind') for x in actual)==sorted(bindings().split())
    assert r.sha(r.backend/'.env')==shared
    credential(new)


def install(new):
    assert DROP.read_bytes()==config(not new)
    credential(new)
    r.atomic(DROP, config(new))
    r.cmd('systemd-analyze','verify',unit+'.service')
    r.cmd('systemctl','daemon-reload')
    check_config(new)


def launch(new, mode, *command):
    credential(new)
    args = ['systemd-run', '-p', 'User=china2go', '-p', 'Group=china2go',
            '-p', 'WorkingDirectory='+str(r.backend), '-p', 'BindReadOnlyPaths='+bindings(),
            '-p', 'EnvironmentFile='+str(NEW if new else ENV)]
    if mode == 'probe':
        args += ['--pipe', '--collect', '--wait', '-q', '-p', 'RuntimeMaxSec=70', '-p', 'MemoryMax=550M']
    else:
        args += ['--unit='+r.temp, '-p', 'KillSignal=SIGINT', '-p', 'KillMode=mixed',
                 '-p', 'TimeoutStopSec=300', '-p', 'SendSIGKILL=no', '-p', 'SuccessExitStatus=SIGINT',
                 '-p', 'MemoryMax=1250M']
    return r.cmd(*args, r.python, '-B', *command)


def isolated(phase):
    p = subprocess.run(['systemd-run','-q','--wait','--pipe','--collect','--uid=china2go',
        '-p','WorkingDirectory='+str(r.backend),'-p','BindReadOnlyPaths='+bindings(),
        '-p','PrivateNetwork=yes','-p','RuntimeMaxSec=260','-p','MemoryMax=700M',
        r.python,'-B',str(REC/'verify.py'),phase],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=290)
    (r.back/('isolated-'+phase+'.log')).write_bytes(p.stdout)
    p.check_returncode()
    assert b'PASS verified recovery' in p.stdout
    r.log(isolated='passed',phase=phase)


def drain(db, current, standby, new):
    def report():
        return db.execute('select refreshed_at,unixepoch()-unixepoch(refreshed_at) from bi_refresh where id=1').fetchone()
    assert report()[0]
    r.log(waiting_for_report=True,old=current,standby=standby)
    until = time.monotonic()+2400
    while time.monotonic()<until:
        t, age = report()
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
from app.model_transport import _metered_attempt,gemini_available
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
resp=_metered_attempt(p,36,'deepseek')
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
        assert r.ready(tmp, standby, digest['reception_v3/runtime.py'])['state']=='prepared'
        worker(standby, new)
        assert r.pid(unit) == old and r.ownership(old)
        install(new)
        with r.monitor():
            # Reporting finishes before SIGINT; executor shutdown waits for in-flight work.
            drain(db, old, standby, new)
            r.ready(tmp, standby, digest['reception_v3/runtime.py'], True)
            assert r.ownership(standby)
            r.log(standby_active=standby, old_result=r.prop(unit, 'Result'))
            r.cmd('systemctl', 'start', unit)
            final = r.pid(unit)
            assert r.ready(record, final, digest['reception_v3/runtime.py'])['state']=='prepared'
            worker(final, new)
            assert r.ownership(standby) and r.pid(r.temp) == standby
            r.stop(r.temp, standby)
            r.ready(record, final, digest['reception_v3/runtime.py'], True)
            assert r.ownership(final) and r.prop(unit, 'Result') == 'success'
            r.log(active=final, restored_original_key=new)
            r.heartbeat(db, time.time())
    except Exception:
        if r.pid(unit) == old and r.ownership(old):
            if DROP.read_bytes()==config(new):
                install(not new)
            if r.pid(r.temp) == standby:
                r.stop(r.temp, standby)
        elif r.pid(r.temp) == standby and r.ownership(standby):
            if r.pid(unit):
                r.stop(unit, r.pid(unit))
            install(not new)
            r.cmd('systemctl', 'start', unit)
            restored = r.pid(unit)
            assert r.ready(record, restored, digest['reception_v3/runtime.py'])['state']=='prepared'
            worker(restored, not new)
            r.stop(r.temp, standby)
            r.ready(record, restored, digest['reception_v3/runtime.py'], True)
            assert r.ownership(restored)
            r.heartbeat(db, time.time())
        elif not r.pid(unit) and not r.pid(r.temp):
            if DROP.read_bytes()==config(new):
                install(not new)
            check_config(not new)
            r.cmd('systemctl','start',unit)
            restored=r.pid(unit)
            r.ready(record, restored, digest['reception_v3/runtime.py'], True)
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


def run(db):
    assert db.execute('select version_num from alembic_version').fetchall() == [('a039_business_labels',)]
    assert db.execute('select id,base_url,account_id from chatwoot_connections').fetchall() == [(1,'https://app.chatwoot.com',180474)]
    for path, expected in ((HERE,PIN), (ACTIVE,LIVE), (REC,APP)):
        assert r.cmd('git','-C',str(path),'rev-parse','HEAD') == expected
        assert not r.cmd('git','-C',str(path),'status','--porcelain','--untracked-files=no')
    r.readiness()
    check_config(False)
    assert r.pid(unit) == TARGET
    worker(TARGET, False)
    r.cmd('nginx','-t')
    before=inventory('before')
    assert before['files']==json.loads((base/'after.json').read_bytes())['files']
    shutil.copy2(prior/'assets.json', r.back/'assets.json')
    shutil.copy2(DROP,r.back/DROP.name)
    (r.back/'old-worker.json').write_text(json.dumps(dict(pid=TARGET,bindings=bindings(),digest=digest)))
    r.log(app=APP, operations=PIN, pid=TARGET, prepared=True)
    prepare()
    isolated('registered')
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
        for k in ('nginx','tunnel','files','schema','settings','api_pid','assets'):
            assert after[k] == before[k], k
        for u in ('china2go-playground','china2go-api'):
            assert before['units'][u] == after['units'][u] and r.view(r.pid(u)) == r.SHARED
        assert r.ownership(r.pid(unit))
        r.heartbeat(db, time.time())
        r.log(status='passed', app=APP, operations=PIN, digest=digest, pid=r.pid(unit), backlog=r.backlog(db),
              heartbeat=r.live_beat(db), unchanged_files=len(after['files']))
    except Exception:
        if DROP.read_bytes()==config(True) and r.pid(unit) and r.ownership(r.pid(unit)) and not r.pid(r.temp):
            r.log(rollback=True)
            switch(db, False)
        if DROP.read_bytes()==config(False) and r.ownership(r.pid(unit)):
            check_config(False)
            worker(r.pid(unit), False)
            r.check('after')
            r.log(status='rolled_back', pid=r.pid(unit))
        raise


os.umask(0o077)
with (ROOT/'deploy.lock').open('a') as lock, sqlite3.connect(
        'file:'+str(r.dbfile)+'?mode=ro', uri=True, isolation_level=None) as db:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    shared = r.sha(r.backend/'.env')
    r.back.mkdir(mode=0o700)
    run(db)
