"""Release one AU worker and its explicitly approved six-product market.

Keep all other routes and owners. Pre-warm the new process, switch the
market transaction only at a clean worker lock boundary, and verify the
original worker paths, static assets and customer-facing endpoints.
"""
import fcntl
import grp
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time

ROOT = Path('/opt/china2go-ai')
BACK = ROOT/'backend'
APP = BACK/'app'
DB = BACK/'data/app.db'
AU_PIN = 'f58db2caf8eb1c5937de7cdcf253f1a3d89427cb'
JIANGNAN_PIN = '0c230910357dd9372f0433cd8d9086bba74a54de'
PRIOR = 'b292c53711d0d6b68eee6f5ba9380ad40474b6ce'
DOCS = '4915ea1dbff5b30de4bf6038c48dbef50c77bf8b'
AU = ROOT/'releases'/('pilot-au-'+AU_PIN[:12])
LOADER = AU/'worker/backend/app/pilot_market.py'
SCRIPTS = AU/'source/scripts'
JIANGNAN = ROOT/'releases'/('jiangnan-'+JIANGNAN_PIN[:12])
FOCUS_HOME = ROOT/'releases'/('focus-'+PRIOR[:12])
FOCUS = FOCUS_HOME/'releases/focus-1228'
FOCUS_EVID = ROOT/'backups'/FOCUS_HOME.name
RETAINED = JIANGNAN/'releases/jiangnan-1228'
RETAINED_RECEIPT = ROOT/'backups'/JIANGNAN.name
OLD = FOCUS_HOME/'worker/backend/app'
TARGET = {'pid': 1124407, 'start_us': 5215761972137}
# Verified on the incumbent before preparing any bridge. A historical
# receipt resolving must not make room for a different, unconfirmed send.
PRIOR_UNKNOWN = frozenset((5716, 7029, 10480, 13165, 17215, 17321, 18579, 18582,
                           20072, 20870, 23409, 24459, 24545, 32840, 34598, 53741))
PREFIX = 'releases/au-regular-1228'
HERE = Path(__file__).resolve().parents[1]
HOME = HERE.parents[1]
BUNDLE = HOME/'worker'
WORK = BUNDLE/'backend'
ASSETS = BUNDLE/'data/knowledge/china2go'
NEW = WORK/'app'
EVID = ROOT/'backups'/HOME.name
LAST_DROP = Path('/etc/systemd/system/china2go-worker.service.d/zzzzzzzzzz-focus.conf')
DROP = LAST_DROP.with_name('zzzzzzzzzzz-au-regular.conf')
LIVE = 'china2go-worker'
TEMP = 'china2go-au-regular-bridge-'+HOME.name[-12:]
BEFORE = f'{OLD}:{APP} {LOADER}:{APP}/pilot_market.py'
BIND = f'{NEW}:{APP}'


def binding(revision):
    return BIND if revision == 2 else BEFORE


def assets_root(revision):
    return BUNDLE if revision == 2 else AU/'worker'


def desired(revision):
    require(revision in (1,2,3),'drop_revision')
    if revision == 1:
        return None
    return (f'[Service]\nBindReadOnlyPaths=\nBindReadOnlyPaths={binding(revision)}\n'
            f'Environment=CHINA2GO_PILOT_BUNDLE={assets_root(revision)}\n'
            f'Environment={au.ENV}={guard.grant(revision)}\n').encode()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha(path):
    return sha256(path.read_bytes()).hexdigest()


def files(directory):
    result = {}
    # Deliberately do not resolve /proc/PID/root. It exposes the true mount view.
    for p in directory.rglob('*'):
        require(not p.is_symlink(), 'symlink')
        if p.is_dir():
            continue
        require(p.is_file() and p.stat().st_nlink == 1, 'irregular_input')
        result[p.relative_to(directory).as_posix()] = sha(p)
    return result


def fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def log(action, **fields):
    data = dict(at=int(time.time()), pin=PIN, action=action, **fields)
    with (EVID/'events.jsonl').open('a') as out:
        out.write(json.dumps(data, sort_keys=True)+'\n')
        out.flush()
        os.fsync(out.fileno())
    print(json.dumps(data), flush=True)


def unique(name):
    return EVID/f'{name}-{time.time_ns()}.json'


def state(status, **fields):
    log(status, **fields)
    temp = unique('progress')
    stage.save(temp, dict(commit=PIN, status=status, at=int(time.time()), **fields))
    os.replace(temp, EVID/'progress.json')


