"""Offline recovery checks using synthetic messages and the real SQLite schema."""
import json
from pathlib import Path
import sqlite3

import pytest
from sqlalchemy import create_engine

from reconcile import reconcile


PIN = 'ab' * 20
NOW = '2026-12-24T08:00:00+00:00'
IN_AT = '2026-11-25T14:27:14.862Z'
DUE = '2026-11-07T01:34:24.044326+00:00'
NOTE_AT = '2026-11-07T01:38:50.082Z'
SUMMARY = '场景：接待提醒\n原因：客户仍在等待，请及时回复。'
NOTE = '[@A](mention://user/17/A) [@B](mention://user/18/B)\n' + SUMMARY


@pytest.fixture
def db(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'backend'))
    for key, value in dict(APP_PROFILE='evaluation', OUTBOUND_MODE='disabled', DATABASE_URL='sqlite://',
                           CHATWOOT_WRITE_ENABLED='false', LIVE_SOP_ENABLED='false',
                           RELAY_BASE_URL='', RELAY_API_TOKEN='').items():
        monkeypatch.setenv(key, value)
    from app import models as m
    from app.automation_models import AutomationSession

    engine = create_engine('sqlite://')
    with engine.begin() as conn:
        conn.exec_driver_sql('PRAGMA foreign_keys=ON')
        m.Base.metadata.create_all(conn)

        def add(model, **fields):
            conn.execute(model.__table__.insert().values(**fields))

        add(m.Tenant, id=1, name='fixture')
        add(m.ChatwootConnection, id=1, tenant_id=1, account_id=33, connection_key='fixture')
        add(m.InboxBinding, id=2, tenant_id=1, chatwoot_inbox_id=44, name='mock')
        for cid in (10, 20):
            add(m.Contact, id=cid, tenant_id=1, chatwoot_contact_id=cid+100)
            add(m.ConversationState, id=cid, tenant_id=1, inbox_binding_id=2, contact_id=cid,
                chatwoot_conversation_id=cid+200, assignee_id=17)
        add(m.User, id=1, email='test@example.invalid', display_name='A', password_hash='synthetic')
        add(AutomationSession, owner_id=1, conversation_state_id=10, environment='live',
            controls={'human': True, 'simulation': {'status': 'stopped'}}, memory={'test': 1})
        add(m.AppSetting, key='notification_settings',
            value={'channel': 'chatwoot', 'agent_id': 19, 'bot_id': 46, 'handoff_notify_agent_ids': [18]})
        for key, mid, cid, created, received, content, sender in (
                (132305, 40, 210, IN_AT, '2026-11-25T14:27:15.898327+00:00',
                 '模拟问题', {'type': 'contact', 'id': 110}),
                (60269, 50, 220, NOTE_AT, '2026-11-07T01:38:51+00:00',
                 NOTE, {'type': 'agent_bot', 'id': 46})):
            private = key == 60269
            payload = dict(id=mid, conversation={'id': cid, 'inbox_id': 44}, account={'id': 33},
                           inbox={'id': 44}, sender=sender, event='message_created', created_at=created,
                           message_type='outgoing' if private else 'incoming', private=private, status='sent',
                           content=content, content_type='text', content_attributes={'test': True})
            add(m.WebhookEvent, id=key, connection_id=1, event='message_created', account_id=33,
                inbox_id=44, resource_id=str(mid), idempotency_key=str(key), payload=payload,
                received_at=received, attempts=0 if private else 5, status='live_observed' if private else 'dead',
                error_code=None if private else 'ValidationError', processed_at=received if private else None)
        add(m.MessageEvent, id=1, conversation_state_id=10, chatwoot_message_id=41, direction='outgoing',
            private=False, status='read', created_at='2026-11-25T14:28:01+00:00', content='模拟回复')
        add(m.MessageEvent, id=2, conversation_state_id=20, chatwoot_message_id=50, direction='outgoing',
            private=True, status='sent', sender_id=46, content=NOTE, created_at=NOTE_AT)
        add(m.HandoffTask, id=421, conversation_state_id=20, status='completed', completed_at=NOW)
        add(m.HandoffTask, id=422, conversation_state_id=10, status='completed', completed_at=NOW)
        add(m.Notification, id=700, tenant_id=1, conversation_id=220, title='模拟提醒', created_at=DUE,
            event_type='handoff.overdue', body='handoff:421 · 会话 #220 已超过 SLA')
        add(m.NotificationDelivery, id=697, notification_id=700, status='submission_unknown',
            delivered_at=None, attempts=1, available_at=DUE, error_code='dispatch_started')
    try:
        with engine.connect() as conn:
            raw = conn.connection.driver_connection
            raw.row_factory = sqlite3.Row
            yield raw
    finally:
        engine.dispose()


def snapshot(db):
    tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {name: [dict(row) for row in db.execute(f'SELECT * FROM "{name}" ORDER BY rowid')] for name, in tables}


