"""Upgrade exactly the stopped AU admission. No migration of contacts, guards, or data.

This is a separate lifecycle from first installation. Verify the old worker and
one retired, human-claimed customer before building or moving the worker lock.
"""
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

import pilot_preflight as audit

PIN = '3eb09809b5e018f5d8d2be5628a2196d7ad24c51'
ROOT = audit.ROOT
OLD = ROOT / 'releases' / ('pilot-au-' + PIN[:12])
PRE = OLD / 'worker'
EVIDENCE = ROOT / 'backups' / OLD.name
BEFORE = '8c2fa6ead5527da928b032f54b7994b5758a87421f5efbbb20ad7a072dd33346'
PREVIOUS_RELEASE = 'reception-v3-728738ba8c4e2f36'
SOURCE = '7bb3025bbe44b1d4b0585857deeccd5cd60ab5bc1ebd1a9af30e30a92ae326d8'
RUNTIME = 'ac907c1af8e7656e7b23168c08ee99a5a49cfba2fa2153d4607f22464218576a'
INVENTORY = (218, '14aa3efc028b41f896e6c8ff8d9d5f6cc6545cd645780e4c97fd7428628f19b7')
# The operator reviewed these five existing configuration rows together.
# This digest includes the closed generation, membership, guard and dates.
CLOSED = '49bfb56cba0fac3e404355f248280f133af68c45712cd3f505793e55b6304a6d'
OFFER = '4d219d029eeaa12ed1c15d149a8e9c0bb13430bb1182ebfe4e551ecf71b6cf95'
AFTER = '420c10eda0900889cc152d926017907d64d3debaa60a325b8b7a06b8882dbddd'
RELEASE = 'reception-v3-50bbc6ddde80ce88'
CHANGES = ('live.py', 'service.py', 'worker.py')
AUTHORIZED_SOURCE = {'backend/app/reception_v3/'+f for f in CHANGES} | {
    'scripts/stage_pilot_worker.py', 'scripts/pilot_shared_rollout.py',
    'scripts/pilot_shared_operator.py', 'scripts/pilot_shared_upgrade.py', 'scripts/pilot_preflight.py'}


def require(ok, why):
    if not ok:
        raise ValueError(why)


def pinned(stage, home):
    require(home != OLD and OLD.resolve() == OLD and PRE.resolve() == PRE, 'prior_path')
    record = stage.read(EVIDENCE / 'receipt.json')
    require(record['pin'] == PIN and record['worker']['output_sha'] == BEFORE
            and record['probe']['worker_release'] == PREVIOUS_RELEASE
            and record['original_revision'] == audit.GUARD_REV
            and record['source_sha'] == SOURCE and stage.content_hash(OLD/'source') == SOURCE
            and record['installed_runtime_sha'] == RUNTIME and stage.content_hash(OLD/'runtime') == RUNTIME
            and audit.check_bundle(PRE, BEFORE) == record['worker'], 'prior_release_drift')
    require(audit.source_inventory(PRE/'backend/app') == INVENTORY, 'prior_code')
    return record


def baseline_mount(who):
    proc = Path('/proc') / str(who)
    target = audit.BACKEND/'app'
    view = proc / 'root' / str(target).lstrip('/')
    rows = [line.split() for line in (proc/'mountinfo').read_text().splitlines()
            if line.split()[4] == str(target) or line.split()[4].startswith(str(target)+'/')]
    require(len(rows)==1 and rows[0][4]==str(target) and 'ro' in rows[0][5].split(',')
            and view.samefile(PRE/'backend/app') and audit.source_inventory(view)==INVENTORY
            and ('CHINA2GO_PILOT_BUNDLE='+str(PRE)).encode() in (proc/'environ').read_bytes().split(b'\0'),
            'prior_mount')