def authenticate():
    require(__debug__ and sys.flags.isolated and sys.dont_write_bytecode and os.geteuid() == 0,
            'run_with_isolated_python')
    require(MODE in ('preflight','deploy','undo','verify') and re.fullmatch('[a-f0-9]{40}',PIN), 'arguments')
    require(socket.gethostname() == 'iZt4n729nx7wezpcx0v6z1Z' and ROOT.resolve() == ROOT
            and DB.resolve() == DB and DB.stat().st_ino == 784970, 'host')
    require(HOME == ROOT/'releases'/('pilot-au-'+PIN[:12]) and HERE == HOME/PREFIX
            and not EVID.is_symlink() and not (HOME/'worker').is_symlink(), 'installation_path')
    for directory in (HOME, HERE.parent, HERE, HERE/'delivery', FOCUS_HOME, FOCUS, JIANGNAN, RETAINED.parent, RETAINED, AU/'source', SCRIPTS):
        require(directory.resolve() == directory and directory.stat().st_uid == 0
                and not directory.stat().st_mode & 0o022, 'unsafe_source_directory')
    require(fingerprint(files(AU/'source')) == '6071629c193d5dcc1dbc745cfc8c9793911d3793abf3a34af40bf7208f2fffd6',
            'pinned_au_scripts')
    require(sha(ROOT/'backups'/AU.name/'receipt.json') ==
            'dcf6cc5e3964a77d7f42ef15624933fa0bd8a3343a703782e27754db02b42e7d', 'au_receipt')
    require(fingerprint(files(RETAINED))=='6c803ed30cade6ec513e3771a48522d849628a1a3a4ac324f2208f2321a2775d'
            and sha(RETAINED_RECEIPT/'assets.json')=='4217fd9393ea5a20d4371a9f1f0d47ed24ff9b8fb349143faedb38311bcb7d32',
            'retained_jiangnan')
    require(fingerprint(files(FOCUS))=='cb00b4a2913e4ae6098c7f8ae166e8f4802bcb99e873d6eb39c26df48bb2f139'
            and sha(FOCUS/'manifest.json')=='f07d585e6c6cf0297a210e35f967747361c345d3990f403635fa10b540d2735a', 'retained_focus')
    prior = json.loads((FOCUS_EVID/'progress.json').read_bytes())
    require(prior['commit']==prior['version']==PRIOR and prior['status']=='verified' and prior['pid']==TARGET['pid'],
            'prior_receipt_changed')
    with sqlite3.connect(DB.as_uri()+'?mode=ro', uri=True) as db:
        db.execute('PRAGMA query_only=ON')
        require(db.execute('select id,base_url,account_id from chatwoot_connections').fetchall() ==
                [(1,'https://app.chatwoot.com',180474)], 'account')
        require(db.execute('select version_num from alembic_version').fetchall() == [('a039_business_labels',)], 'schema')


def revision():
    require(stage.REPO.resolve()==stage.REPO and stage.git('remote','get-url','origin').decode().strip()==stage.ORIGIN,
            'repository')
    if MODE in ('preflight','deploy'):
        ref = 'refs/remotes/origin/codex/au-regular-1228'
        require(stage.git('rev-parse','--verify',ref).decode().strip()==PIN, 'stale_delivery')
    stage.git('merge-base','--is-ancestor', PRIOR, DOCS)
    stage.git('merge-base','--is-ancestor', DOCS, PIN)
    docs = stage.git('diff','--no-renames','--name-only','-z', PRIOR, DOCS).decode().rstrip('\x00').split('\x00')
    require(set(docs)=={'releases/focus-1228/README.md','releases/focus-1228/checks.json'}, 'unreviewed_base')
    delta = stage.git('diff','--no-renames','--name-only','-z', DOCS, PIN).decode().rstrip('\x00').split('\x00')
    require(delta and all(k.startswith(PREFIX+'/') for k in delta), 'unexpected_branch_changes')
    # Compare every local byte to its immutable Git blob.
    disk = files(HERE)
    registered = set()
    for line in stage.git('ls-tree','-rz',PIN+':'+PREFIX).decode().rstrip('\x00').split('\x00'):
        mode, name = line.split('\t', 1)
        require(mode.startswith('100644 blob ') and name in disk, 'git_file')
        path = HERE/name
        require(path.stat().st_uid == 0 and not path.stat().st_mode & 0o022, 'untrusted_release')
        require(disk[name] == sha256(stage.git('cat-file','blob',mode.split()[-1])).hexdigest(), 'git_content')
        registered.add(name)
    require(registered == set(disk), 'untracked_release_input')
    require(sha(s.BOOT)=='2088a25be327c912b65c4c3a3de2991044a2c0d33554a04810fa8119f17b560e'
            and sha(s.DROP)=='75db4b21aed55cbfeeb79a2f35dc8c09fb01f5151c4efa69c6b7f12f016bd1c1'
            and s.DROP.read_bytes()==s.drop_in(au) and not s.DROP.is_symlink(), 'retained_scheduler')
    require(s.ENV.stat().st_uid == 0 and s.ENV.resolve()==s.ENV and s.ENV.stat().st_mode & 0o777 == 0o600
            and str(s.ENV) in s.prop(LIVE,'EnvironmentFiles')
            and str(s.BOOT) in s.prop(LIVE,'ExecStart') and str(s.RECORD) in s.prop(LIVE,'ExecStart')
            and s.prop(LIVE,'User')=='china2go' and s.prop(LIVE,'TimeoutStopUSec')=='5min', 'worker_contract')
    require(s.previous() is au and audit.check_bundle(AU/'worker',au.AFTER)
            and sha(RETAINED/'manifest.json')=='1206cf793e2fdf6be24729a71263010b9de10e25c85dd4dea0b1671b0fb9cc97'
            and files(OLD)==BASE==stage.read(FOCUS/'manifest.json') and len(BASE)==227
            and au.RELEASE==guard.release(1) and au.grant()==guard.grant(1)
            and au.OFFER==guard.offer(1) and guard.INFO['assets_before']==files(AU/'worker/data/knowledge/china2go'), 'changes_to_prior_app')
    return candidate_changes(BASE, MANIFEST)


