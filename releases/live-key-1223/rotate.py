"""Rotate one live 1.0 worker credential, keeping its pinned program and queue."""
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
TARGET = 949697
ENV = Path('/etc/china2go-ai/credentials/live-primary-20261223-0825.env')
DROP = Path('/etc/systemd/system/china2go-worker.service.d/live-primary.conf')
CONFIG = f'[Service]\nEnvironmentFile={ENV}\n'.encode()
PIN = sys.argv[1]
assert len(PIN) == 40 and PIN.isalnum()
HERE = Path(__file__).resolve().parent
ACTIVE = ROOT/'releases/ali-8457813e/releases/ali-1222'
prior = ROOT/'backups/ali-8457813e'
sys.path.insert(0, str(ACTIVE))
sys.argv[1:] = [LIVE, 'deploy']
import release as r

unit = r.unit
r.temp = 'china2go-worker-primary-' + PIN[:8]
r.back = r.base.BACK = ROOT/'backups'/('primary-' + PIN[:8])
sig = json.loads((prior/'progress.json').read_bytes())
assert sig['status'] == 'passed' and sig['commit'] == LIVE and sig['pid'] == TARGET
digest = sig['digest']
record = r.backend/'data/china2go-worker-march.json'


def fingerprint(raw):
    return hashlib.sha256(raw).hexdigest()[:12]


def key_for(pid):
    pairs = Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
    return [p.split(b'=', 1)[1] for p in pairs if p.startswith(b'DEEPSEEK_API_KEY=')]


def worker(pid, new):
    assert r.view(pid) == digest
    assert key_for(pid) == ([secret()] if new else [])


def secret():
    assert ENV.resolve() == ENV and ENV.stat().st_uid == 0 and ENV.stat().st_mode & 0o777 == 0o600
    raw = ENV.read_bytes()
    name, value = raw.strip().split(b'=', 1)
    assert name == b'DEEPSEEK_API_KEY' and fingerprint(value) == 'a30a0a9e65b7'
    assert raw == name + b'=' + value + b'\n'
    return value


def check_config(new):
    if new:
        assert DROP.read_bytes() == CONFIG and str(ENV) in r.prop(unit, 'EnvironmentFiles')
        r.dropins[DROP.name] = hashlib.sha256(CONFIG).hexdigest()
    else:
        assert not DROP.exists() and not r.prop(unit, 'EnvironmentFiles')
        r.dropins.pop(DROP.name, None)
    r.check_bindings(True)
    assert r.sha(r.drop) == 'e457534ffe0d530e1ef00f31993a764373d9da92ba5e4c14f9ab800e16009398'
    assert r.sha(r.backend/'.env') == shared


def install(new):
    if new:
        assert not DROP.exists()
        r.atomic(DROP, CONFIG)
    else:
        assert DROP.read_bytes() == CONFIG
        DROP.unlink()
    r.cmd('systemd-analyze', 'verify', unit+'.service')
    r.cmd('systemctl', 'daemon-reload')
    check_config(new)


def launch(mode, *command):
    args = ['systemd-run', '-p', 'User=china2go', '-p', 'Group=china2go',
            '-p', 'WorkingDirectory='+str(r.backend), '-p', 'BindReadOnlyPaths='+r.bindings(True)]
    if mode != 'old':
        secret()
        args += ['-p', 'EnvironmentFile='+str(ENV)]
    if mode == 'probe':
        args += ['--pipe', '--collect', '--wait', '-q', '-p', 'RuntimeMaxSec=70', '-p', 'MemoryMax=550M']
    else:
        args += ['--unit='+r.temp, '-p', 'KillSignal=SIGINT', '-p', 'KillMode=mixed',
                 '-p', 'TimeoutStopSec=300', '-p', 'SendSIGKILL=no', '-p', 'SuccessExitStatus=SIGINT',
                 '-p', 'MemoryMax=1250M']
    return r.cmd(*args, r.python, '-B', *command)