def check_rows(db):
    # Also check for any additional market, guard, pending send or hidden owner.
    settings = list(db.execute("select key,value from app_settings where key glob 'pilot*' or key glob 'market:*' "
                               "or key glob '*market_release*' or key='reception_pilot_batch' order by key"))
    require(len(settings) == 5 and audit.fingerprint(settings)==CLOSED,'not_exact_closed_window')
    batch = json.loads(dict(settings)['reception_pilot_batch'])
    require(batch['status']=='stopped' and batch['release']==PREVIOUS_RELEASE and batch['limit']==2
            and batch['approval']['digest']==OFFER and batch['approval']['shared']
            and len(batch['members'])==1, 'prior_admission')
    member = batch['members'][0]
    rows = list(db.execute("""select s.conversation_state_id, s.engine_release_id, s.inbox_binding_id,
            c.ai_engine_version, c.ai_engine_release_id, c.inbox_binding_id, c.tenant_id, s.controls,
            s.due_at, s.id from automation_sessions s join conversation_states c on c.id=s.conversation_state_id
            where s.environment='live' and s.engine_version='pilot3'"""))
    require(len(rows)==1 and rows[0][:7]==(member,PREVIOUS_RELEASE,4,'pilot3',PREVIOUS_RELEASE,4,1),
            'previous_owner_changed')
    ctrl=json.loads(rows[0][7])
    require(ctrl.get('human') and ctrl.get('pilot_retired') and ctrl['simulation']['status']=='stopped'
            and ctrl['_pilot_owner']['batch']==batch['batch'] and not ctrl['v3'].get('pending_event')
            and rows[0][8] is None and not db.execute("""select 1 from automation_sessions s, json_each(s.messages) m
              where s.id=? and json_extract(m.value,'$.status') in ('draft','submitting') limit 1""",
              (rows[0][9],)).fetchone(), 'previous_customer_not_retired')
    require(db.execute("""select 1 from handoff_tasks where conversation_state_id=? and claimed_at is not null
            and claimed_at>=? limit 1""",(member,batch['started'])).fetchone(), 'advisor_not_confirmed')
    require(not db.execute("select 1 from automation_runs where session_id=? and status in "
            "('running','leased','processing','pending') limit 1",(rows[0][9],)).fetchone(),'old_run_active')
    return batch


def guard(report):
    require(report['pilot_sessions']==report['pilot_settings']==report['pilot_bindings']==1, 'unexpected_owner_count')
    with closing(sqlite3.connect(audit.DATABASE.as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        check_rows(db)
    return True


def build(target, source):
    from build_pilot_worker import qualify, write
    require(target.resolve()==target and not target.exists() and target.parent==source.parent, 'fresh_target')
    require(audit.check_bundle(PRE, BEFORE), 'invalid_prior')
    prior=json.loads((PRE/'worker-manifest.json').read_text())
    target.mkdir(mode=0o700)
    revised=dict(prior['files'])
    edits={'backend/app/reception_pilot/'+f:f for f in CHANGES}
    for name, digest in prior['files'].items():
        src=PRE/name
        dest=target/name
        require(src.resolve()==src and src.is_relative_to(PRE) and dest.is_relative_to(target)
                and sha256(src.read_bytes()).hexdigest()==digest, 'previous_file')
        if name in edits:
            write(dest, qualify((source/'backend/app/reception_v3'/edits[name]).read_text('utf8')))
            revised[name]=sha256(dest.read_bytes()).hexdigest()
            require(revised[name]!=digest,'missing_change')
        else:
            dest.parent.mkdir(exist_ok=True,parents=True)
            dest.write_bytes(src.read_bytes())
    result=dict(prior,files=revised,output_sha=audit.fingerprint(revised))
    require(result['output_sha']==AFTER, 'unexpected_file_change')
    write(target/'worker-manifest.json',json.dumps(result,sort_keys=True,indent=2)+'\n')
    return result


def continuation(previous, batch, digest, release, limit):
    require(previous and previous.get('status')=='stopped' and previous['batch']==batch
            and previous['release']==PREVIOUS_RELEASE and release==RELEASE
            and previous['approval']['digest']==digest==OFFER and previous['approval']['shared']
            and previous['limit']==2 and previous['limit']-len(previous['members'])==limit==1,
            'continuation_not_authorized')
    until=datetime.fromisoformat(previous['expires'])
    left=int((until-datetime.now(timezone.utc)).total_seconds()//60)
    require(1<=left<360,'window_closed')
    return left