def candidate_changes(base, manifest):
    expected = {'pilot_worker.py'} | {'reception_pilot/'+name+'.py' for name in (
        'build_identity','inbound_terms','live','markets','page_response','runtime','service','worker')}
    changed = {k for k,v in manifest.items() if base.get(k)!=v}
    require(base.keys() == manifest.keys() and changed==expected==set(guard.INFO['changes']), 'unexpected_worker_change')
    return sorted(changed)


def command(name, args, timeout=150, *, ok=False):
    out = unique(name).with_suffix('.log')
    with out.open('xb') as stream:
        result = subprocess.run([str(v) for v in args], stdout=stream, stderr=subprocess.STDOUT, cwd=BACK,
                                timeout=timeout)
    require(not result.returncode, name+'_exit_'+str(result.returncode))
    if ok:
        value = json.loads(out.read_bytes().splitlines()[-1])
        require(value.get('ok') is True, 'probe_result')
    log(name, evidence=out.name)


def mounted_command(name, args, *, new=True, ok=False):
    # Use the exact worker mount and the real read-only product sources.
    props = tuple(v for v in properties(new) if not v.startswith(('User=','Group=')))
    props += ('UMask=0077','PrivateNetwork=yes','IPAddressDeny=any','CPUQuota=75%','RuntimeMaxSec=180')
    command(name, ['systemd-run','--wait','--collect','--quiet','--pipe','--unit='+TEMP+'-'+name,
                   *['-p'+v for v in props],s.PY,'-IB',*args],timeout=210,ok=ok)


def retained_business(new):
    # Re-execute the exact installed 1.0 test, including the actual poster, prices,
    # 54 approved assets, duplicate suppression, AU exclusion and channel routing.
    name='jiangnan-'+('new' if new else 'old')
    mounted_command(name,[RETAINED/'verify.py',BACK,'active'],new=new,ok=True)


def business(phase, new=True):
    mounted_command('focus-'+phase,[FOCUS/'verify.py',BACK,phase],new=new,ok=True)


def sealed():
    require(WORK.resolve()==WORK and NEW.resolve()==NEW and files(NEW)==MANIFEST
            and files(ASSETS)==guard.INFO['assets_after'] and files(BUNDLE)=={
              **{'backend/app/'+k:v for k,v in MANIFEST.items()},
              **{'data/knowledge/china2go/'+k:v for k,v in guard.INFO['assets_after'].items()}},
            'build_fingerprint')


def assemble():
    original = f'/proc/{TARGET["pid"]}/root{BACK}'
    if not BUNDLE.exists():
        code = """import sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import build
assert Path(build.__file__).resolve()==Path(sys.argv[1])/'build.py'
assert build.build(*map(Path,sys.argv[2:]))==227
"""
        command('assemble',[s.PY,'-IB','-c',code,HERE,original,AU/'worker',BUNDLE])
    sealed()
    gid=grp.getgrnam('china2go').gr_gid
    for p in [*BUNDLE.rglob('*'),BUNDLE]:
        require(p.resolve()==p and p.stat().st_uid==0 and not p.is_symlink(), 'unsafe_build')
        if p.suffix=='.py':
            compile(p.read_bytes(),str(p),'exec')
        os.chown(p,0,gid)
        p.chmod(0o550 if p.is_dir() else 0o440)
    sealed()
    log('sealed',files=len(MANIFEST),digest=fingerprint(MANIFEST),assets=len(files(ASSETS)))


def existing_receipts_only(db):
    return all(row[0] in PRIOR_UNKNOWN for row in db.execute(
        "SELECT id FROM outbound_messages WHERE status IN ('submission_unknown','unknown')"))


