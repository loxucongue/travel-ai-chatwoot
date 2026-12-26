"""Guarded guard release for the 1.0 worker. Credentials, shared app and database are preserved."""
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
ALI24 = '00707cacc0b0983fbae6cce75ab3dbc1383be7c9'
ALI25 = '9c1958a823856bbf58dcc1fb40c4d2e74b76807c'
BUDGET25 = '3cbe2bdcba2e5f62c36c7b79374330a3ca0e589a'
STAGE25 = 'f3b5af977e0f113c3ac3a4a29497d2966de98052'
QUOTE26 = '9e2cbb0f1f273ca24e64e895cec4fd7d619c9c04'
MONTH26 = 'fd6285ae48c79bc7c2b6142c6e93eaa1328fbbf9'
BASE = 'd680c17fe52f7079042d43c395bcb07cba2aed68'
ATTEMPT = 'd3af281f8475c97e1dab1c39d3480911afcecc9c'
recovery_dir = ROOT/'backups'/('guard26-'+ATTEMPT[:8])
reverted = json.loads((recovery_dir/'progress.json').read_bytes())
assert reverted['status']=='rolled_back' and reverted['pid'] > 1
TARGET = reverted['pid']
# These files were previously read from the shared app. Only the worker
# gets private bindings. Check their original bytes on every other service.
FOLLOWUP = 'reception_v3/human_followup.py'
NEWLY_BOUND = {
    FOLLOWUP: "98141191b387d8c35013a8959954811efc659eb3e79846f852d29f6b640ee80c",
    "business_labels.py": "e224c381fc5bf2f73798df200f8c81287679407a7c23c9cc79ecbb002fc80f7a",
    "conversation_labels.py": "c3992090209e4d6d82faa480bb263e67976de376763660faba9f558a6df4ccad",
    "delivery_status.py": "e0f8d2a3451d701a785784e74db9e581d25f02fad2c5617b304b92d98533ebde",
    "engagement_labels.py": "938353427fcac181a3b18ecfebb67dba6b77b455865ee86ca42780b6f06db42d",
    "handoff_text.py": "522fcc54e486543f4746ec9d4593b548490cff1ab6e92cb901ed8770527aff05",
    "live_reply_worker.py": "618be8ceb4f6ac0368c54ace20b89cb01383ef8fc2a88dc8f2c5af25c8b0cac1",
    "unknown_delivery.py": "1dbe4af46c4f56612d33a5f68411ba249697b9d1079b21f97f9772f225e9e5ff"
}
SHARED_PATHS = {
    **NEWLY_BOUND,
    'live_reply.py': '0c17f02a983b8de3635a234ca140cc11ffabae268224443d722124bb0fef7cbd',
    'webhook_recovery.py': '8d2076fa6df690de361aa90368a4d332558d0a26d54e06797eb6e8dcfb4b95bf',
    'reception_v3/live.py': 'b400651f42f4ce7a584f2d6bf2180f86b5e02ae163638cfb3eca79c461ad3312',
}
EXPECTED_CHANGES = {
    *NEWLY_BOUND,
    'notification_dispatch.py',
    'reception_v3/live.py',
    'reception_v3/runtime.py',
    'reception_v3/service.py',
}
ENV = Path('/etc/china2go-ai/credentials/live-primary-restore-018d8d5e.env')
DROP = Path('/etc/systemd/system/china2go-worker.service.d/live-primary.conf')
CONFIG = f'[Service]\nEnvironmentFile={ENV}\n'.encode()
REC = ROOT/'releases/recovery-29071346/releases/recovery-1223'
LAST = ROOT/'releases/ali24-00707cac/releases/ali-1224'
PIN, MODE = sys.argv[1:]
assert MODE in ('preflight', 'deploy')
assert len(PIN) == 40 and all(c in '0123456789abcdef' for c in PIN)
HERE = Path(__file__).resolve().parent
assert HERE == ROOT/'releases'/('guard26-'+PIN[:8])/'releases/guard-1226'
ACTIVE = ROOT/'releases/ali-8457813e/releases/ali-1222'
CURRENT = ROOT/'releases/ali25-9c1958a8/releases/ali-1225'
BUDGET = ROOT/'releases/budget25-3cbe2bdc/releases/budget-1225'
STAGE = ROOT/'releases/stage25-f3b5af97/releases/stage-1225'
QUOTE = ROOT/'releases/quote26-9e2cbb0f/releases/quote-1226'
MONTH = ROOT/'releases/month26-fd6285ae/releases/month-1226'
ADVISOR = ROOT/'releases/advisor26-d680c17f/releases/advisor-1226'
prior = ROOT/'backups/advisor26-d680c17f'
import assemble
assert Path(assemble.__file__).resolve() == HERE/'assemble.py'
sys.path.insert(0, str(ACTIVE))
# The pinned helper parses arguments on import. Preserve the requested mode
# and restore our arguments before entering the guard release.
sys.argv[1:] = [LIVE, MODE]
try:
    import release as r
