"""Reopen one reviewed, stopped AU shared page. Existing owners stay in their original lane."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys

import pilot_preflight as audit

PIN = '7c85d4841977210a9bc4d17560b0a8c27fec5ae9'
ROOT = audit.ROOT
OLD = ROOT / 'releases' / ('pilot-au-' + PIN[:12])
PRE = OLD / 'worker'
EVIDENCE = ROOT / 'backups' / OLD.name
BEFORE = '420c10eda0900889cc152d926017907d64d3debaa60a325b8b7a06b8882dbddd'
PREVIOUS_RELEASE = 'reception-v3-50bbc6ddde80ce88'
SOURCE = '927631c60e3f511d356d044d467f5560858d442b8d1710998cdeb9110ad2df42'
RUNTIME = 'b222c9596374179c6a0d70d49be0e4e53dfa1072c1a0e1043d030877c23f3220'
INVENTORY = (218, '82cdc879ed574b2b50fb64bb6429b3bfa583668d3e7d516f02575cb390934e59')
# This generation finished with no new admissions. The human-owned
# conversation belongs to the earlier generation, which was never migrated.
CLOSED = '1f43ecb72dc84bc968c3cc9da2c9379e5bc560966c88ce73fbc65868e1fcbd3f'
RETIRED_RELEASE = 'reception-v3-728738ba8c4e2f36'
RETIRED_OWNER = 'b952498a8d513daecfee81523e3f71818ec064218cc363c06b4a833b05fcbb97'
OFFER = '4d219d029eeaa12ed1c15d149a8e9c0bb13430bb1182ebfe4e551ecf71b6cf95'
AFTER = '8c23db11d058046d87a45c79a694a3b9361344d00db3361b5f46becd34179e1a'
RELEASE = 'reception-v3-8ef040c7f0221d15'
CHANGES = ('route_choice.py', 'runtime.py', 'service.py')
CONTROL = ('pilot.py', 'pilot_control.py', 'pilot_worker.py')
AUTHORIZED_SOURCE = ({'backend/app/reception_v3/'+f for f in CHANGES}
                     | {'backend/app/'+f for f in CONTROL}
                     | {'scripts/pilot_shared_operator.py', 'scripts/pilot_shared_upgrade.py',
                        'scripts/pilot_preflight.py'})


def require(ok, why):
    if not ok:
        raise ValueError(why)


def pinned(stage, home, *, base=None):
    base = base or sys.modules[__name__]
    require(home != base.OLD and base.OLD.resolve() == base.OLD and base.PRE.resolve() == base.PRE, 'prior_path')
    record = stage.read(base.EVIDENCE / 'receipt.json')
    require(record['pin'] == base.PIN and record['worker']['output_sha'] == base.BEFORE
            and record['probe']['worker_release'] == base.PREVIOUS_RELEASE
            and record['original_revision'] == audit.GUARD_REV
            and record['source_sha'] == base.SOURCE and stage.content_hash(base.OLD/'source') == base.SOURCE
            and record['installed_runtime_sha'] == base.RUNTIME and stage.content_hash(base.OLD/'runtime') == base.RUNTIME
            and audit.check_bundle(base.PRE, base.BEFORE) == record['worker'], 'prior_release_drift')
    require(audit.source_inventory(base.PRE/'backend/app') == base.INVENTORY, 'prior_code')
    return record


def baseline_mount(who, *, base=None):
    base = base or sys.modules[__name__]
    proc = Path('/proc') / str(who)
    target = audit.BACKEND/'app'
    view = proc / 'root' / str(target).lstrip('/')
    rows = [line.split() for line in (proc/'mountinfo').read_text().splitlines()
            if line.split()[4] == str(target) or line.split()[4].startswith(str(target)+'/')]
    require(len(rows)==1 and rows[0][4]==str(target) and 'ro' in rows[0][5].split(',')
            and view.samefile(base.PRE/'backend/app') and audit.source_inventory(view)==base.INVENTORY
            and ('CHINA2GO_PILOT_BUNDLE='+str(base.PRE)).encode() in (proc/'environ').read_bytes().split(b'\0'),
            'prior_mount')


def check_rows(db):
    # Also check for any additional market, guard, pending send or hidden owner.
    settings = list(db.execute("select key,value from app_settings where key glob 'pilot*' or key glob 'market:*' "
                               "or key glob '*market_release*' or key='reception_pilot_batch' order by key"))
    require(len(settings) == 5 and audit.fingerprint(settings)==CLOSED,'not_exact_closed_window')
    batch = json.loads(dict(settings)['reception_pilot_batch'])
    require(batch['status']=='stopped' and batch['release']==PREVIOUS_RELEASE and batch['limit']==1
            and batch['approval']['digest']==OFFER and batch['approval']['shared']
            and batch['members']==[] and batch.get('continuous') is None, 'prior_admission')
    rows = list(db.execute("""select s.conversation_state_id, s.engine_release_id, s.inbox_binding_id,
            c.ai_engine_version, c.ai_engine_release_id, c.inbox_binding_id, c.tenant_id, s.controls,
            s.due_at, s.id from automation_sessions s join conversation_states c on c.id=s.conversation_state_id
            where s.environment='live' and s.engine_version='pilot3'"""))
    check_retired(db, rows, batch)
    return batch


def check_retired(db, rows, batch):
    require(len(rows)==1 and rows[0][1:7]==(RETIRED_RELEASE,4,'pilot3',RETIRED_RELEASE,4,1),
            'previous_owner_changed')
    ctrl=json.loads(rows[0][7])
    member=rows[0][0]
    owner=ctrl.get('_pilot_owner',{})
    require(audit.fingerprint(owner)==RETIRED_OWNER and owner['batch']!=batch['batch']
            and owner['release']==RETIRED_RELEASE and owner['state_id']==member, 'not_the_retired_owner')
    require(ctrl.get('human') and ctrl.get('pilot_retired') and ctrl['simulation']['status']=='stopped'
            and not ctrl['v3'].get('pending_event')
            and rows[0][8] is None and not db.execute("""select 1 from automation_sessions s, json_each(s.messages) m
              where s.id=? and json_extract(m.value,'$.status') in ('draft','submitting') limit 1""",
              (rows[0][9],)).fetchone(), 'previous_customer_not_retired')
    require(db.execute("""select 1 from handoff_tasks where conversation_state_id=? and claimed_at is not null
            and claimed_at>=? limit 1""",(member,owner['started'])).fetchone(), 'advisor_not_confirmed')
    require(not db.execute("select 1 from automation_runs where session_id=? and status in "
            "('running','leased','processing','pending') limit 1",(rows[0][9],)).fetchone(),'old_run_active')


def guard(report):
    require(report['pilot_sessions']==report['pilot_settings']==report['pilot_bindings']==1, 'unexpected_owner_count')
    with closing(sqlite3.connect(audit.DATABASE.as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        check_rows(db)
    return True


def build(target, source, *, base=None):
    base = base or sys.modules[__name__]
    from build_pilot_worker import qualify, write
    require(target.resolve()==target and not target.exists() and target.parent==source.parent, 'fresh_target')
    require(audit.check_bundle(base.PRE, base.BEFORE), 'invalid_prior')
    prior=json.loads((base.PRE/'worker-manifest.json').read_text())
    target.mkdir(mode=0o700)
    revised=dict(prior['files'])
    edits={'backend/app/reception_pilot/'+f:f for f in base.CHANGES}
    controls={'backend/app/'+f for f in base.CONTROL}
    identity='backend/app/reception_pilot/build_identity.py'
    for name, digest in prior['files'].items():
        src=base.PRE/name
        dest=target/name
        require(src.resolve()==src and src.is_relative_to(base.PRE) and dest.is_relative_to(target)
                and sha256(src.read_bytes()).hexdigest()==digest, 'previous_file')
        if name in edits:
            write(dest, qualify((source/'backend/app/reception_v3'/edits[name]).read_text('utf8')))
            revised[name]=sha256(dest.read_bytes()).hexdigest()
            require(revised[name]!=digest,'missing_change')
        elif name in controls:
            write(dest, (source/name).read_text('utf8'))
            revised[name]=sha256(dest.read_bytes()).hexdigest()
            require(revised[name]!=digest, 'missing_control_change')
        elif name!=identity:
            dest.parent.mkdir(exist_ok=True,parents=True)
            dest.write_bytes(src.read_bytes())
    added = set(edits) - prior['files'].keys()
    require(added == {'backend/app/reception_pilot/' + f for f in getattr(base, 'NEW_FILES', ())},
            'unexpected_source_addition')
    for name in sorted(added):
        require(Path(edits[name]).name == edits[name] and edits[name].endswith('.py'), 'bad_new_file')
        write(target/name, qualify((source/'backend/app/reception_v3'/edits[name]).read_text('utf8')))
        revised[name] = sha256((target/name).read_bytes()).hexdigest()
    # The build identity is generated. Refresh only the digest of the shared
    # files. The approved market files and their checksums must not change.
    def shared(files):
        return audit.fingerprint({k:v for k,v in files.items() if not k.startswith(audit.CANDIDATE)})
    old=(base.PRE/identity).read_text('utf8')
    before=shared(prior['files'])
    require(old.startswith('SHARED_DIGEST = '+repr(before)+'\n') and old.count(before)==1,'shared_identity')
    write(target/identity, old.replace(before,shared(revised)))
    revised[identity]=sha256((target/identity).read_bytes()).hexdigest()
    # Pure pilot changes must retain all incumbent modules AND their identity.
    expected = set(edits) | controls
    if controls:
        expected.add(identity)
    else:
        require(revised[identity] == prior['files'][identity], 'shared_identity_changed')
    require({k for k in revised if revised[k]!=prior['files'].get(k)}==expected,
            'unexpected_manifest_delta')
    result=dict(prior,files=revised,output_sha=audit.fingerprint(revised))
    require(result['output_sha']==base.AFTER, 'unexpected_file_change')
    write(target/'worker-manifest.json',json.dumps(result,sort_keys=True,indent=2)+'\n')
    return result


def reopen(previous, batch, digest, release, *, continuous, limit=None, minutes=None):
    # An explicit new instruction reopens this reviewed page. There is no
    # timer renewal and no carry-over of customers from either older run.
    require(previous and previous.get('status')=='stopped' and previous['batch']==batch
            and previous['release']==PREVIOUS_RELEASE and release==RELEASE
            and previous['approval']['digest']==digest==OFFER and previous['approval']['shared']
            and previous['limit']==1 and previous['members']==[] and previous.get('continuous') is None
            and continuous is True and minutes is None and limit is None, 'reopen_not_authorized')