def queue_gate():
    # A new callback is expected. Let the incumbent process it, then run the
    # complete admission gate on a fresh sample, including unknown receipts.
    end=time.monotonic()+125
    while time.monotonic()<end:
        report=audit.read_db(DB)
        if any(report[k] for k in ('callbacks','active_runs','submitting')):
            time.sleep(.6)
            continue
        try:
            s.db_gate()
        except ValueError as error:
            # A callback or a late heartbeat can arrive between the two samples.
            # Resample under the same lock. Only the original full gate may admit.
            if str(error) != 'unsafe_queue':
                raise
            current = audit.read_db(DB)
            checks = audit._database_checks(current, continuous_admission=au.guard)
            log('queue_recheck', checks=checks, heartbeats=current['heartbeats_s'],
                unknown_receipts=current['unknown_receipts'],
                callbacks=current['callbacks'], active=current['active_runs'], sending=current['submitting'])
            # A live submission is first stored as submission_unknown.
            # Wait only while that submission is actually in flight; a
            # callback alone is insufficient. Never admit this sample.
            excess = current['unknown_receipts'] - len(PRIOR_UNKNOWN)
            if (current['reused_external_inboxes'] or excess > current['submitting']
                    or (excess > 0 and not checks['heartbeats'])
                    or not all(v for k,v in checks.items() if k not in ('heartbeats','queue_quiet_at_sample'))):
                raise
            time.sleep(1)
            continue
        return
    raise TimeoutError('queue_not_drained')


def mounted(pid, new, *, active=None):
    require(pid>1, 'missing_pid')
    proc = Path('/proc')/str(pid)
    backend = proc/'root'/str(BACK).lstrip('/')
    expected = NEW if new else OLD
    require((backend/'app').samefile(expected) and (backend/'data/app.db').samefile(DB)
            and (backend/'app/pilot_market.py').samefile(NEW/'pilot_market.py' if new else LOADER), 'overlay_identity')
    entries = [(parts[4],parts[5]) for line in (proc/'mountinfo').read_text().splitlines()
               if (parts:=line.split())[4] == str(APP) or parts[4].startswith(str(APP)+'/')]
    desired = {str(APP)} if new else {str(APP),str(APP/'pilot_market.py')}
    require(len(entries)==len(desired) and {k for k,_ in entries}==desired
            and all('ro' in flags.split(',') for _,flags in entries), 'overlay_scope')
    require(files(backend/'app')==(MANIFEST if new else BASE), 'app_drift')
    env = (proc/'environ').read_bytes().split(b'\0')
    rev = 2 if new else (3 if (au.ENV+'='+guard.grant(3)).encode() in env else 1)
    require(s.ENV.read_bytes().strip() in env
            and [e for e in env if e.startswith(b'CHINA2GO_PILOT_BUNDLE=')] == [
                ('CHINA2GO_PILOT_BUNDLE='+str(assets_root(rev))).encode()]
            and [e for e in env if e.startswith((au.ENV+'=').encode())] == [
                (au.ENV+'='+guard.grant(rev)).encode()], 'execution_binding')
    if active:
        require(guard.current_revision()==rev, 'process_market_mismatch')
    if new:
        sealed()
    if active is not None:
        require(audit.owns_lock(pid)==active, 'unexpected_owner')
    return backend


def config(new, revision=None):
    require(not LAST_DROP.is_symlink() and sha(LAST_DROP)=='04734225d6cf64a244e880cd9628663c3b0820a840e1c21d4e56e616be7bf471', 'focus_dropin')
    revision = revision or (2 if new else (3 if DROP.exists() else 1))
    require((revision == 2) == new and not DROP.is_symlink()
            and max(DROP.parent.glob('*.conf'))==(DROP if revision != 1 else LAST_DROP)
            and (DROP.read_bytes()==desired(revision) if revision != 1 else not DROP.exists()), 'configuration_changed')
    require(s.prop(LIVE,'BindReadOnlyPaths').replace(':rbind','').split()==binding(revision).split(),
            'unexpected_effective_mount')


def settings():
    files = [Path(v) for v in s.prop(LIVE,'DropInPaths').split() if v!=str(DROP)]
    return {str(v):sha(v) for v in files+[s.BOOT, s.ENV,Path(s.prop(LIVE,'FragmentPath')),BACK/'.env']}


