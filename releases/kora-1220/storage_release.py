"""Install two narrowly scoped drop-ins after isolated Linux snapshot and restore."""
from pathlib import Path
import fcntl,hashlib,json,os,shutil,socket,sqlite3,sys,subprocess,tempfile,time
here=Path(__file__).resolve().parent
root=Path('/opt/china2go-ai')
commit=sys.argv[1]
script=here.parents[1]/'scripts/server_storage.py'
py=str(root/'venv/bin/python')
out=root/'backups'/('storage-'+commit[:8])
units=['china2go-backup','china2go-storage-retention']
def cmd(*a):
    return subprocess.check_output(a,text=True,timeout=80).strip()
def prop(u,k):
    return cmd('systemctl','show',u,'-p',k,'--value')
def inventory():
    return {u:cmd('systemctl','cat',u) for u in units+[u+'.timer' for u in units]}
def services():
    return {u:prop('china2go-'+u,'MainPID') for u in ('api','worker','playground','cloudflared')}
def smoke():
    with tempfile.TemporaryDirectory(dir=root/'backups') as t:
        d=Path(t)
        for x in ['backups','releases','backend/data']:(d/x).mkdir(parents=True)
        db=sqlite3.connect(d/'backend/data/app.db')
        db.execute('pragma journal_mode=wal')
        db.execute('create table records(x)')
        db.execute('insert into records values (11)')
        db.commit()
        db.execute('insert into records values (22)')
        stage=d/'backups/.compact-stage'
        stage.mkdir()
        (stage/'.app-aabbccdd.partial').touch()
        result=json.loads(cmd(py,'-B',str(script),'compact-backup','--root',t))
        assert result['roundtrip_verified'] and not list(stage.iterdir())
        raw=subprocess.check_output(['zstd','-qdc',result['path']])
        assert hashlib.sha256(raw).hexdigest()==result['sha256']
        (d/'check.db').write_bytes(raw)
        c=sqlite3.connect(d/'check.db')
        assert c.execute('select * from records').fetchall()==[(11,)]
        assert c.execute('pragma integrity_check').fetchall()==[('ok',)]
        c.close()
        db.close()
        print('wal, cleanup, compression and restore passed',flush=True)
with (root/'deploy.lock').open('a') as lock:
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    assert socket.gethostname()=='iZt4n729nx7wezpcx0v6z1Z' and (root/'backend/data/app.db').stat().st_ino==784970
    assert cmd('git','-C',str(here),'rev-parse','HEAD')==commit
    assert not cmd('git','-C',str(here),'status','--porcelain','--untracked-files=no')
    assert hashlib.sha256(Path('/usr/local/sbin/china2go-storage').read_bytes()).hexdigest()=='0b74e16fb9ed97494a1743a3ac818c288e4303550b9d21c4825eff317ebc5e0f'
    assert prop(units[0],'TimeoutStartUSec')=='30min'
    assert prop(units[0],'User')=='china2go'
    assert all(prop(u,'ActiveState') in ('inactive','failed') for u in units)
    assert shutil.disk_usage(root).free> (root/'backend/data/app.db').stat().st_size+3*1024**3
    assert shutil.which('zstd')=='/usr/bin/zstd'
    cmd('runuser','-u','china2go','--',py,'-B',str(script),'--help')
    smoke()
    out.mkdir(mode=0o700)
    before=services()
    (out/'prior.json').write_text(json.dumps(dict(units=inventory(),services=before)))
    paths=[]
    try:
        run=f'{py} -B {script} '
        for unit,commands in zip(units,[['compact-backup --reserve-gib 2'],['retention --apply --daily-days 7 --release-days 7 --keep 3','compress --apply --min-age-days 1 --keep 3']]):
            p=Path('/etc/systemd/system')/(unit+'.service.d')/'zz-compact.conf'
            p.parent.mkdir(exist_ok=True)
            with p.open('x') as f:
                paths.append(p)
                f.write('[Service]\nExecStart=\n')
                for c in commands:f.write('ExecStart='+run+c+'\n')
                if unit==units[0]:
                    f.write('TimeoutStartSec=7200\nTimeoutStopSec=200\nUMask=0077\nNice=5\nExecStopPost='+run+'cleanup-stage\n')
        cmd('systemd-analyze','verify',*[u+'.service' for u in units])
        cmd('systemctl','daemon-reload')
        assert prop(units[0],'TimeoutStartUSec')=='2h'
        assert 'cleanup-stage' in prop(units[0],'ExecStopPost')
        assert all(str(script) in prop(u,'ExecStart') and prop(u+'.timer','ActiveState')=='active' for u in units)
        assert before==services()
        plan=json.loads(cmd(py,'-B',str(script),'retention','--daily-days','7','--release-days','7','--keep','3'))
        assert str(root/'backups/app-20261218-034339.db.zst') in plan['protected']
        (out/'installed.json').write_text(json.dumps(dict(commit=commit,units=inventory(),services=before)))
        cmd('systemctl','start','--no-block',units[0])
        print('started',commit,flush=True)
    except Exception:
        for p in paths:p.unlink()
        cmd('systemctl','daemon-reload')
        raise