finally:
    sys.argv[1:] = [PIN, MODE]
assert Path(r.__file__).resolve() == ACTIVE/'release.py'

unit = r.unit
r.temp = 'china2go-worker-guard26-' + PIN[:8]
dest = ROOT/'backups'/('guard26-' + PIN[:8])
pre = dest.with_name(dest.name + '-test')
r.back = r.base.BACK = pre if MODE == 'preflight' else dest
restored = json.loads((ROOT/'backups/restore-018d8d5e/progress.json').read_bytes())
assert restored['status'] == 'passed' and restored['operations'] == RESTORE and restored['app'] == APP
recovery = json.loads((ROOT/'backups/recovery-29071346/progress.json').read_bytes())
assert recovery['status'] == 'passed' and recovery['commit'] == APP and recovery['digest'] == restored['digest']
previous = json.loads((REC/'manifest.json').read_bytes())
assert all(restored['digest'][n] == v for n, v in previous.items())
REC_MOUNTS = {**r.MOUNTS, **{n:ACTIVE/path for n,path in r.CHANGES.items()},
              **{n:REC/'built'/n for n in previous}}
assert set(REC_MOUNTS) == set(restored['digest'])


def layer(folder, backup, rev, base, digest, mounts):
    """Verify each pinned layer in mount order, including shadowed artifacts."""
    status = json.loads((backup/'progress.json').read_bytes())
    files = json.loads((folder/'manifest.json').read_bytes())
    assert status['status'] == 'passed' and status['commit'] == rev and status['base'] == base
    assert status['digest'] == {**digest, **files}
    result = {**mounts, **{n:folder/'built'/n for n in files}}
    assert set(result) == set(status['digest'])
    return status, result


ali24, LAST_MOUNTS = layer(LAST, ROOT/'backups/ali24-00707cac', ALI24, APP,
                           restored['digest'], REC_MOUNTS)
ali25, CURRENT_MOUNTS = layer(CURRENT, ROOT/'backups/ali25-9c1958a8', ALI25, ALI24,
                              ali24['digest'], LAST_MOUNTS)
budget, BUDGET_MOUNTS = layer(BUDGET, ROOT/'backups/budget25-3cbe2bdc', BUDGET25, ALI25,
                              ali25['digest'], CURRENT_MOUNTS)
stage, STAGE_MOUNTS = layer(STAGE, ROOT/'backups/stage25-f3b5af97', STAGE25, BUDGET25,
                            budget['digest'], BUDGET_MOUNTS)
quote, QUOTE_MOUNTS = layer(QUOTE, ROOT/'backups/quote26-9e2cbb0f', QUOTE26, STAGE25,
                            stage['digest'], STAGE_MOUNTS)
month, MONTH_MOUNTS = layer(MONTH, ROOT/'backups/month26-fd6285ae', MONTH26, QUOTE26, quote['digest'], QUOTE_MOUNTS)
sig, OLD_MOUNTS = layer(ADVISOR, prior, BASE, MONTH26, month['digest'], MONTH_MOUNTS)
assert sig['pid'] == 1024603
# Successor PID must be a verified rollback of precisely this worker.
assert json.loads((recovery_dir/'old-worker.json').read_bytes())['pid'] == sig['pid']
assert json.loads((recovery_dir/'public-auth-after.json').read_bytes())['status']=='passed'
assert json.loads((recovery_dir/'rolled-back.json').read_bytes())['pids']['china2go-worker']==TARGET
assert json.loads((recovery_dir/'old-worker.json').read_bytes())['digest']=={
    **sig['digest'], **{k:v for k,v in NEWLY_BOUND.items() if k != FOLLOWUP}}