def snapshot():
    require(s.pid(LIVE)==TARGET['pid'] and audit.units()[LIVE]==TARGET, 'live_worker_changed')
    mounted(TARGET['pid'],False,active=True)
    config(False)
    old = dict(processes=audit.units(), worker_pin=PRIOR, previous_files=BASE, mounts=s.prop(LIVE,'BindReadOnlyPaths'),
               unit_files=settings(), source_hash=sha(HERE/'manifest.json'), database_inode=DB.stat().st_ino,
               shared_files=SHARED['files'], nginx=SHARED['nginx'], tunnel=SHARED['tunnel'])
    if (EVID/'incumbent.json').exists():
        require(stage.read(EVID/'incumbent.json')==old, 'old_state_drift')
    else:
        stage.save(EVID/'incumbent.json',old)
        (EVID/'preserved-au.conf').write_bytes(s.DROP.read_bytes())
        (EVID/'preserved-focus.conf').write_bytes(LAST_DROP.read_bytes())
        (EVID/'preserved-jiangnan-assets.json').write_bytes((RETAINED_RECEIPT/'assets.json').read_bytes())
        (EVID/'candidate.conf').write_bytes(desired(2))
        (EVID/'rollback.conf').write_bytes(desired(3))
    with sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True,timeout=3) as db:
        db.execute('pragma query_only=on')
        db.execute('begin')
        guard.check_rows(db,expected=1)
        saved = dict(scope=dict(db.execute("select key,value from app_settings where key glob 'market:*' "
           "or key='reception_pilot_batch' or key glob 'pilot_entry:*' or key glob 'pilot_page:*'")),
           pins=list(db.execute("select id,revision,generation,json_extract(controls,'$._pilot_owner'),"
               "json_extract(controls,'$._market_release'),json_extract(controls,'$.route_variant') "
               "from automation_sessions where environment='live' and engine_version='pilot3' "
               "and engine_release_id=?", (au.OWNER_RELEASE,))))
        stage.save(unique('protected-pins'),saved)
    log('incumbent_saved',units=old['processes'],app_files=len(BASE),shared_files=len(SHARED['files']))


def preserved():
    previous = stage.read(EVID/'incumbent.json')
    require(previous['unit_files']==settings() and previous['source_hash']==sha(HERE/'manifest.json')
            and previous['worker_pin']==PRIOR and previous['database_inode']==DB.stat().st_ino, 'incumbent_changed')
    require(not Path('/run/docker.sock').exists(), 'unexpected_container_ingress')
    require(audit.host_matches() and s.previous() is au and audit.check_bundle(AU/'worker',au.AFTER),
            'pilot_bundle_integrity')
    s.verify_others(RECEIPT)
    units = audit.units()
    for k in units:
        if k != LIVE:
            require(previous['processes'][k]==units[k], 'unrelated_restart')
    require(subprocess.check_output(['nginx','-T'],stderr=subprocess.STDOUT,timeout=15).decode().rstrip()
            == previous['nginx'].rstrip(), 'nginx_configuration')
    for name, port in [('nginx',8080),('china2go-api',8000)]:
        require(audit.listens(Path('/proc')/str(units[name]['pid']),port), 'listener')
    with sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True,timeout=2) as db:
        db.execute('pragma query_only=on')
        db.execute('begin')
        require(db.execute('pragma query_only').fetchone()[0]==1,'read_only')
        rows=db.execute("select value from app_settings where key='route_reception_config'").fetchall()
        require(len(rows)==1 and set(guard.INFO['rates'])<=set(
                json.loads(rows[0][0])['routing']['enabled_route_variants'])
                and sha256(rows[0][0].encode()).hexdigest()==RECEIPT['config_sha'], 'shared_reception_config_changed')
        guard.check_rows(db)
    report = audit.read_db(DB)
    guard.guard(report)
    log('preserved', non_worker_units=len(units)-1, shared_files=len(previous['shared_files']),
        au_owners=report['pilot_sessions']-1, unknown_receipts=report['unknown_receipts'])
    return report


def capacity():
    free = shutil.disk_usage(ROOT).free//2**20
    mem = int(re.search(r'MemAvailable:\s+(\d+)',Path('/proc/meminfo').read_text())[1])//1024
    require(free>6144 and mem>1100, 'insufficient_resources')
    require(not s.pid(TEMP) and not s.pid(s.TEMP), 'competing_bridge')
    log('capacity',disk_mib=free,memory_mib=mem)


def public(phase):
    prefix = str(ROOT/'frontend/dist')+'/'
    assets = {'/'+k[len(prefix):]:v for k,v in SHARED['files'].items() if k.startswith(prefix)}
    require(len(assets)==346 and '/index.html' in assets, 'web_root')
    manifest = unique('public-manifest')
    stage.save(manifest,assets)
    output = unique('public-'+phase)
    command('public-'+phase,[s.PY,'-IB',SCRIPTS/'probe_pilot_preserved.py',manifest,output],timeout=690)
    data = stage.read(output)
    require(data['total']==363 and not data['failed'] and all(x['ok'] for x in data['results']), 'public_entry')
    log('public_matches',phase=phase,checks=data['total'],evidence=output.name)


def properties(new, rev=None):
    rev = rev or (2 if new else (3 if guard.current_revision() == 3 else 1))
    require(new==(rev==2),'worker_scope')
    return ('User=china2go','Group=china2go','WorkingDirectory='+str(BACK),'EnvironmentFile='+str(s.ENV),
            'PrivateTmp=yes','NoNewPrivileges=yes','ProtectSystem=strict',
            'BindReadOnlyPaths='+binding(rev),'Environment=PYTHONDONTWRITEBYTECODE=1',
            f'Environment=CHINA2GO_PILOT_BUNDLE={assets_root(rev)}',f'Environment={au.ENV}={guard.grant(rev)}',
            'TasksMax=100','MemoryMax=1350M')


