"""One signed, continuous shared-page upgrade. No start, stop or settings writes."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys

import pilot_preflight as audit
import pilot_shared_upgrade as previous
from pilot_shared_upgrade import require

PIN = '3523133995d44a360f187b59e626d76f73e1770f'
OLD = audit.ROOT / 'releases' / ('pilot-au-' + PIN[:12])
PRE = OLD / 'worker'
EVIDENCE = audit.ROOT / 'backups' / OLD.name
BEFORE = '8c23db11d058046d87a45c79a694a3b9361344d00db3361b5f46becd34179e1a'
PREVIOUS_RELEASE = 'reception-v3-8ef040c7f0221d15'
SOURCE = '54d4561482ae8e88b3666d227b791e1d24cc4b505f926b9f7842b39fc739c37a'
RUNTIME = '6d073c0fc46a0effd05110adf4d4592772a8f65577c88f602f84a3144616ebfe'
INVENTORY = (218, '8b35b5d88f3f9b749795b201078adf7a4a05e5bd836f4d867ab548db43e33415')
OFFER = previous.OFFER
CONFIG = '94e31a582e000373f3757363c7bee4658bae02c1d3d2c972891060ae1ffa2d40'
AUTH = '9c8fa8848b031005683f3c5522d7421e09cb84cbd3f2f5238e08b4ad3b7f06cf'
OWNERS = '1bafd86c075c7800779e998e7ac2690f6d318874b4462569278f59461a8ac59f'
AFTER = 'f0a052cfdcecb8e529da2991890c89fc7332f89c73db829bc9ac34e07e5830d5'
RELEASE = 'reception-v3-0215ae52a95e4584'
ENV = 'CHINA2GO_CONTINUOUS_EXECUTION'
NEW_FILES = ('au_fare_card.py', 'page_response.py')
CHANGES = NEW_FILES + ('context_routes.py', 'inbound_terms.py', 'live.py', 'party_quotes.py',
                       'pilot_advisor_inbox.py', 'runtime.py', 'service.py')
CONTROL = ('pilot.py', 'pilot_control.py')
AUTHORIZED_SOURCE = ({'backend/app/reception_v3/' + f for f in CHANGES}
                     | {'backend/app/' + f for f in CONTROL}
                     | {'scripts/' + f + '.py' for f in (
                         'pilot_continuous_upgrade', 'pilot_shared_upgrade', 'pilot_shared_operator',
                         'pilot_shared_rollout', 'pilot_preflight', 'stage_pilot_worker')})


def grant():
    return f'{PREVIOUS_RELEASE}:{RELEASE}:{AUTH}'


def pinned(stage, home):
    return previous.pinned(stage, home, base=sys.modules[__name__])


def baseline_mount(who):
    previous.baseline_mount(who, base=sys.modules[__name__])
    environ = (Path('/proc') / str(who) / 'environ').read_bytes()
    require(not any(v.startswith((ENV + '=').encode()) for v in environ.split(b'\0')), 'prior_execution_override')


def build(target, source):
    return previous.build(target, source, base=sys.modules[__name__])


def authorization(batch):
    value = {k: v for k, v in batch.items() if k != 'status'}
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def check_rows(db):
    settings = list(db.execute("select key,value from app_settings where key glob 'pilot*' or key glob 'market:*' "
                               "or key glob '*market_release*' or key='reception_pilot_batch' order by key"))
    scope = [(k, v) for k, v in settings if k != 'reception_pilot_batch' and not k.startswith('pilot_advisor:')]
    require(len(scope) == 4 and audit.fingerprint(scope) == CONFIG, 'active_market_changed')
    batch = json.loads(dict(settings).get('reception_pilot_batch', '{}'))
    require(batch.get('status') == 'running' and authorization(batch) == AUTH
            and batch['release'] == PREVIOUS_RELEASE and batch['continuous'] is True and not batch['members']
            and batch['mode'] == 'automatic' and batch['approval']['digest'] == OFFER
            and batch['approval']['shared'] and batch['approval']['market'] == 'au_page', 'active_admission')
    base = {k: v for k, v in batch.items() if k not in ('status', 'members')}
    rows = list(db.execute("""select s.conversation_state_id, s.engine_release_id, s.inbox_binding_id,
          c.ai_engine_version, c.ai_engine_release_id, c.inbox_binding_id, c.tenant_id, s.controls, s.due_at, s.id,
          c.chatwoot_conversation_id, c.team_id, c.contact_id, t.chatwoot_contact_id
          from automation_sessions s left join conversation_states c on c.id=s.conversation_state_id
          left join contacts t on t.id=c.contact_id and t.tenant_id=c.tenant_id
          where s.environment='live' and s.engine_version='pilot3' order by s.id"""))
    require(len(rows) == len({row[0] for row in rows}) == db.execute(
        "select count(*) from conversation_states where ai_engine_version='pilot3'").fetchone()[0], 'orphan_owner')
    previous.check_retired(db, [row for row in rows if row[1] == previous.RETIRED_RELEASE], batch)
    owners, sessions = [], set()
    for row in rows:
        if row[1] == previous.RETIRED_RELEASE:
            continue
        require(row[1:7] == (PREVIOUS_RELEASE, 4, 'pilot3', PREVIOUS_RELEASE, 4, 1)
                and row[13] and row[10] and row[12], 'wrong_owner_scope')
        ctrl = json.loads(row[7])
        owner = dict(base, state_id=row[0], conversation_id=row[10], team_id=row[11],
                     contact_id=row[12], remote_contact_id=row[13])
        require(owner == ctrl.get('_pilot_owner'), 'owner_changed')
        require(ctrl.get('_market_release') == dict(tenant_id=1, inbox_binding_id=4,
                chatwoot_inbox_id=150774, version=1, digest=OFFER, conversation_state_id=row[0]), 'wrong_market_pin')
        owners.append(owner)
        sessions.add(row[9])
    # Existing customers stay in their original order. Additional organic
    # customers must pass the same owner, release, binding and approval checks.
    require(len(owners) >= 2 and audit.fingerprint(owners[:2]) == OWNERS, 'lost_existing_customer')
    for k, value in settings:
        if k.startswith('pilot_advisor:'):
            note = json.loads(value)
            require(note.get('batch') == batch['batch'] and note.get('session') in sessions
                    and k == f"{k.split(':')[0]}:{PREVIOUS_RELEASE}:{note['session']}"
                    and db.execute('select 1 from automation_runs where id=? and session_id=?',
                                   (note.get('run'), note['session'])).fetchone(), 'unknown_advisor_link')
    return len(sessions)


def guard(report):
    with closing(sqlite3.connect(audit.DATABASE.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        require(check_rows(db) + 1 == report['pilot_sessions'] == report['pilot_bindings']
                and report['pilot_settings'] == 1, 'continuous_window_race')
    return True


def idle(db):
    if db.execute('''select 1 from automation_sessions where environment='live' and engine_version='pilot3'
                  and (due_at is not null or json_extract(controls,'$.v3.pending_event') is not null) limit 1''').fetchone():
        return False
    return no_inflight(db)


def no_inflight(db):
    # A completed row can retain its last lease identifier. Only the run
    # lifecycle and the send/draft state describe in-flight work.
    if db.execute("""select 1 from automation_sessions s where s.environment='live' and s.engine_version='pilot3'
            and (json_extract(s.controls,'$.v3.delivery_due_at') is not null
                 or exists (select 1 from automation_runs r where r.session_id=s.id
                          and r.status in ('running','leased','pending','processing'))
                 or exists (select 1 from json_each(s.messages) m
                          where json_extract(m.value,'$.status') in ('draft','submitting','sending'))) limit 1""").fetchone():
        return False
    return not db.execute("""select 1 from outbound_messages o join conversation_states c
                  on c.id=o.conversation_state_id where c.ai_engine_version='pilot3'
                  and o.status in ('sending','submitting','pending','queued','unknown','submission_unknown') limit 1""").fetchone()
