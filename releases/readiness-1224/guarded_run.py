"""Scoped operational reconciliation. No process/config changes, no replay, no sends."""
import fcntl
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
from datetime import datetime, timezone
from urllib.request import build_opener, ProxyHandler

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from reconcile import evidence, reconcile, require, one

ROOT = Path('/opt/china2go-ai')
APP = ROOT / 'backend'
DB = APP / 'data/app.db'
LIVE = '00707cacc0b0983fbae6cce75ab3dbc1383be7c9'
PRIOR = ROOT / 'backups/ali24-00707cac'
PIDS = {'china2go-api': 869563, 'china2go-worker': 979874, 'china2go-playground': 869564,
        'china2go-cloudflared': 829117, 'nginx': 860156}


def cmd(*args):
    return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT, timeout=12).strip()


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def snapshot(pin):
    require(socket.gethostname() == 'iZt4n729nx7wezpcx0v6z1Z' and os.geteuid() == 0, 'wrong_host')
    require(ROOT.resolve() == ROOT and DB.resolve() == DB and DB.stat().st_ino == 784970
            and Path(str(DB)+'-wal').exists() and Path(str(DB)+'-shm').exists(), 'wrong_database')
    require(shutil.disk_usage(ROOT).free > 5 * 2**30, 'capacity')
    require(re.fullmatch('[a-f0-9]{40}', pin) and HERE == ROOT/'releases'/('readiness-'+pin[:8])/'releases/readiness-1224',
            'invalid_path')
    for path, commit in [(HERE, pin), (ROOT/'releases/ali24-00707cac', LIVE)]:
        require(cmd('git','-C',path,'rev-parse','HEAD') == commit
                and not cmd('git','-C',path,'status','--porcelain','--untracked-files=no'), 'revision_drift')
        require(re.search(r'github\.com[:/]loxucongue/travel-ai-chatwoot(?:\.git)?$',
                          cmd('git','-C',path,'remote','get-url','origin'), re.I), 'wrong_origin')
    pids = {name: int(cmd('systemctl','show',name,'-p','MainPID','--value')) for name in PIDS}
    require(pids == PIDS, 'process_changed')
    ref = json.loads((PRIOR/'after.json').read_bytes())
    require(cmd('nginx','-T') == ref['nginx'].strip()
            and Path('/etc/cloudflared/config.yml').read_text() == ref['tunnel']
            and 'ai.luoxuecong.asia' in ref['nginx'] and 'api.luoxuecong.asia' in ref['tunnel'], 'ingress_drift')
    listeners = cmd('ss','-ltnp')
    require(all(any(addr in line and proc in line for line in listeners.splitlines())
                for addr,proc in [('127.0.0.1:8080 ', 'nginx'), ('127.0.0.1:8000 ', 'pid=869563,')]), 'ingress_listener')
    progress = json.loads((PRIOR/'progress.json').read_bytes())
    active = Path('/proc/979874/root/opt/china2go-ai/backend/app')
    require(progress['status']=='passed' and progress['commit']==LIVE and len(progress['digest'])==8
            and all(sha256((active/name).read_bytes()).hexdigest()==expected
                    for name,expected in progress['digest'].items()), 'worker_drift')
    return dict(pids=pids, app=LIVE, hashes=progress['digest'], ingress=digest([ref['nginx'],ref['tunnel']]),
                health_sha=sha256((APP/'app/runtime_health.py').read_bytes()).hexdigest())


def precheck(db):
    require(one(db,'PRAGMA journal_mode')[0]=='wal' and
            one(db,'SELECT version_num FROM alembic_version')[0]=='a039_business_labels', 'schema_drift')
    account = one(db,'SELECT id,base_url,account_id FROM chatwoot_connections')
    require(digest([list(account)]) == 'fcae243e2e21a062925c3575f9ce4f244c08b6331523e5e55b2829aecd693da5', 'account_drift')
    require(not db.execute("""SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name IN
            ('message_events','webhook_events','notification_deliveries','audit_logs')""").fetchone(), 'unexpected_trigger')
    require(one(db, "SELECT id FROM webhook_events WHERE status='dead'")[0]==132305
            and one(db, "SELECT id FROM notification_deliveries WHERE status IN ('dead','submission_unknown')")[0]==697,
            'new_or_missing_incident')
    return evidence(db)