def mount_probe(new):
    # Read the published market, prepare the candidate and verify actual
    # permissions in the same mount namespace, without network or writes.
    before=guard.current_revision()
    rev=2 if new else (3 if before==3 else 1)
    name='mount-'+str(rev)
    props = properties(new,rev)+('PrivateNetwork=yes','CPUQuota=75%','RuntimeMaxSec=115','IPAddressDeny=any')
    command(name,['systemd-run','--wait','--collect','--quiet','--pipe','--unit='+TEMP+'-'+name,
            *['-p'+v for v in props],s.PY,'-IB',HERE/'delivery/bridge.py','probe',PIN,rev,before],ok=True)


def ready(unit, new, active, expected=0):
    record = s.RECORD if unit==LIVE else s.READY
    end = time.monotonic()+85
    while time.monotonic()<end:
        pid = s.pid(unit)
        if expected:
            require(pid==expected, 'pid_changed')
        if pid>1 and record.exists():
            data = stage.read(record)
            if data['pid']==pid and data['state']==('active' if active else 'prepared'):
                backend=mounted(pid,new,active=active)
                require(data['runtime_sha256']==sha(backend/'app/reception_v3/runtime.py'), 'readiness_hash')
                return pid
        require(s.prop(unit,'ActiveState') not in ('failed','inactive'), 'worker_terminated')
        time.sleep(.25)
    raise TimeoutError('readiness')


def prepare(new):
    rev=2 if new else 3
    require(guard.current_revision()==rev-1,'changed_source')
    props = properties(new,rev)+('ReadWritePaths='+str(BACK/'data'),'KillSignal=SIGINT','KillMode=mixed',
                              'SuccessExitStatus=SIGINT','SendSIGKILL=no','TimeoutStopSec=300')
    s.run('systemd-run','--quiet','--collect','--unit='+TEMP,*['-p'+p for p in props],s.PY,'-IB',
          HERE/'delivery/bridge.py','bridge',PIN,str(rev),str(rev-1))
    return ready(TEMP,new,False)


def install_revision(rev):
    require(not DROP.is_symlink() and not LAST_DROP.is_symlink()
            and max(DROP.parent.glob('*.conf'))==(DROP if DROP.exists() else LAST_DROP), 'concurrent_config')
    previous=DROP.read_bytes() if DROP.exists() else None
    require(previous in (None,desired(2),desired(3)), 'external_dropin')
    content=desired(rev)
    if content is not None:
        candidate=DROP.with_suffix('.pending-'+HOME.name+'-'+str(time.time_ns()))
        with candidate.open('xb') as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(candidate,0o644)
        if previous is None:
            os.link(candidate,DROP)
            candidate.unlink()
        else:
            require(DROP.read_bytes()==previous,'config_race')
            os.replace(candidate,DROP)
    elif previous is not None:
        require(guard.current_revision()==1 and DROP.read_bytes()==desired(2),'undo_uncommitted_change')
        DROP.unlink()
    s.run('systemctl','daemon-reload',timeout=45)
    config(rev==2,rev)


def active_since(pid):
    data = stage.read(s.RECORD)
    require(data['state']=='active' and data['pid']==pid and audit.owns_lock(pid), 'owner_record')
    return int(s.RECORD.stat().st_mtime)


def reporting_window(db, since):
    # A newly activated scheduler starts its own refresh immediately. Even a
    # recent BI commit by its predecessor is unsafe during a quick reverse.
    row=db.execute("""SELECT unixepoch()-unixepoch(b.refreshed_at),
        unixepoch(b.refreshed_at) > ?, julianday(w.last_seen_at) >= julianday(b.refreshed_at)
        FROM bi_refresh b JOIN worker_heartbeats w ON w.worker_id='live-reporting-worker'
        WHERE b.id=1""", (since,)).fetchone()
    return bool(row and row[0] is not None and 0<=row[0]<=35 and row[1] and row[2])


def quiet(incumbent, standby, *, reporting=True, check_receipts=False):
    # Wait for the BI commit. This worker waits 60s after it before scheduling
    # another scan. The short-lived bridge runs without the long BI scan.
    end = time.monotonic()+(2350 if reporting else 125)
    since = active_since(incumbent) if reporting else None
    with sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True,timeout=2,isolation_level=None) as db:
        db.execute('pragma query_only=on')
        while time.monotonic()<end:
            db.execute('BEGIN')
            try:
                free = ((not reporting or reporting_window(db,since)) and s.idle(db,au)
                        and (not check_receipts or existing_receipts_only(db)))
            finally:
                db.rollback()
            if free:
                require(s.pid(LIVE)==incumbent and s.pid(TEMP)==standby
                        and audit.owns_lock(incumbent if reporting else standby), 'ownership_changed')
                return
            time.sleep(.45)
    raise TimeoutError('quiet_window')


