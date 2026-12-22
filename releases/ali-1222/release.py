"""Second 1.0 worker handoff. Preserve 46da08fc knowledge, assets and controls."""
from pathlib import Path
from datetime import datetime
from contextlib import contextmanager
import fcntl,os,sys,time,sqlite3,subprocess,json,socket,shutil,threading
if not __debug__:
    raise RuntimeError('Python assertions must be active')
from build import CHANGES,build,HERE
sys.path.insert(0,str(HERE.parent/'context-budget-20261126'))
import publish as base
import media
from publish import ROOT,cmd,pid,sha,atomic,ready,inventory

commit,mode=sys.argv[1:]
assert mode in ('preflight','deploy')
unit='china2go-worker'
temp=unit+'-ali-'+commit[:8]
testback=ROOT/'backups'/('ali-'+commit[:8]+'-test')
back=testback if mode=='preflight' else ROOT/'backups'/('ali-'+commit[:8])
base.BACK=back
runtime='4db28833e1be14c6ad0797e353be0ecccc3d17fc4a0913635ac1e536bebfef3a'
backend=ROOT/'backend'
app=backend/'app'
src=app/'reception_v3'
dbfile=backend/'data/app.db'
python=str(ROOT/'venv/bin/python')
itinerary=ROOT/'releases/itinerary-86ded308/releases/itinerary-1218'
ali=ROOT/'releases/kora-e440809a/releases/kora-1220'
drop=Path('/etc/systemd/system/china2go-worker.service.d/99-zali.conf')
prior=ROOT/'backups/ali-46da08fc'
prior_code=ROOT/'releases/ali-46da08fc/releases/ali-1222'
ctx=ROOT/'releases/context-2d552fa6/releases/context-1221'
old_pid=946158
PACKAGE='bd7ce9d1678f55c9e494d3aec724d85533faa391b0fe9ff1a4a64680263b96b8'
MOUNTS={
    'reception_v3/service.py':ctx/'service.new',
    'notification_dispatch.py':ctx/'notification_dispatch.new',
    'reception_v3/interaction_followup.py':ali/'interaction_followup.new',
    'reception_v3/consultation.py':ali/'consultation.new',
    'reception_v3/skills.py':ali/'skills.new',
    'reception_v3/skills/tibet-ali-15d/SKILL.md':ali/'ali-stage.md',
}
OLD={
    'reception_v3/service.py':'de47b3019a04abf7968e4ff6fc9b2036ead82c4a7b72513e9392aec6dd00c431',
    'reception_v3/interaction_followup.py':'6feda68a0c0f4cc4f67147542a7ad0e3ed1977c5e96186b4ab26314a9507399a',
    'reception_v3/consultation.py':'8e5c90e1e8376ba0727561d9562fc62a5216dd469c36fdaac80a141936614b71',
    'reception_v3/skills.py':'b846829e03ee8b96c73fedc7a837d2a7fc4b88f931f825bd6ebeb93b3444f92c',
    'reception_v3/skills/tibet-ali-15d/SKILL.md':'b1d75557157247504bd24886a1fbbe073eda2264a8f174a0a75f0a8ea708614a',
}
SHARED={
    'reception_v3/service.py':'3d3124ae5c4eaa0dfdf0d80e20be84681d5c5c349bbbea3513581264c3ede80c',
    'reception_v3/interaction_followup.py':'3b8100e6c233da049c92891a09ba1bbbf991387a21f967b50c081191e4bc272d',
    'reception_v3/consultation.py':'1970d2631c3af2a065f58811098bf0eb47593181ce27ad9e7f0c7e2f558a5c18',
    'reception_v3/skills.py':'3774988d69d1f05ce2e4a502e71f031e5a087f95f460c92d664e552715c8f3af',
    'reception_v3/skills/tibet-ali-15d/SKILL.md':'8cc9db65783759d3d7690a148f6bab8af2a8932a03951171c2c00404965f2fc6',
}
dropins={
    '98-context.conf':'b4c01530c465a0af99bd8590df2eb9bba825c21e1e214c9c57867d9e64022736',
    '90-march-handoff.conf':'12fd39507db9a89d4b758d927054b0f804c2e7f2b228dfe333ab22a1ad29e16e',
    '95-itinerary.conf':'0a24d1cbd5b884b43b254b7517926aa575763259a535dd74088902f41efda3df',
    '96-kora.conf':'f8c4120d42b907d67c8a94fdddb3591955b162f9f5da72e54761d85e4ae1024b',
    '97-ali-stage.conf':'e23c74a1ba30d04f965c00a6c216495d0b0fbe5f739d785032f48c9f03600d0c',
}
SHARED['notification_dispatch.py']='2a5878a86284b8dcb2db2f8a7a2e186b0f2ecbbd909fc7046c5a46f01741d7ef'
OLD['notification_dispatch.py']='5167234dd4f06968747c193485cccc2835df036c52ba48e1f0041f935c52c44b'
assert set(CHANGES)==set(OLD)-{'notification_dispatch.py','reception_v3/interaction_followup.py'}
dropins['99-ali.conf']='5dec111f82b36baa18699fe46edb845ac68a5bb7ce47f634bc04a95557610a2b'
OLD.update(json.loads((prior_code/'manifest.json').read_text()))
MOUNTS.update({k:prior_code/v for k,v in CHANGES.items()})
CHANGES={'reception_v3/service.py':'service.new'}