# The earlier attempt did not bind this file. Pin its shared bytes separately.
assert r.sha(r.app/FOLLOWUP) == NEWLY_BOUND[FOLLOWUP]
assert r.cmd('git','-C',str(ROOT/'releases'/('guard26-'+ATTEMPT[:8])),'rev-parse','HEAD')==ATTEMPT
manifest = json.loads((HERE/'manifest.json').read_bytes())
assert set(manifest) == EXPECTED_CHANGES
assert set(manifest) - set(OLD_MOUNTS) == set(NEWLY_BOUND)
old = {**sig['digest'], **NEWLY_BOUND}
candidate = {**old, **manifest}
for n, digest in manifest.items():
    path = r.app/n
    assert path.resolve() == path and path.is_file() and old[n] != digest
NEW_MOUNTS = {**OLD_MOUNTS, **{n:HERE/'built'/n for n in manifest}}
RECOVERY_DROP = DROP.parent/'zz-recovery.conf'
LAST_DROP = DROP.parent/'zzz-ali24.conf'
CURRENT_DROP = DROP.parent/'zzz-ali25.conf'
BUDGET_DROP = DROP.parent/'zzz-budget25.conf'
STAGE_DROP = DROP.parent/'zzz-stage25.conf'
QUOTE_DROP = DROP.parent/'zzzz-quote26.conf'
MONTH_DROP = DROP.parent/'zzzzz-month26.conf'
# The binding reset must sort after every older worker drop-in.
ADVISOR_DROP = DROP.parent/'zzzzzz-advisor26.conf'
OVERLAY = DROP.parent/'zzzzzzz-guard26.conf'
record = r.backend/'data/china2go-worker-march.json'


def fingerprint(raw):
    return hashlib.sha256(raw).hexdigest()[:12]


def key_for(pid):
    pairs = Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
    return [p.split(b'=', 1)[1] for p in pairs if p.startswith(b'DEEPSEEK_API_KEY=')]


def paths(files):
    return ' '.join(f'{path}:{r.app/n}' for n,path in files.items())


def bindings(new):
    return paths(NEW_MOUNTS if new else OLD_MOUNTS)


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


def config(files):
    return ('[Service]\nBindReadOnlyPaths=\nBindReadOnlyPaths='+paths(files)+'\n').encode()


def check_config(new):
    assert DROP.read_bytes() == CONFIG
    assert r.prop(unit,'EnvironmentFiles') == str(ENV)+' (ignore_errors=no)'
    assert RECOVERY_DROP.read_bytes() == config(REC_MOUNTS)
    assert LAST_DROP.read_bytes() == config(LAST_MOUNTS)
    assert CURRENT_DROP.read_bytes() == config(CURRENT_MOUNTS)
    assert BUDGET_DROP.read_bytes() == config(BUDGET_MOUNTS)
    assert STAGE_DROP.read_bytes() == config(STAGE_MOUNTS)
    assert QUOTE_DROP.read_bytes() == config(QUOTE_MOUNTS)
    assert MONTH_DROP.read_bytes() == config(MONTH_MOUNTS)
    assert ADVISOR_DROP.read_bytes() == config(OLD_MOUNTS)
    secret()
    assert r.sha(r.drop) == 'e457534ffe0d530e1ef00f31993a764373d9da92ba5e4c14f9ab800e16009398'
    names = set(r.dropins) | {r.drop.name, DROP.name, RECOVERY_DROP.name, LAST_DROP.name,
                              CURRENT_DROP.name, BUDGET_DROP.name, STAGE_DROP.name, QUOTE_DROP.name, MONTH_DROP.name, ADVISOR_DROP.name}
    assert max(names) < OVERLAY.name
    if new:
        names.add(OVERLAY.name)
    assert set(r.prop(unit,'DropInPaths').split()) == {str(DROP.parent/n) for n in names}
    assert all(r.sha(DROP.parent/n)==digest for n,digest in r.dropins.items())
    assert OVERLAY.exists() == new and (not new or OVERLAY.read_bytes() == config(NEW_MOUNTS))
    assert all(r.sha(path)==restored['digest'][n] for n,path in REC_MOUNTS.items())
    assert all(r.sha(path)==ali24['digest'][n] for n,path in LAST_MOUNTS.items())
    assert all(r.sha(path)==ali25['digest'][n] for n,path in CURRENT_MOUNTS.items())
    assert all(r.sha(path)==budget['digest'][n] for n,path in BUDGET_MOUNTS.items())
    assert all(r.sha(path)==stage['digest'][n] for n,path in STAGE_MOUNTS.items())
    assert all(r.sha(path)==quote['digest'][n] for n,path in QUOTE_MOUNTS.items())
    assert all(r.sha(path)==month['digest'][n] for n,path in MONTH_MOUNTS.items())
    assert all(r.sha(path)==old[n] for n,path in OLD_MOUNTS.items())
    assert all(r.sha(r.app/n)==digest for n,digest in SHARED_PATHS.items())
    if new:
        assert all(r.sha(path)==candidate[n] for n,path in NEW_MOUNTS.items())
    actual = r.prop(unit,'BindReadOnlyPaths').split()
    assert sorted(x.removesuffix(':rbind') for x in actual) == sorted(bindings(new).split())
    assert r.sha(r.backend/'.env') == shared