def recover_worker():
    # Restore the unit matching the actually committed revision. Never
    # rewind the database or assume that a failed process did not commit.
    bridge=s.pid(TEMP)
    live=s.pid(LIVE)
    if bridge and not audit.owns_lock(bridge) and live and audit.owns_lock(live):
        s.stop(TEMP,bridge)
        bridge=0
    if bridge and not audit.owns_lock(bridge) and not live:
        # A bridge may be committing its transaction after a long drain.
        end=time.monotonic()+12
        while time.monotonic()<end and s.pid(TEMP) and not audit.owns_lock(bridge):
            time.sleep(.2)
        bridge=s.pid(TEMP)
    rev=guard.current_revision()
    new=rev==2
    install_revision(rev)
    if bridge and audit.owns_lock(bridge):
        mounted(bridge,new,active=True)
        if live:
            require(not audit.owns_lock(live),'two_owners')
            s.stop(LIVE,live)
        s.run('systemctl','start',LIVE)
        live=ready(LIVE,new,False)
        quiet(live,bridge,reporting=False)
        s.stop(TEMP,bridge)
    elif not live and not bridge:
        s.run('systemctl','start',LIVE)
    ready(LIVE,new,True)
    config(new,rev)
    require(not s.pid(TEMP),'recovery_bridge')
    return rev


def switch(new):
    incumbent=s.pid(LIVE)
    config(not new)
    mounted(incumbent,not new,active=True)
    if new:
        require(audit.units()[LIVE]==TARGET, 'changed_target')
    capacity()
    try:
        standby=prepare(new)
        log('prepared',new=new,pid=standby,previous=incumbent)
        quiet(incumbent,standby,check_receipts=new)
        mounted(standby,new,active=False)
        mounted(incumbent,not new,active=True)
        if new:
            preserved()
            queue_gate()
        else:
            # An ingress/health failure can be the reason for reversing. Keep
            # owner and admission checks, but don't require the broken entry
            # to work before its recovery. All entries are rechecked after.
            require(audit.host_matches() and settings()==stage.read(EVID/'incumbent.json')['unit_files'],
                    'rollback_scope_changed')
            guard.guard(audit.read_db(DB))
        require(files(NEW)==MANIFEST and files(OLD)==BASE, 'candidate_or_rollback_drift')
        install_revision(2 if new else 3)
        quiet(incumbent,standby,check_receipts=new)
        if new:
            require(audit.units()[LIVE]==TARGET, 'pre_drain_race')
        log('draining',new=new,pid=incumbent)
        s.stop(LIVE,incumbent)
        ready(TEMP,new,True,standby)
        log('bridge_active',new=new,pid=standby)
        s.run('systemctl','start',LIVE)
        final=ready(LIVE,new,False)
        quiet(final,standby,reporting=False)
        s.stop(TEMP,standby)
        ready(LIVE,new,True,final)
        log('active',new=new,pid=final)
    except BaseException as exc:
        log('handover_error',kind=type(exc).__name__)
        rev=recover_worker()
        log('restored_committed_owner',revision=rev,pid=s.pid(LIVE))
        raise


def own_heartbeats(pid):
    # Never credit a successful bridge tick to the final service. Give the
    # real maintenance task a full heartbeat interval, then keep all admission
    # and freshness checks below. This function performs no heartbeat writes.
    since = active_since(pid)
    end = time.monotonic()+60
    with sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True,timeout=2,isolation_level=None) as db:
        db.execute('pragma query_only=on')
        while time.monotonic()<end:
            require(s.pid(LIVE)==pid and audit.owns_lock(pid), 'heartbeat_owner')
            count=db.execute("""SELECT count(DISTINCT worker_id) FROM worker_heartbeats
                WHERE worker_id IN ('live-maintenance-worker','live-reply-worker')
                AND unixepoch(last_seen_at) > ? AND unixepoch(last_seen_at)<=unixepoch()""",(since,)).fetchone()[0]
            if count==2:
                return
            time.sleep(.8)
    raise TimeoutError('owner_heartbeats')