def probe(phase):
    # Use the production transport and require a true primary completion, not fallback.
    code = """
import os,json,hashlib
from app.config import settings as s
from app.model_metering import calls
from app.model_transport import _post_with_deadline,gemini_available
assert s.deepseek_base_url.rstrip('/')=='https://api.deepseek.com' and s.deepseek_model=='deepseek-flash'
assert hashlib.sha256(s.deepseek_api_key.encode()).hexdigest().startswith('a30a0a9e65b7')
assert gemini_available() and s.gemini_model=='qwen-plus'
calls.set([])
p={'model':s.deepseek_model,'messages':[{'role':'user','content':'Reply only OK'}],
   'thinking':{'type':'disabled'},'max_tokens':16,'stream':True,'stream_options':{'include_usage':True}}
resp=_post_with_deadline(p,36)
assert resp.status_code==200 and 'OK' in resp.json()['choices'][0]['message']['content'].upper()
a,=calls.get()
assert a['status']=='completed' and a['provider']=='deepseek' and not a.get('fallback_reason')
print(json.dumps(dict(provider=a['provider'],model=s.deepseek_model,ms=a['duration_ms'],http=resp.status_code,
                      standby_model=s.gemini_model)))
"""
    result = json.loads(launch('probe', '-c', code).splitlines()[-1])
    r.log(probe=phase, **result)


def switch(db, new):
    old = r.pid(unit)
    assert r.ownership(old) and not r.pid(r.temp)
    if new:
        assert old == TARGET
    worker(old, not new)
    check_config(not new)
    tmp = r.backend/'data'/(r.temp+'.json')
    launch('new' if new else 'old', str(r.ctx/'standby.py'), 'live', '--ready', str(tmp))
    standby = r.pid(r.temp)
    assert standby > 0
    try:
        r.ready(tmp, standby, r.runtime)
        worker(standby, new)
        assert r.pid(unit) == old and r.ownership(old)
        install(new)
        with r.monitor():
            # Reporting finishes before SIGINT; executor shutdown waits for in-flight work.
            r.drain(db, old, standby, digest, digest, True)
            r.ready(tmp, standby, r.runtime, True)
            assert r.ownership(standby)
            r.log(standby_active=standby, old_result=r.prop(unit, 'Result'))
            r.cmd('systemctl', 'start', unit)
            final = r.pid(unit)
            r.ready(record, final, r.runtime)
            worker(final, new)
            assert r.ownership(standby) and r.pid(r.temp) == standby
            r.stop(r.temp, standby)
            r.ready(record, final, r.runtime, True)
            assert r.ownership(final) and r.prop(unit, 'Result') == 'success'
            r.log(active=final, credential_changed=new)
            r.heartbeat(db, time.time())
    except Exception:
        if r.pid(unit) == old and r.ownership(old):
            if DROP.exists() == new:
                install(not new)
            if r.pid(r.temp) == standby:
                r.stop(r.temp, standby)
        elif r.pid(r.temp) == standby and r.ownership(standby):
            if r.pid(unit):
                r.stop(unit, r.pid(unit))
            install(not new)
            r.cmd('systemctl', 'start', unit)
            restored = r.pid(unit)
            r.ready(record, restored, r.runtime)
            worker(restored, not new)
            r.stop(r.temp, standby)
            r.ready(record, restored, r.runtime, True)
            assert r.ownership(restored)
            r.heartbeat(db, time.time())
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
    for path, expected in ((HERE, PIN), (ACTIVE, LIVE)):
        assert r.cmd('git','-C',str(path),'rev-parse','HEAD') == expected
        assert not r.cmd('git','-C',str(path),'status','--porcelain','--untracked-files=no')
    r.readiness()
    check_config(False)
    assert r.pid(unit) == TARGET
    worker(TARGET, False)
    secret()
    r.cmd('nginx','-t')
    before = inventory('before')
    shutil.copy2(prior/'assets.json', r.back/'assets.json')
    r.log(app=LIVE, operations=PIN, pid=TARGET, prepared=True)
    probe('before')
    r.isolated('registered')
    r.check('before')
    r.readiness()
    try:
        switch(db, True)
        r.readiness()
        check_config(True)
        worker(r.pid(unit), True)
        probe('after')
        r.isolated('live')
        r.check('after')
        after = inventory('after')
        for k in ('nginx','tunnel','files','schema','settings','api_pid','assets'):
            assert after[k] == before[k], k
        for u in ('china2go-playground','china2go-api'):
            assert before['units'][u] == after['units'][u] and r.view(r.pid(u)) == r.SHARED
        assert r.ownership(r.pid(unit))
        r.heartbeat(db, time.time())
        r.log(status='passed', app=LIVE, operations=PIN, pid=r.pid(unit), backlog=r.backlog(db),
              heartbeat=r.live_beat(db), unchanged_files=len(after['files']))
    except Exception:
        if DROP.exists() and r.pid(unit) and r.ownership(r.pid(unit)) and not r.pid(r.temp):
            r.log(rollback=True)
            switch(db, False)
        if not DROP.exists() and r.ownership(r.pid(unit)):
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
