"""Deploy worker-only functions under release lock. Preserve API, assets and worker lock."""
import os,sys,subprocess,fcntl,sqlite3,time,shutil,json,socket
from pathlib import Path
from build import build,hashes
here=Path(__file__).resolve().parent
sys.path.insert(0,str(here.parent/'context-budget-20261126'))
import publish as base
root=base.ROOT
app=root/'backend/app'
commit=sys.argv[1]
back=root/'backups'/('contact-'+commit[:8])
base.BACK=back
worker='china2go-worker'
runtime='4db28833e1be14c6ad0797e353be0ecccc3d17fc4a0913635ac1e536bebfef3a'
evidence=root/'releases/contact-public-20261215'
py=str(root/'venv/bin/python')
dbfile=root/'backend/data/app.db'
def check(action):
    subprocess.run([py,'-B',str(here/'public_verify.py'),action],timeout=210,check=True,stdout=subprocess.DEVNULL)
    assert json.loads((evidence/('public-auth-'+action+'.json')).read_text())['status']=='passed'
def snapshot():
    with sqlite3.connect('file:'+str(dbfile)+'?mode=ro',uri=True) as db:
        db.row_factory=sqlite3.Row
        return {t:[dict(x) for x in db.execute('select * from '+t+' where '+where)] for t,where in [
           ('handoff_tasks',"status='pending' and reason_code in ('contact','contact_image')"),
           ('notification_deliveries',"status in ('pending','retry')"),
           ('advisor_assignments',"status in ('pending','retry')")]}
def run():
    assert socket.gethostname()=='iZt4n729nx7wezpcx0v6z1Z' and dbfile.stat().st_ino==784970
    assert base.cmd('git','-C',str(here),'rev-parse','HEAD')==commit
    assert not base.cmd('git','-C',str(here),'status','--porcelain','--untracked-files=no')
    assert base.sha(app/'reception_v3/runtime.py')==runtime
    assert base.pid(worker)==828744 and base.pid('china2go-api')==829109 and base.pid('china2go-playground')==828231
    assert not (app/'contact_close.py').exists()
    assert shutil.disk_usage(root).free>3*1024**3 and int(next(x.split()[1] for x in Path('/proc/meminfo').read_text().splitlines() if x.startswith('MemAvailable:')))>1000000
    base.cmd('nginx','-t')
    back.mkdir(mode=0o700)
    before=base.inventory()
    assert '127.0.0.1:8080' in before['nginx'] and '127.0.0.1:8000' in before['tunnel']
    (back/'before.json').write_text(json.dumps(before))
    build(app,back/'candidate')
    for name in hashes:
        shutil.copy2(app/(name+'.py'),back/(name+'.py'))
    subprocess.run(['runuser','-u','china2go','--',py,'-B',str(here/'test.py'),str(root/'backend')],check=True,timeout=75)
    check('before')
    (back/'pending.json').write_text(json.dumps(snapshot()))
    review=base.cmd(py,'-B',str(here/'review.py'),str(back/'candidate'))
    (back/'review.json').write_text(review)
    assert any(x[:2]==[866,2131] for x in json.loads(review))
    assert base.pid(worker)==828744 and all(base.sha(app/(n+'.py'))==h for n,h in hashes.items())
    files=['contact_close',*hashes]
    def copy(name,src):
        target=app/(name+'.py')
        base.atomic(target,(src/target.name).read_bytes())
        target.chmod(0o644)
    swapped=False
    try:
        for n in files:copy(n,back/'candidate')
        subprocess.run(['runuser','-u','china2go','--',py,'-B',str(base.HERE/'worker_bootstrap.py'),'live','--ready',str(root/'backend/data/contact-check.json'),'--prepare-only'],check=True,timeout=45)
        assert base.pid(worker)==828744
        base.handoff(worker,'live',runtime)
        swapped=True
        active=time.time()
        check('after')
        after=base.inventory()
        assert before['api_pid']==after['api_pid'] and before['pids']['china2go-playground']==after['pids']['china2go-playground']
        for k in ['nginx','tunnel','schema','assets','settings']:assert before[k]==after[k],k
        expected=before['files'].copy()
        for n in files:
            p=app/(n+'.py')
            expected[str(p)]=base.sha(back/'candidate'/p.name)
        assert after['files']==expected,'unexpected file drift'
        (back/'after.json').write_text(json.dumps(after))
        with sqlite3.connect('file:'+str(dbfile)+'?mode=ro',uri=True) as db:
            for _ in range(75):
                if db.execute('select status from handoff_tasks where id=866').fetchone()==('completed',) and db.execute("select count(*) from worker_heartbeats where worker_id in ('live-reply-worker','live-maintenance-worker') and unixepoch(last_seen_at)>?",(int(active),)).fetchone()[0]==2:break
                time.sleep(2)
            else:raise RuntimeError('heartbeat or contact close not verified')
            assert db.execute("select count(*) from worker_heartbeats where worker_id in ('live-reply-worker','live-maintenance-worker') and datetime(last_seen_at)>datetime('now','-75 seconds')").fetchone()[0]==2
        base.record({'status':'passed','commit':commit,'pid':base.pid(worker),'reconciled_candidates':len(json.loads(review))})
    except Exception:
        import traceback
        traceback.print_exc()
        for n in hashes:copy(n,back)
        if swapped:
            base.HERE=root/'releases/hb-719f7638/releases/context-budget-20261126'
            base.handoff(worker,'live',runtime)
        if base.pid(worker)>0 and not base.pid(worker+'-context-standby'):
            (app/'contact_close.py').unlink(missing_ok=True)
        raise
with (root/'deploy.lock').open('a') as lock:
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    run()

