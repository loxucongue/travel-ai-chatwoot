"""Single-worker mount. Never replace the shared API/playground sources."""
from pathlib import Path
import fcntl,os,sys,time,sqlite3,subprocess,json,socket,shutil
from build import BASE,build,HERE
sys.path.insert(0,str(HERE.parent/'context-budget-20261126'))
import publish as base
from publish import ROOT,cmd,pid,sha,atomic,ready,inventory
commit=sys.argv[1]
unit='china2go-worker'
temp=unit+'-iti-'+commit[:8]
back=ROOT/'backups'/('itinerary-'+commit[:8])
base.BACK=back
runtime='4db28833e1be14c6ad0797e353be0ecccc3d17fc4a0913635ac1e536bebfef3a'
backend=ROOT/'backend'
src=backend/'app/reception_v3/service.py'
dbfile=backend/'data/app.db'
python=str(ROOT/'venv/bin/python')
mount=HERE/'service.new'
drop=Path('/etc/systemd/system/china2go-worker.service.d/95-itinerary.conf')
binding=f'BindReadOnlyPaths={mount}:{src}'
def log(**fields):
    base.record(fields)
    with (back/'events.jsonl').open('a') as f:print(json.dumps(dict(at=time.time(),**fields)),file=f)
def prop(u,k):
    return cmd('systemctl','show',u,'--value','-p',k)
def check(mode):
    subprocess.run([python,'-B',str(HERE/'public_verify.py'),mode,str(back)],check=True,timeout=280,stdout=subprocess.DEVNULL)
    result=json.loads((back/f'public-auth-{mode}.json').read_text())
    assert result['status']=='passed' and result['temporary_identity_disabled']
    log(public=mode,routes=result['route_count'])
def view(p):
    return sha(Path(f'/proc/{p}/root')/str(src).lstrip('/'))
def ownership(p):
    return any(str(p) in line.split() and 'live-reply.lock' in line and 'WRITE*' not in line for line in cmd('lslocks','-no','PID,MODE,PATH','--notruncate').splitlines())
def start_standby(digest,using_new):
    tmp=backend/'data'/(temp+'.json')
    cmd('systemd-run','--unit='+temp,'-p','User=china2go','-p','Group=china2go','-p','WorkingDirectory='+str(backend),
        '-p','KillSignal=SIGINT','-p','KillMode=mixed','-p','TimeoutStopSec=300','-p','SendSIGKILL=no',
        '-p','SuccessExitStatus=SIGINT','-p','MemoryMax=1250M',*(['-p',binding] if using_new else []),
        python,'-B',str(HERE/'standby.py'),'live','--ready',str(tmp),digest)
    p=pid(temp)
    assert p>0
    ready(tmp,p,runtime)
    assert view(p)==digest
    return p,tmp
def stop(u,p):
    cmd('systemctl','stop',u)
    assert not Path(f'/proc/{p}').exists() and prop(u,'Result')=='success'
def report(db):
    return db.execute('select refreshed_at from bi_refresh where id=1').fetchone()[0]
def live_beat(db):
    return db.execute("select last_seen_at from worker_heartbeats where worker_id='live-reply-worker'").fetchone()[0]
def drain(db,old,standby):
    # Stop between BI scans, immediately after a successful projection commit.
    marker=report(db)
    log(waiting_for_report=True,old=old,standby=standby)
    until=time.monotonic()+1500
    while report(db)==marker:
        if time.monotonic()>until:raise TimeoutError('BI did not reach drain point')
        time.sleep(.08)
    assert pid(unit)==old and pid(temp)==standby
    stop(unit,old)
def heartbeat(db,start):
    until=time.monotonic()+160
    while time.monotonic()<until:
        if db.execute("select count(*) from worker_heartbeats where worker_id in ('live-reply-worker','live-maintenance-worker') and unixepoch(last_seen_at)>?",(int(start),)).fetchone()[0]==2:return
        time.sleep(2)
    raise TimeoutError('worker heartbeat')
def install(new):
    if new:atomic(drop,('[Service]\n'+binding+'\n').encode())
    else:drop.unlink(missing_ok=True)
    cmd('systemctl','daemon-reload')
def switch(db,new,digest):
    old=pid(unit)
    assert old and ownership(old) and not pid(temp)
    standby,tmp=start_standby(digest,new)
    try:
        assert pid(unit)==old and ownership(old) and pid(temp)==standby
        install(new)
        drain(db,old,standby)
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
        elif not pid(unit) and pid(temp)==standby:
            install(not new)
            cmd('systemctl','start',unit)
            ready(backend/'data/china2go-worker-march.json',pid(unit),runtime)
            stop(temp,standby)
        raise

def run(db):
    assert socket.gethostname()=='iZt4n729nx7wezpcx0v6z1Z' and dbfile.stat().st_ino==784970
    assert cmd('git','-C',str(HERE),'rev-parse','HEAD')==commit
    assert not cmd('git','-C',str(HERE),'status','--porcelain','--untracked-files=no')
    assert sha(src)==BASE and sha(src.with_name('runtime.py'))==runtime and not drop.exists()
    assert pid(unit)==869565 and pid('china2go-api')==869563 and pid('china2go-playground')==869564
    assert ownership(pid(unit)) and not pid(temp)
    assert shutil.disk_usage(ROOT).free>5*1024**3
    assert int(next(x.split()[1] for x in Path('/proc/meminfo').read_text().splitlines() if x.startswith('MemAvailable:')))>1100000
    cmd('nginx','-t')
    before=inventory()
    assert '127.0.0.1:8080' in before['nginx'] and '127.0.0.1:8000' in before['tunnel']
    (back/'before.json').write_text(json.dumps(before))
    shutil.copy2(src,back/'service.old')
    build(backend/'app',mount)
    digest=sha(mount)
    print(cmd('systemd-run','-q','--wait','--pipe','--collect','--uid=china2go','-p','WorkingDirectory='+str(backend),
              '-p',binding,'-p','RuntimeMaxSec=100','-p','MemoryMax=700M',python,'-B',str(HERE/'replay.py'),digest),flush=True)
    log(replay='passed',digest=digest,commit=commit)
    check('before')
    assert sha(src)==BASE and sha(mount)==digest and pid(unit)==869565
    try:
        switch(db,True,digest)
        check('after')
        after=inventory()
        (back/'after.json').write_text(json.dumps(after))
        for k in ['nginx','tunnel','schema','assets','settings','files','api_pid']:assert before[k]==after[k],k
        assert before['pids']['china2go-playground']==after['pids']['china2go-playground']
        assert all(view(pid(u))==BASE for u in ('china2go-playground','china2go-api'))
        assert view(pid(unit))==digest and ownership(pid(unit)) and not pid(temp)
        log(status='passed',commit=commit,pid=pid(unit),digest=digest,heartbeat=live_beat(db))
    except Exception:
        if drop.exists() and pid(unit) and ownership(pid(unit)) and not pid(temp):
            log(rollback=True)
            switch(db,False,BASE)
            check('after')
            assert view(pid(unit))==BASE
            log(status='rolled_back')
        raise

if __name__=='__main__':
    os.umask(0o022)
    with (ROOT/'deploy.lock').open('a') as lock,sqlite3.connect('file:'+str(dbfile)+'?mode=ro',uri=True,isolation_level=None) as db:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        back.mkdir(mode=0o700)
        run(db)