def bindings(new):
    files=dict(MOUNTS)
    if new:
        files.update({target:HERE/name for target,name in CHANGES.items()})
    return ' '.join(f'{path}:{app/target}' for target,path in files.items())


def check_bindings(new):
    names=set(dropins) | ({drop.name} if new else set())
    assert set(prop(unit,'DropInPaths').split())=={str(drop.parent/n) for n in names}
    assert all(sha(drop.parent/n)==digest for n,digest in dropins.items())
    assert all(sha(path)==OLD[n] for n,path in MOUNTS.items())
    configured=prop(unit,'BindReadOnlyPaths').split()
    assert sorted(x.removesuffix(':rbind') for x in configured)==sorted(bindings(new).split()), 'worker binding drift'



def log(**fields):
    base.record(fields)
    with (back/'events.jsonl').open('a') as f:print(json.dumps(dict(at=time.time(),**fields)),file=f)


def prop(u,k):
    return cmd('systemctl','show',u,'--value','-p',k)


def check(mode):
    script=HERE/'public_verify.py'
    subprocess.run([python,'-B',str(script),mode,str(back)],check=True,timeout=280,stdout=subprocess.DEVNULL)
    result=json.loads((back/f'public-auth-{mode}.json').read_text())
    assert result['status']=='passed' and result['temporary_identity_disabled']
    log(public=mode,routes=result['route_count'])


def view(p):
    root=Path(f'/proc/{p}/root')/str(app).lstrip('/')
    assert sha(root/'reception_v3/runtime.py')==runtime
    return {n:sha(root/n) for n in OLD}


def ownership(p):
    # lslocks resolves paths by scanning a busy worker's open fds. Check the
    # unique kernel holder by file identity instead, excluding blocked waiters.
    lock = (backend/'data/live-reply.lock').stat()
    device = f'{os.major(lock.st_dev):02x}:{os.minor(lock.st_dev):02x}:{lock.st_ino}'
    for _ in range(4):
        owners=[]
        for row in Path('/proc/locks').read_text().splitlines():
            fields=row.split()
            if fields[1:4]==['FLOCK','ADVISORY','WRITE'] and fields[5]==device:
                owners.append(int(fields[4]))
        if owners:
            return owners == [p]
        time.sleep(.05)
    return False


