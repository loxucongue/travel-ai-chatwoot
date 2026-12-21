"""Pinned 1.0 worker-only overlays and sequential lock-based handoff."""
from pathlib import Path
from datetime import datetime
from contextlib import contextmanager
import fcntl,os,sys,time,sqlite3,subprocess,json,socket,shutil,threading
from build import BASE,build,HERE,SERVICE,PACKAGE,OLD_ROOT,OLD,GUIDE
sys.path.insert(0,str(HERE.parent/'context-budget-20261126'))
import publish as base
from publish import ROOT,cmd,pid,sha,atomic,ready,inventory

commit=sys.argv[1]
unit='china2go-worker'
temp=unit+'-kora-'+commit[:8]
back=ROOT/'backups'/('kora-'+commit[:8])
base.BACK=back
runtime='4db28833e1be14c6ad0797e353be0ecccc3d17fc4a0913635ac1e536bebfef3a'
backend=ROOT/'backend'
src=backend/'app/reception_v3'
dbfile=backend/'data/app.db'
python=str(ROOT/'venv/bin/python')
itinerary=ROOT/'releases/itinerary-86ded308/releases/itinerary-1218/service.new'
drop=Path('/etc/systemd/system/china2go-worker.service.d/97-ali-stage.conf')
paths=' '.join(f'{HERE}/{n}.new:{src}/{n}.py' for n in BASE)
paths += f' {HERE}/ali-stage.md:{src}/{GUIDE}'
service_path=f'{itinerary}:{src}/service.py'
old_paths=' '.join(f'{OLD_ROOT}/{n}.new:{src}/{n}.py' for n in BASE)
def bindings(new):
    return service_path+' '+(paths if new else old_paths)


def check_bindings(new):
    configured=prop(unit,'BindReadOnlyPaths').split()
    assert sorted(x.removesuffix(':rbind') for x in configured)==sorted(bindings(new).split()), 'worker binding drift'



def log(**fields):
    base.record(fields)
    with (back/'events.jsonl').open('a') as f:print(json.dumps(dict(at=time.time(),**fields)),file=f)


def prop(u,k):
    return cmd('systemctl','show',u,'--value','-p',k)


def check(mode):
    script=HERE.parent/'itinerary-1218/public_verify.py'
    subprocess.run([python,'-B',str(script),mode,str(back)],check=True,timeout=280,stdout=subprocess.DEVNULL)
    result=json.loads((back/f'public-auth-{mode}.json').read_text())
    assert result['status']=='passed' and result['temporary_identity_disabled']
    log(public=mode,routes=result['route_count'])


def view(p):
    root=Path(f'/proc/{p}/root')/str(src).lstrip('/')
    assert sha(root/'service.py')==SERVICE
    assert sha(root/'runtime.py')==runtime
    return {**{n:sha(root/(n+'.py')) for n in BASE},'guide':sha(root/GUIDE)}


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
        python,'-B',str(HERE/'standby.py'),'live','--ready',str(tmp))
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


def drain(db,old,standby,old_digest,standby_digest):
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
    standby,tmp=start_standby(digest,new)
    try:
        assert pid(unit)==old and ownership(old) and pid(temp)==standby
        install(new)
        with monitor():
            drain(db,old,standby,previous,digest)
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
    assert sha(itinerary)==SERVICE and sha(src/'runtime.py')==runtime
    assert sha(src/'service.py')=='3d3124ae5c4eaa0dfdf0d80e20be84681d5c5c349bbbea3513581264c3ede80c'
    assert pid('china2go-api')==869563 and pid('china2go-playground')==869564 and pid('china2go-cloudflared')==829117
    assert shutil.disk_usage(ROOT).free>5*1024**3
    assert int(next(x.split()[1] for x in Path('/proc/meminfo').read_text().splitlines() if x.startswith('MemAvailable:')))>1100000
    assert not pid(temp) and ownership(pid(unit))


def run(db):
    assert cmd('git','-C',str(HERE),'rev-parse','HEAD')==commit
    assert not cmd('git','-C',str(HERE),'status','--porcelain','--untracked-files=no')
    readiness()
    check_bindings(False)
    assert not drop.exists() and pid(unit)==916279 and view(pid(unit))==OLD
    assert sha(src/GUIDE)==OLD['guide']
    assert all(sha(OLD_ROOT/(n+'.new'))==OLD[n] for n in BASE)
    cmd('nginx','-t')
    before=inventory()
    assert '127.0.0.1:8080' in before['nginx'] and '127.0.0.1:8000' in before['tunnel']
    (back/'before.json').write_text(json.dumps(before))
    active=Path(f'/proc/{pid(unit)}/root')/str(src).lstrip('/')
    for n in BASE:
        shutil.copy2(active/(n+'.py'),back/(n+'.old'))
    shutil.copy2(active/GUIDE,back/'guide.old')
    build(src)
    digest={n:sha(HERE/(n+'.new')) for n in BASE}
    digest['guide']=sha(HERE/'ali-stage.md')
    assert digest['interaction_followup']==OLD['interaction_followup']
    assert digest['guide']!=OLD['guide']
    proc=subprocess.run(['systemd-run','-q','--wait','--pipe','--collect','--uid=china2go','-p','WorkingDirectory='+str(backend),
              '-p','BindReadOnlyPaths='+bindings(True),'-p','PrivateNetwork=yes','-p','RuntimeMaxSec=180','-p','MemoryMax=700M',
              python,'-B',str(HERE/'replay.py')],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=200)
    (back/'isolated-tests.log').write_bytes(proc.stdout)
    proc.check_returncode()
    log(replay='passed',digest=digest,commit=commit)
    check('before')
    readiness()
    check_bindings(False)
    assert pid(unit)==916279 and view(pid(unit))==OLD and not drop.exists()
    try:
        switch(db,True,digest)
        check('after')
        after=inventory()
        (back/'after.json').write_text(json.dumps(after))
        for k in ['nginx','tunnel','schema','assets','settings','files','api_pid']:assert before[k]==after[k],k
        for u in ('china2go-playground','china2go-api'):
            assert before['units'][u]==after['units'][u]
            assert sha(Path(f'/proc/{pid(u)}/root')/str(src).lstrip('/')/GUIDE)==OLD['guide']
            assert all(sha(Path(f'/proc/{pid(u)}/root')/str(src).lstrip('/')/(n+'.py'))==BASE[n] for n in BASE)
        assert pid('china2go-playground')==869564 and pid('china2go-cloudflared')==829117
        check_bindings(True)
        assert view(pid(unit))==digest and ownership(pid(unit)) and not pid(temp)
        log(status='passed',commit=commit,pid=pid(unit),digest=digest,heartbeat=live_beat(db),backlog=backlog(db))
    except Exception:
        if drop.exists() and pid(unit) and ownership(pid(unit)) and not pid(temp):
            log(rollback=True)
            switch(db,False,OLD)
            check('after')
            assert view(pid(unit))==OLD
            log(status='rolled_back')
        raise


if __name__=='__main__':
    os.umask(0o022)
    with (ROOT/'deploy.lock').open('a') as lock,sqlite3.connect('file:'+str(dbfile)+'?mode=ro',uri=True,isolation_level=None) as db:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        back.mkdir(mode=0o700)
        run(db)

