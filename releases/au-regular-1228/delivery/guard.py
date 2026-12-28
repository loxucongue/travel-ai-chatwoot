"""Versioned AU publication, including the original owner and immutable entry checks."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

import pilot_continuous_upgrade as prior
from pilot_continuous_upgrade import previous, require, audit, OWNER_RELEASE, RETIRED, authorization

ROOT = Path(__file__).resolve().parents[1]
INFO = json.loads((ROOT/'release.json').read_bytes())
KEY = 'market:1:4:150774'
OFFER = INFO['old_digest']
NEW = INFO['new_digest']
AUTH = {"1":"9c8fa8848b031005683f3c5522d7421e09cb84cbd3f2f5238e08b4ad3b7f06cf","2":"d64f4a4ef46697e9ff4daed7a31f21732f34f07d7da90509af2d3d58ecd5f7a2","3":"ebcaf227fdfeef7dfd35c836fbf20fff2c9f50ec330c81518b4ceb68725a6ae5"}
MIN_MEMBERS = 9
OWNERS = '3de253da8ab5ea79e92fea849d354bffd333211eb5b02ce684954dd3887d5043'
UNCHANGED = '338ed2dda17719c63914d13ff0b81c1f28b9474a8debe48110adccf239eba9c5'
PRIOR_SCOPE = '94e31a582e000373f3757363c7bee4658bae02c1d3d2c972891060ae1ffa2d40'


def version(revision):
    require(revision in (1, 2, 3), 'unplanned_market_version')
    return 2 if revision == 2 else 1


def offer(revision):
    return NEW if version(revision) == 2 else OFFER


def release(revision):
    return INFO['target'] if version(revision) == 2 else INFO['source']


def grant(revision):
    return f'{OWNER_RELEASE}:{release(revision)}:{AUTH[str(revision)]}'


def current_revision():
    with closing(sqlite3.connect(audit.DATABASE.as_uri()+'?mode=ro', uri=True, timeout=3)) as db:
        db.execute('PRAGMA query_only=ON')
        return json.loads(db.execute("select value from app_settings where key=?", (KEY,)).fetchone()[0])['revision']


def check_rows(db, *, expected=None):
    settings = list(db.execute("select key,value from app_settings where key glob 'pilot*' or key glob 'market:*' "
                               "or key glob '*market_release*' or key='reception_pilot_batch' order by key"))
    scope = [(k,v) for k,v in settings if k != 'reception_pilot_batch' and not k.startswith('pilot_advisor:')]
    raw = dict(settings)
    state = json.loads(raw[KEY])
    revision = state['revision']
    active = version(revision)
    digest = offer(revision)
    require((expected is None or expected == revision) and state == dict(
        active=active, latest=min(2, revision), draft=None, revision=revision), 'market_phase')
    require(audit.fingerprint([(k,v) for k,v in scope if k not in (KEY, KEY+':v:2')]) == UNCHANGED
            and len(scope) == 3 + min(revision,2), 'other_market_changed')
    if revision == 1:
        require(audit.fingerprint(scope) == PRIOR_SCOPE and prior.check_rows(db) >= MIN_MEMBERS, 'prior_scope')
    else:
        full = json.loads(raw[KEY+':v:2'])
        payload = {k:v for k,v in full.items() if k not in (
            'version','author_id','reviewer_id','saved_at','published_at','digest')}
        require(full['version']==2 and full['reviewer_id']==full['author_id']
                and full['published_at'] and full['saved_at'] and full['digest']==NEW
                and sha256(json.dumps(payload,sort_keys=True,ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()==NEW, 'changed_v2')
        actions = list(db.execute("SELECT action,json_extract(details,'$.revision'),json_extract(details,'$.active'),"
            "json_extract(details,'$.digest') FROM audit_logs WHERE resource_type='inbox_binding' "
            "and resource_id='4' and tenant_id=1 and action in ('market.publish','market.rollback') "
            "and json_extract(details,'$.revision')>=2 order by id"))
        require(actions==[('market.publish',2,2,NEW),('market.rollback',3,1,OFFER)][:revision-1], 'publication_audit')
    batch = json.loads(raw['reception_pilot_batch'])
    require(batch.get('status')=='running' and authorization(batch)==AUTH[str(revision)]
            and batch['release']==OWNER_RELEASE and batch['continuous'] is True and not batch['members']
            and batch['mode']=='automatic' and batch['approval']['digest']==digest
            and batch['approval']['revision']==revision and batch['approval']['version']==active
            and batch['approval']['shared'] and batch['approval']['market']=='au_page', 'active_admission')
    original = dict(batch['approval'], version=1, revision=1, digest=OFFER)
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
                chatwoot_inbox_id=150774, version=active, digest=digest, conversation_state_id=row[0]), 'wrong_market_pin')
        if len(owners) in RETIRED:
            require(ctrl.get('pilot_retired') == RETIRED[len(owners)], 'human_session_reactivated')
        if ctrl.get('pilot_retired'):
            live = ctrl.get('v3') or {}
            require(ctrl.get('human') is True and (ctrl.get('simulation') or {}).get('status') == 'stopped'
                    and row[8] is None and not any(live.get(k) for k in (
                        'delivery_due_at', 'pending_event', 'next_check_at')), 'human_session_active')
        owners.append(dict(owner, approval=original))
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