def install(new):
    if new:
        assert not OVERLAY.exists()
        r.atomic(OVERLAY, config(NEW_MOUNTS))
    else:
        assert OVERLAY.read_bytes() == config(NEW_MOUNTS)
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
    assert b'PASS verified guard26' in p.stdout and p.stdout.count(b'PASS ') >= 46
    r.log(isolated='passed',phase=phase)


def drain(db, current, standby, new):
    def report():
        return db.execute('select refreshed_at,unixepoch()-unixepoch(refreshed_at) from bi_refresh where id=1').fetchone()
    last = report()[0]
    assert last
    r.log(waiting_for_report=True,old=current,standby=standby)
    until = time.monotonic()+2400
    checked = 0
    # Old schedulers could immediately restart a long scan. Validate all
    # expensive invariants *before* the commit edge. A stale refresh, even
    # one a few seconds ago, is no evidence that the thread is quiescent.
    while time.monotonic() < until:
        if time.monotonic() >= checked:
            assert r.pid(unit)==current and r.pid(r.temp)==standby and r.ownership(current)
            worker(current, not new)
            worker(standby, new)
            check_config(new)
            checked = time.monotonic()+5
            observed = time.monotonic()
            last = report()[0]
        prior_poll, observed = observed, time.monotonic()
        stamp, age = report()
        if stamp == last:
            time.sleep(.025)
            continue
        last = stamp
        if not 0 <= age <= 3 or observed-prior_poll > .12:
            continue
        if r.backlog(db) or db.execute(
                "select 1 from automation_runs where id>(select max(id)-200 from automation_runs) "
                "and status in ('running','processing','leased','pending') limit 1").fetchone() or db.execute(
                "select 1 from outbound_messages where id>(select max(id)-200 from outbound_messages) "
                "and status in ('sending','submitting') limit 1").fetchone():
            continue
        assert r.pid(unit)==current and r.pid(r.temp)==standby and r.ownership(current)
        assert r.prop(unit, 'SubState')=='running'
        # refreshed_at is computed before COMMIT, which takes hundreds of ms.
        # Bound the elapsed time since the last read of the previous row.
        if time.monotonic()-prior_poll > .2:
            continue
        break
    else:
        raise TimeoutError('BI/queue did not reach a safe drain point')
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
            r.log(active=final, guard26=new)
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
    data['tunnel_pid'] = r.pid('china2go-cloudflared')
    (r.back/(phase+'.json')).write_text(json.dumps(data))
    return data


def check_companion(name):
    pid = r.pid(name)
    assert r.view(pid) == r.SHARED
    root = Path(f'/proc/{pid}/root')/str(r.app).lstrip('/')
    assert all(r.sha(root/n) == digest for n,digest in SHARED_PATHS.items())


def assert_preserved(before, after):
    for k in ('nginx','tunnel','files','schema','settings','api_pid','assets','tunnel_pid'):
        assert after[k] == before[k], k
    for u in ('china2go-playground','china2go-api'):
        assert before['units'][u] == after['units'][u]
        check_companion(u)
    assert before['pids']['china2go-playground'] == after['pids']['china2go-playground']
    assert r.ownership(r.pid(unit))