def acceptance(new,phase):
    config(new)
    final = ready(LIVE,new,True)
    require(not s.pid(TEMP) and not s.pid(s.TEMP) and s.prop(LIVE,'Result')=='success', 'scheduler_health')
    mount_probe(new)
    retained_business(new)
    business('active',new)
    # Public fingerprints, companion namespaces and continuous window are
    # checked in both directions, including after a reverse handoff.
    public(phase)
    own_heartbeats(final)
    report=preserved()
    for _ in range(22):
        checks=audit._database_checks(report,continuous_admission=guard.guard)
        if (checks['heartbeats'] and report['heartbeats_s']['live-reply-worker']<5
                and checks['unique_both_engines'] and checks['continuous_admission']
                and checks['no_failed_or_overdue_tasks'] and not report['reused_external_inboxes']
                and report['unknown_receipts']<=16):
            with sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True,timeout=2) as db:
                db.execute('PRAGMA query_only=ON')
                if existing_receipts_only(db):
                    break
        time.sleep(.8)
        report=audit.read_db(DB)
    else:
        raise RuntimeError('live_stability')
    recent=s.run('journalctl','--no-pager','--quiet','--output=cat','_PID='+str(final),'-n','500')
    require(not any(error in recent for error in (
        'pilot_tick_failed','pilot_wakeup_failed','v3_task_failed','Traceback (most recent call last)','live_scheduling_failed',
        'pilot_asset_root_mismatch','live_reply_worker_already_running')), 'worker_error')
    require(s.pid(LIVE)==final and audit.owns_lock(final),'ownership_race')
    mounted(final,new,active=True)
    stage.save(unique('runtime-'+phase),dict(processes=audit.units(),database=report,worker=PIN if new else PRIOR,
               unit_config=sha(DROP if DROP.exists() else LAST_DROP),market_revision=guard.current_revision(),files=MANIFEST if new else BASE,
               memory_bytes=s.prop(LIVE,'MemoryCurrent')))
    log('accepted',phase=phase,pid=final,heartbeats=report['heartbeats_s'])
    return final


def rollback():
    # Do not restore the database or remove media referenced by customer events.
    # Keep the same 1.0 assets in both directions.
    if guard.current_revision()==2:
        require(DROP.exists() and DROP.read_bytes()==desired(2),'unexpected_revert_source')
        switch(False)
    config(False)
    mounted(s.pid(LIVE),False,active=True)
    require(not s.pid(TEMP), 'rollback_bridge')
    final=acceptance(False,'reverted')
    state('rolled_back',pid=final,version=PRIOR)


def run():
    global BASE, MANIFEST, SHARED, RECEIPT
    BASE=stage.read(HERE/'base.json')
    MANIFEST=stage.read(HERE/'manifest.json')
    SHARED=stage.read(audit.GUARD_RECEIPT/'after.json')
    RECEIPT=stage.read(ROOT/'backups'/AU.name/'receipt.json')
    require(RECEIPT['pin']==AU_PIN and RECEIPT['worker']['output_sha']==au.AFTER, 'au_version')
    changed=revision()
    if MODE=='preflight':
        EVID.mkdir(mode=0o700,exist_ok=True)
    require(EVID.resolve()==EVID and EVID.stat().st_uid==0 and not EVID.stat().st_mode & 0o077,
            'evidence_owner')
    log('begin',mode=MODE,changed=changed,base=PRIOR)
    if MODE in ('deploy','preflight'):
        snapshot()
        capacity()
        preserved()
    status=EVID/'progress.json'
    if MODE=='preflight':
        if status.exists():
            require(stage.read(status)['status']=='preflight_passed','already_attempted')
        assemble()
        mount_probe(False)
        mount_probe(True)
        business('preflight',False)
        retained_business(False)
        retained_business(True)
        business('preflight')
        public('preflight')
        snapshot()
        preserved()
        state('preflight_passed',pid=TARGET['pid'],fingerprint=fingerprint(MANIFEST))
        return
    record=stage.read(status)
    sealed()
    require(record['commit']==PIN and files(NEW)==MANIFEST, 'candidate_drift')
    if MODE=='verify':
        require(record['status'] in ('passed','verified') and record['pid']==s.pid(LIVE)
                and guard.current_revision()==2, 'verify_scope_changed')
        try:
            final=acceptance(True,'verify')
            state('verified',pid=final,version=PIN)
        except BaseException as error:
            log('verification_error',kind=type(error).__name__)
            rollback()
            raise
        return
    if MODE=='undo':
        require(DROP.read_bytes()==desired(2) and s.pid(LIVE)>1, 'not_live')
        rollback()
        return
    require(record['status']=='preflight_passed' and record['fingerprint']==fingerprint(MANIFEST)
            and record['pid']==TARGET['pid'], 'preflight_required')
    # Always re-check the shared entry points before crossing a change boundary.
    public('before')
    mount_probe(True)
    snapshot()
    preserved()
    retained_business(True)
    queue_gate()
    state('switching',pid=TARGET['pid'])
    try:
        business('installed')
        snapshot()
        switch(True)
        final=acceptance(True,'after')
        state('passed',pid=final,version=PIN,retained=PRIOR,digest=fingerprint(MANIFEST))
    except BaseException as error:
        log('deployment_error',kind=type(error).__name__)
        rollback()
        raise


if __name__=='__main__':
    os.umask(0o077)
    PIN,MODE=sys.argv[1:]
    authenticate()
    sys.path.insert(0,str(SCRIPTS))
    # Pin the unchanged helper subtree before using its process and AU invariants.
    import pilot_shared_rollout as s
    import pilot_continuous_upgrade as au
    sys.path.insert(0, str(HERE/'delivery'))
    import guard
    stage,audit=s.stage,s.audit
    with (ROOT/'deploy.lock').open('rb') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        run()