def start_standby(digest,new):
    tmp=backend/'data'/(temp+'.json')
    cmd('systemd-run','--unit='+temp,'-p','User=china2go','-p','Group=china2go','-p','WorkingDirectory='+str(backend),
        '-p','KillSignal=SIGINT','-p','KillMode=mixed','-p','TimeoutStopSec=300','-p','SendSIGKILL=no',
        '-p','SuccessExitStatus=SIGINT','-p','MemoryMax=1250M','-p','BindReadOnlyPaths='+bindings(new),
        python,'-B',str(ctx/'standby.py'),'live','--ready',str(tmp))
    p=pid(temp)
    assert p>0
    try:
        ready(tmp,p,runtime)
        assert view(p)==digest
        return p,tmp
    except Exception:
        if pid(temp)==p and ownership(pid(unit)):stop(temp,p)
        raise


def stop(u,p):
    cmd('systemctl','stop',u)
    assert not Path(f'/proc/{p}').exists() and prop(u,'Result')=='success'


def live_beat(db):
    return db.execute("select last_seen_at from worker_heartbeats where worker_id='live-reply-worker'").fetchone()[0]


def backlog(db):
    return db.execute("select count(*) from webhook_events where status in ('pending','retry')").fetchone()[0]


@contextmanager
def monitor():
    times=[]
    done=threading.Event()
    def sample():
        with sqlite3.connect('file:'+str(dbfile)+'?mode=ro',uri=True,isolation_level=None) as db:
            while not done.is_set():
                times.append(datetime.fromisoformat(live_beat(db)).timestamp())
                done.wait(.35)
    t=threading.Thread(target=sample,daemon=True)
    t.start()
    try:
        yield
    finally:
        done.set()
        t.join(8)
        assert not t.is_alive() and len(times)>1 and times[-1]>times[0]
        gap=round(max(y-x for x,y in zip(times,times[1:])),3)
        log(max_gap_seconds=gap,heartbeat_samples=len(times))
        assert gap<60, 'heartbeat exceeded one minute'


def drain(db,old,standby,old_digest,standby_digest,new):
    def report():
        return db.execute('select refreshed_at from bi_refresh where id=1').fetchone()[0]
    marker=report()
    log(waiting_for_report=True,old=old,standby=standby)
    until=time.monotonic()+2400
    while report()==marker:
        if time.monotonic()>until:raise TimeoutError('BI did not reach drain point')
        time.sleep(.1)
    assert pid(unit)==old and pid(temp)==standby and ownership(old)
    assert view(old)==old_digest and view(standby)==standby_digest
    check_bindings(new)
    stop(unit,old)


def heartbeat(db,start):
    until=time.monotonic()+160
    while time.monotonic()<until:
        if db.execute("select count(*) from worker_heartbeats where worker_id in ('live-reply-worker','live-maintenance-worker') and unixepoch(last_seen_at)>?",(int(start),)).fetchone()[0]==2 and backlog(db)==0:return
        time.sleep(1)
    raise TimeoutError('worker heartbeat or queue')


def install(new):
    if new:atomic(drop,('[Service]\nBindReadOnlyPaths=\nBindReadOnlyPaths='+bindings(True)+'\n').encode())
    else:drop.unlink(missing_ok=True)
    cmd('systemd-analyze','verify',unit+'.service')
    cmd('systemctl','daemon-reload')
    check_bindings(new)


