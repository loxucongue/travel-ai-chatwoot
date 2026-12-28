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

PIN = '71e6f86c04c53176dce8e57921c0b43160b640ba'
OLD = audit.ROOT / 'releases' / ('pilot-au-' + PIN[:12])
PRE = OLD / 'worker'
EVIDENCE = audit.ROOT / 'backups' / OLD.name
BEFORE = 'e45f1279ecacc39ca21a12a01dd319a831e8f9715365281f2383c5ee1be55167'
PREVIOUS_RELEASE = 'reception-v3-ad91cd0ee334f50c'
# Admission and customer ownership never change on a continuous upgrade.
# The previous process already runs under a grant for that original owner.
OWNER_RELEASE = 'reception-v3-8ef040c7f0221d15'
SOURCE = 'fe6e944551c856a1af333e1aeb982714842bb9c6833fe4cee15789a1f3829b54'
RUNTIME = '5431cb9a432056a2fcfea32b479c9d87c796f01673faa7f8631a118c0903853b'
INVENTORY = (220, '8876718620fae0f10b0e3d919bc739a142251f0b7a79113a990729b0ed0cb888')
OFFER = previous.OFFER
CONFIG = '94e31a582e000373f3757363c7bee4658bae02c1d3d2c972891060ae1ffa2d40'
AUTH = '9c8fa8848b031005683f3c5522d7421e09cb84cbd3f2f5238e08b4ad3b7f06cf'
MIN_MEMBERS = 7
OWNERS = '2ef357b78b5ac53ac1b2b60838a858fb9709d8121150c41eb094d824018f2616'
RETIRED = {2: 'intake_blocked', 6: 'human_reply'}  # Positions in the signed owner sequence.
AFTER = 'be444bffa3cbcdec9a6bbf57f53e70e398f7e92d3b7ddcb39bd7cf0f81628577'
RELEASE = 'reception-v3-1fe79e979b81d2cb'
ENV = 'CHINA2GO_CONTINUOUS_EXECUTION'
NEW_FILES = ()
CHANGES = ('consultation.py', 'fare_date_source.py', 'inbound_terms.py',
           'page_response.py', 'route_choice.py', 'runtime.py')
CONTROL = ()
AUTHORIZED_SOURCE = ({'backend/app/reception_v3/' + f for f in CHANGES}
                     | {'scripts/pilot_continuous_upgrade.py', 'scripts/pilot_shared_upgrade.py',
                        'scripts/pilot_shared_rollout.py'})


def previous_grant():
    return f'{OWNER_RELEASE}:{PREVIOUS_RELEASE}:{AUTH}'


def grant():
    return f'{OWNER_RELEASE}:{RELEASE}:{AUTH}'


def pinned(stage, home):
    return previous.pinned(stage, home, base=sys.modules[__name__])


def baseline_mount(who):
    previous.baseline_mount(who, base=sys.modules[__name__])
    environ = (Path('/proc') / str(who) / 'environ').read_bytes()
    require([v for v in environ.split(b'\0') if v.startswith((ENV + '=').encode())]
            == [(ENV + '=' + previous_grant()).encode()], 'prior_execution_override')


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
            and batch['release'] == OWNER_RELEASE and batch['continuous'] is True and not batch['members']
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
        require(row[1:7] == (OWNER_RELEASE, 4, 'pilot3', OWNER_RELEASE, 4, 1)
                and row[13] and row[10] and row[12], 'wrong_owner_scope')
        ctrl = json.loads(row[7])
        owner = dict(base, state_id=row[0], conversation_id=row[10], team_id=row[11],
                     contact_id=row[12], remote_contact_id=row[13])
        require(owner == ctrl.get('_pilot_owner'), 'owner_changed')
        require(ctrl.get('_market_release') == dict(tenant_id=1, inbox_binding_id=4,
                chatwoot_inbox_id=150774, version=1, digest=OFFER, conversation_state_id=row[0]), 'wrong_market_pin')
        if len(owners) in RETIRED:
            require(ctrl.get('pilot_retired') == RETIRED[len(owners)], 'human_session_reactivated')
        if ctrl.get('pilot_retired'):
            live = ctrl.get('v3') or {}
            require(ctrl.get('human') is True and (ctrl.get('simulation') or {}).get('status') == 'stopped'
                    and row[8] is None and not any(live.get(k) for k in (
                        'delivery_due_at', 'pending_event', 'next_check_at')), 'human_session_active')
        owners.append(owner)
        sessions.add(row[9])
    # Existing customers stay in their original order. Additional organic
    # customers must pass the same owner, release, binding and approval checks.
    require(len(owners) >= MIN_MEMBERS and audit.fingerprint(owners[:MIN_MEMBERS]) == OWNERS, 'lost_existing_customer')
    for k, value in settings:
        if k.startswith('pilot_advisor:'):
            note = json.loads(value)
            require(note.get('batch') == batch['batch'] and note.get('session') in sessions
                    and k == f"{k.split(':')[0]}:{OWNER_RELEASE}:{note['session']}"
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