def readiness():
    # The original release.readiness() pins yesterday's API and playground PIDs.
    # Preserve its preconditions with the current IDs and verify both app views.
    assert r.socket.gethostname() == 'iZt4n729nx7wezpcx0v6z1Z' and r.dbfile.stat().st_ino == 784970
    assert r.sha(r.backend/'app/live_reply_worker.py') == '618be8ceb4f6ac0368c54ace20b89cb01383ef8fc2a88dc8f2c5af25c8b0cac1'
    assert r.sha(r.backend/'data/route-packages/tibet_ali_15d/route-package.json') == r.PACKAGE
    assert r.cmd('git','-C',str(r.itinerary),'rev-parse','HEAD') == '86ded308c8944ef5e9d5def5f4793fc1da98e7af'
    assert r.cmd('git','-C',str(r.ali),'rev-parse','HEAD') == 'e440809ae66551bdb432d69c840f08ee31c8aafa'
    assert r.cmd('git','-C',str(r.ctx),'rev-parse','HEAD') == '2d552fa690ecbefc056e6a9715fe8f714f2f65c4'
    assert r.sha(r.src/'runtime.py') == r.runtime
    assert all(r.sha(r.app/n) == h for n,h in r.SHARED.items())
    assert r.prop(unit,'KillSignal') == '2' and r.prop(unit,'SendSIGKILL') == 'no' and r.prop(unit,'KillMode') == 'mixed'
    assert r.prop(unit,'ActiveState') == 'active' and r.prop(unit,'Result') == 'success'
    assert r.pid('china2go-api') == 991385 and r.pid('china2go-playground') == 991386
    assert r.pid('china2go-cloudflared') == 829117
    for companion in ('china2go-api', 'china2go-playground'):
        check_companion(companion)
    assert shutil.disk_usage(ROOT).free > 5*1024**3
    assert int(next(x.split()[1] for x in Path('/proc/meminfo').read_text().splitlines()
                    if x.startswith('MemAvailable:'))) > 1100000
    assert not r.pid(r.temp) and r.ownership(r.pid(unit))


def run(db):
    assert db.execute('select version_num from alembic_version').fetchall() == [('a039_business_labels',)]
    assert db.execute('select id,base_url,account_id from chatwoot_connections').fetchall() == [(1,'https://app.chatwoot.com',180474)]
    for path, expected in ((HERE, PIN), (ACTIVE, LIVE), (REC, APP), (LAST, ALI24), (CURRENT, ALI25),
                           (BUDGET, BUDGET25), (STAGE, STAGE25), (QUOTE, QUOTE26), (MONTH, MONTH26), (ADVISOR, BASE)):
        assert r.cmd('git','-C',str(path),'rev-parse','HEAD') == expected
        assert not r.cmd('git','-C',str(path),'status','--porcelain','--untracked-files=no')
    readiness()
    check_config(False)
    assert r.pid(unit) == TARGET
    worker(TARGET, False)
    r.cmd('nginx','-t')
    before = inventory('before')
    previous_inventory = json.loads((prior/'after.json').read_bytes())
    for field in ('files', 'units'):
        assert before[field] == previous_inventory[field], field
    assert len(before['files']) == 791
    for path in (DROP, RECOVERY_DROP, LAST_DROP, CURRENT_DROP, BUDGET_DROP, STAGE_DROP, QUOTE_DROP, MONTH_DROP, ADVISOR_DROP, r.drop):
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
    # Protect unresolved intents without taking a copy of message bodies or credentials.
    snapshot = db.execute("SELECT j.conversation_state_id, c.chatwoot_conversation_id, j.label, "
        "j.source_message_id, j.attempts, j.status, j.updated_at, c.labels FROM conversation_label_additions j "
        "JOIN conversation_states c ON j.conversation_state_id=c.id WHERE j.status='pending'").fetchall()
    (r.back/'label-intents.json').write_text(json.dumps(snapshot))
    assert (r.back/'label-intents.json').stat().st_mode & 0o077 == 0
    r.log(app=BASE, operations=PIN, pid=TARGET, prepared=True)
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
        readiness()
        check_config(False)
        assert r.pid(unit) == TARGET
        worker(TARGET,False)
        r.log(status='preflight_passed',commit=PIN,digest=candidate)
        return
    probe('before')
    r.check('before')
    readiness()
    try:
        switch(db, True)
        readiness()
        check_config(True)
        worker(r.pid(unit), True)
        probe('after')
        isolated('live')
        r.check('after')
        after = inventory('after')
        assert_preserved(before, after)
        r.heartbeat(db, time.time())
        r.log(status='passed', base=BASE, commit=PIN, digest=candidate, pid=r.pid(unit), backlog=r.backlog(db),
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


if __name__ == '__main__':
    os.umask(0o077)
    with (ROOT/'deploy.lock').open('a') as lock, sqlite3.connect(
            'file:'+str(r.dbfile)+'?mode=ro', uri=True, isolation_level=None) as db:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        shared = r.sha(r.backend/'.env')
        r.back.mkdir(mode=0o700)
        run(db)