def switch(db,new,digest):
    old=pid(unit)
    assert old and ownership(old), 'expected live lock owner'
    assert not pid(temp), 'standby already running'
    previous=view(old)
    check_bindings(not new)
    if new:assert old==old_pid and previous==OLD and not drop.exists()
    standby,tmp=start_standby(digest,new)
    try:
        assert pid(unit)==old and ownership(old) and pid(temp)==standby
        install(new)
        with monitor():
            drain(db,old,standby,previous,digest,new)
            ready(tmp,standby,runtime,True)
            assert ownership(standby)
            log(standby_active=standby,old_result=prop(unit,'Result'))
            cmd('systemctl','start',unit)
            final=pid(unit)
            record=backend/'data/china2go-worker-march.json'
            ready(record,final,runtime)
            assert view(final)==digest and pid(temp)==standby and ownership(standby)
            stop(temp,standby)
            ready(record,final,runtime,True)
            assert ownership(final) and prop(unit,'ActiveState')=='active' and prop(unit,'Result')=='success'
            log(active=final,standby_result=prop(temp,'Result'),digest=digest)
            heartbeat(db,time.time())
    except Exception:
        if pid(unit)==old and ownership(old):
            install(not new)
            if pid(temp):stop(temp,standby)
        elif pid(temp)==standby and ownership(standby):
            if pid(unit):stop(unit,pid(unit))
            install(not new)
            cmd('systemctl','start',unit)
            ready(backend/'data/china2go-worker-march.json',pid(unit),runtime)
            assert view(pid(unit))==previous
            stop(temp,standby)
            ready(backend/'data/china2go-worker-march.json',pid(unit),runtime,True)
            assert ownership(pid(unit)) and prop(unit,'ActiveState')=='active'
            heartbeat(db,time.time())
        raise


def readiness():
    assert socket.gethostname()=='iZt4n729nx7wezpcx0v6z1Z' and dbfile.stat().st_ino==784970
    assert sha(backend/'app/live_reply_worker.py')=='618be8ceb4f6ac0368c54ace20b89cb01383ef8fc2a88dc8f2c5af25c8b0cac1'
    assert sha(backend/'data/route-packages/tibet_ali_15d/route-package.json')==PACKAGE
    assert cmd('git','-C',str(itinerary),'rev-parse','HEAD')=='86ded308c8944ef5e9d5def5f4793fc1da98e7af'
    assert cmd('git','-C',str(ali),'rev-parse','HEAD')=='e440809ae66551bdb432d69c840f08ee31c8aafa'
    assert cmd('git','-C',str(ctx),'rev-parse','HEAD')=='2d552fa690ecbefc056e6a9715fe8f714f2f65c4'
    assert sha(src/'runtime.py')==runtime
    assert all(sha(app/n)==h for n,h in SHARED.items())
    assert prop(unit,'KillSignal')=='2' and prop(unit,'SendSIGKILL')=='no' and prop(unit,'KillMode')=='mixed'
    assert prop(unit,'ActiveState')=='active' and prop(unit,'Result')=='success'
    assert pid('china2go-api')==869563 and pid('china2go-playground')==869564 and pid('china2go-cloudflared')==829117
    assert shutil.disk_usage(ROOT).free>5*1024**3
    assert int(next(x.split()[1] for x in Path('/proc/meminfo').read_text().splitlines() if x.startswith('MemAvailable:')))>1100000
    assert not pid(temp) and ownership(pid(unit))


def isolated(phase):
    proc=subprocess.run(['systemd-run','-q','--wait','--pipe','--collect','--uid=china2go','-p','WorkingDirectory='+str(backend),
              '-p','BindReadOnlyPaths='+bindings(True),'-p','PrivateNetwork=yes','-p','RuntimeMaxSec=180','-p','MemoryMax=700M',
              python,'-B',str(HERE/'replay.py'),phase],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=200)
    (back/('isolated-'+phase+'.log')).write_bytes(proc.stdout)
    proc.check_returncode()

    log(phase=phase,isolated='passed')


def ensure_old():
    readiness()
    check_bindings(False)
    assert pid(unit)==old_pid and view(pid(unit))==OLD and not drop.exists()