def test_archive_and_reconcile_are_atomic_and_never_replay(db):
    before = snapshot(db)
    db.execute('BEGIN IMMEDIATE')
    mid = reconcile(db, NOW, PIN)
    assert db.in_transaction
    after = snapshot(db)
    changed = {k for k in before if before[k] != after[k]}
    assert changed == {'webhook_events', 'message_events', 'notification_deliveries', 'audit_logs'}
    assert after['webhook_events'][0] == before['webhook_events'][0]
    assert after['webhook_events'][1] == dict(before['webhook_events'][1], status='history_recovered', processed_at=NOW)
    assert after['message_events'][:-1] == before['message_events']
    message = after['message_events'][-1]
    assert message['id'] == mid and message['chatwoot_message_id'] == 40
    assert message['conversation_state_id'] == 10 and message['sender_id'] == 110
    assert message['direction'] == 'incoming' and not message['private'] and message['attribution'] == 'customer'
    assert message['content'] == '模拟问题' and message['created_at'] == IN_AT
    assert json.loads(message['content_attributes']) == {'test': True}
    assert after['notification_deliveries'] == [
        dict(before['notification_deliveries'][0], status='delivered', delivered_at=NOTE_AT, error_code=None)]
    audit = after['audit_logs']
    assert len(audit) == 2
    details = {r['resource_id']: json.loads(r['details']) for r in audit}
    assert details['132305']['message_row'] == mid
    assert details['697']['receipt'] == 60269 and details['697']['error'] == 'dispatch_started'
    assert all(d['commit'] == PIN and d['dispatched'] is False for d in details.values())
    assert '模拟问题' not in str(details) and 'mention://' not in str(details)
    db.rollback()
    assert before == snapshot(db)
    db.execute('BEGIN IMMEDIATE')
    reconcile(db, NOW, PIN)
    db.commit()
    db.execute('BEGIN IMMEDIATE')
    with pytest.raises(ValueError):
        reconcile(db, NOW, PIN)
    assert snapshot(db) == after


@pytest.mark.parametrize('mutation', [
    "UPDATE webhook_events SET attempts=4 WHERE id=132305",
    "UPDATE webhook_events SET error_code='Other' WHERE id=132305",
    "UPDATE webhook_events SET payload=json_set(payload,'$.sender.id',120) WHERE id=132305",
    "UPDATE webhook_events SET payload=json_set(payload,'$.conversation.id',220) WHERE id=132305",
    "UPDATE webhook_events SET payload=json_set(payload,'$.conversation.inbox_id',9) WHERE id=132305",
    "UPDATE webhook_events SET payload=json_set(payload,'$.account.id',99) WHERE id=60269",
    "UPDATE webhook_events SET payload=json_set(payload,'$.sender.type','user') WHERE id=60269",
    "UPDATE webhook_events SET payload=json_set(payload,'$.sender.id',47) WHERE id=60269",
    "UPDATE webhook_events SET payload=json_set(payload,'$.content','wrong') WHERE id=60269",
    "UPDATE webhook_events SET payload=json_set(payload,'$.status','failed') WHERE id=60269",
    "UPDATE webhook_events SET resource_id='99' WHERE id=60269",
    "UPDATE message_events SET conversation_state_id=20 WHERE id=1",
    "UPDATE message_events SET status='sent' WHERE id=1",
    "UPDATE message_events SET created_at='2026-11-25T14:26:00Z' WHERE id=1",
    "UPDATE message_events SET private=1 WHERE id=1",
    "UPDATE message_events SET content='other' WHERE id=2",
    "UPDATE message_events SET chatwoot_message_id=999 WHERE id=2",
    "UPDATE message_events SET private=0 WHERE id=2",
    "UPDATE message_events SET conversation_state_id=10 WHERE id=2",
    "UPDATE handoff_tasks SET conversation_state_id=10 WHERE id=421",
    "UPDATE handoff_tasks SET status='pending' WHERE id=422",
    "UPDATE notification_deliveries SET status='retry' WHERE id=697",
    "UPDATE notifications SET body='other' WHERE id=700",
    "UPDATE notifications SET conversation_id=210 WHERE id=700",
    "UPDATE conversation_states SET assignee_id=16 WHERE id=20",
    "INSERT INTO notifications(id,tenant_id,event_type,title,body,conversation_id,created_at) "
    "SELECT 701,tenant_id,event_type,title,body,conversation_id,created_at FROM notifications WHERE id=700",
    "INSERT INTO message_events(conversation_state_id,chatwoot_message_id,direction,private,content_type,"
    "content,status,sender_id,attribution,attachments,content_attributes,created_at) "
    "SELECT conversation_state_id,51,direction,private,content_type,content,status,sender_id,attribution,"
    "attachments,content_attributes,created_at FROM message_events WHERE id=2",
])
def test_wrong_missing_or_ambiguous_evidence_fails_before_writes(db, mutation):
    db.execute(mutation)
    db.commit()
    before = snapshot(db)
    db.execute('BEGIN IMMEDIATE')
    with pytest.raises(ValueError):
        reconcile(db, NOW, PIN)
    assert snapshot(db) == before


def test_failed_last_update_rolls_back_history_and_status(db):
    db.execute("""CREATE TRIGGER prevent_delivery BEFORE UPDATE ON notification_deliveries
                  BEGIN SELECT RAISE(IGNORE); END""")
    before = snapshot(db)
    with pytest.raises(ValueError, match='delivery_changed'):
        with db:
            db.execute('BEGIN IMMEDIATE')
            reconcile(db, NOW, PIN)
    assert snapshot(db) == before


def test_no_autocommit_or_invalid_pin(db):
    before = snapshot(db)
    with pytest.raises(ValueError, match='transaction_or_pin_missing'):
        reconcile(db, NOW, PIN)
    db.execute('BEGIN IMMEDIATE')
    with pytest.raises(ValueError, match='transaction_or_pin_missing'):
        reconcile(db, NOW, 'not-a-git-pin')
    assert snapshot(db) == before