def validate(db, ev, message_id, pin):
    saved = one(db,'SELECT * FROM message_events WHERE id=?',message_id)
    payload=json.loads(ev['hook']['payload'])
    require(saved['conversation_state_id']==ev['customer']['id'] and saved['chatwoot_message_id']==payload['id']
            and saved['content']==payload['content'] and saved['created_at']==payload['created_at']
            and saved['direction']=='incoming' and saved['private']==0
            and json.loads(saved['content_attributes']) == payload['content_attributes'], 'history_incomplete')
    recovered = one(db,'SELECT * FROM webhook_events WHERE id=132305')
    require(recovered['status']=='history_recovered' and recovered['payload']==ev['hook']['payload']
            and recovered['error_code']=='ValidationError' and recovered['attempts']==5, 'lost_source')
    require(one(db, "SELECT delivered_at FROM notification_deliveries WHERE id=697 AND status='delivered'")[0]
            == ev['note']['created_at'], 'missing_receipt')
    require(one(db,"""SELECT count(*) FROM audit_logs WHERE action='ops.readiness_reconciled'
            AND json_extract(details,'$.commit')=?""",pin)[0]==2, 'audit_incomplete')


def save(path, info):
    with path.open('x', encoding='utf8') as f:
        json.dump(info, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())


def run(pin, mode, expected=None):
    os.umask(0o077)
    before = snapshot(pin)
    with (ROOT/'deploy.lock').open('r') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(before==snapshot(pin), 'changed_during_preflight')
        with sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True,timeout=3) as db:
            db.row_factory=sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            ev=precheck(db)
            db.rollback()
        db.close()
        receipt = dict(commit=pin, evidence=digest(ev), before=before, at=now())
        if mode=='check':
            print(json.dumps(dict(verified=True,evidence=receipt['evidence'],worker=LIVE)))
            return
        require(mode=='apply' and expected == receipt['evidence'], 'unverified_evidence')
        dest=ROOT/'backups'/('readiness-'+pin[:8]+'-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f'))
        dest.mkdir(mode=0o700)
        save(dest/'protected.json', ev)
        save(dest/'before.json', receipt)
        require(digest(json.loads((dest/'protected.json').read_bytes()))==expected, 'backup_mismatch')
        fd=os.open(dest,os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        require(snapshot(pin)==before, 'drift_before_transaction')
        with sqlite3.connect(DB.as_uri()+'?mode=rw',uri=True,timeout=3) as db:
            db.row_factory=sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN IMMEDIATE')
            require(digest(precheck(db))==expected, 'drift_in_transaction')
            msg = reconcile(db,now(),pin)
            validate(db,ev,msg,pin)
            require(db.total_changes==5, 'unexpected_writes')
            db.commit()
            validate(db,ev,msg,pin)
        db.close()
        after=snapshot(pin)
        require(after==before,'process_drift_after_commit')
        opener=build_opener(ProxyHandler({}))
        with opener.open('http://127.0.0.1:8000/v1/health/ready',timeout=6) as response:
            ready=json.load(response)['status']
        save(dest/'after.json',dict(commit=pin,at=now(),message_row=msg,after=after,ready=ready))
        print(json.dumps(dict(ready=ready,processes_unchanged=True,protected=dest.name,
                              recovered=1,reconciled=1,audits=2)))


if __name__=='__main__':
    try:
        run(*sys.argv[1:])
    except Exception as exc:
        # Do not leak record contents, private note recipients or credentials.
        print('stopped',type(exc).__name__,str(exc) if type(exc) is ValueError and re.fullmatch('[a-z_]+',str(exc)) else '')
        raise SystemExit(1)