def run(db):
    assert db.execute('select version_num from alembic_version').fetchall()==[('a039_business_labels',)]
    assert db.execute('select id,base_url,account_id from chatwoot_connections').fetchall()==[(1,'https://app.chatwoot.com',180474)]
    assert cmd('git','-C',str(HERE),'rev-parse','HEAD')==commit
    assert not cmd('git','-C',str(HERE),'status','--porcelain','--untracked-files=no')
    readiness()
    check_bindings(False)
    assert not drop.exists() and pid(unit)==old_pid and view(pid(unit))==OLD
    assert view(pid('china2go-api'))==view(pid('china2go-playground'))==SHARED
    cmd('nginx','-t')
    before=inventory()
    assert '127.0.0.1:8080' in before['nginx'] and '127.0.0.1:8000' in before['tunnel']
    (back/'before.json').write_text(json.dumps(before))
    active=Path(f'/proc/{old_pid}/root')/str(app).lstrip('/')
    for n in OLD:
        dest=back/'previous'/n
        dest.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(active/n,dest)
        assert sha(dest)==OLD[n]
    (back/'old-worker.json').write_text(json.dumps(dict(digest=OLD,pid=old_pid,bindings=bindings(False),
        dropins=dropins,started_at=prop(unit,'ActiveEnterTimestamp'))))
    assert cmd('git','-C',str(prior_code),'rev-parse','HEAD')=='46da08fc34541a564e8c6ef66630959ed541ae77'
    assert json.loads((prior/'progress.json').read_text())['digest']==OLD
    candidate=build(prior/'previous')
    assert candidate==json.loads((HERE/'manifest.json').read_text())
    assert {k for k in candidate if candidate[k]!=OLD[k]}==set(CHANGES)
    assets=json.loads((prior/'assets.json').read_text())
    assert [(a['key'],a['aid'],a['mid']) for a in assets]==[('ali15_kora_map_2d',346,353),('ali15_kora_north_wall',347,354)]
    for row in assets:
        assert db.execute('select file_hash,available from material_assets where id=? and asset_key=?',
            (row['aid'],row['key'])).fetchone()==(row['hash'],1)
    shutil.copy2(prior/'assets.json',back/'assets.json')
    media.inspect()
    digest=dict(OLD)
    for target,name in CHANGES.items():
        if target.endswith('.py'):compile((HERE/name).read_bytes(),target,'exec')
        digest[target]=sha(HERE/name)
        assert digest[target]!=OLD[target]
    isolated('registered')
    log(replay='passed',digest=digest,commit=commit)
    if mode=='preflight':
        ensure_old()
        log(status='preflight_passed',digest=digest,commit=commit)
        return
    test=json.loads((testback/'progress.json').read_text())
    assert test==dict(status='preflight_passed',digest=digest,commit=commit)
    check('before')
    ensure_old()
    try:
        switch(db,True,digest)
        assert view(pid(unit))==digest
        isolated('live')
        check('after')
        after=inventory()
        (back/'after.json').write_text(json.dumps(after))
        for k in ['nginx','tunnel','schema','settings','files','api_pid']:assert before[k]==after[k],k
        assert after['assets']==before['assets']
        for u in ('china2go-playground','china2go-api'):
            assert before['units'][u]==after['units'][u]
            assert view(pid(u))==SHARED
        readiness()
        check_bindings(True)
        assert view(pid(unit))==digest and ownership(pid(unit)) and not pid(temp)
        heartbeat(db,time.time())
        log(status='passed',commit=commit,pid=pid(unit),digest=digest,heartbeat=live_beat(db),backlog=backlog(db))
    except Exception:
        if drop.exists() and pid(unit) and ownership(pid(unit)) and not pid(temp):
            log(rollback=True)
            switch(db,False,OLD)
        if not drop.exists() and ownership(pid(unit)) and view(pid(unit))==OLD:
            check('after')
            check_bindings(False)
            assert view(pid(unit))==OLD
            log(status='rolled_back')
        raise


if __name__=='__main__':
    os.umask(0o022)
    with (ROOT/'deploy.lock').open('a') as lock,sqlite3.connect('file:'+str(dbfile)+'?mode=ro',uri=True,isolation_level=None) as db:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        back.mkdir(mode=0o700)
        run(db)
