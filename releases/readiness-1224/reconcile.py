"""Reconcile two identified archival incidents without consuming or dispatching live work.

No channel, app.db or model imports. Run only through guarded_run.py.
"""
from datetime import datetime
import json
import re


def require(value, reason):
    if not value:
        raise ValueError(reason)


def one(db, sql, *args):
    rows = db.execute(sql, args).fetchmany(2)
    require(len(rows) == 1, 'missing_or_ambiguous_evidence')
    return rows[0]


def stamp(s):
    time = datetime.fromisoformat(s.replace('Z', '+00:00'))
    require(time.tzinfo is not None, 'no_timezone')
    return time


def event(db, key, status, direction, private):
    row = one(db, 'SELECT * FROM webhook_events WHERE id=?', key)
    payload = json.loads(row['payload'])
    require(row['status'] == status and row['event'] == payload['event'] == 'message_created'
            and type(payload['id']) is int and str(payload['id']) == row['resource_id']
            and payload['message_type'] == direction and payload['private'] is private
            and 0 <= (stamp(row['received_at']) - stamp(payload['created_at'])).total_seconds() <= 90,
            'event_mismatch')
    conn = one(db, 'SELECT * FROM chatwoot_connections WHERE id=?', row['connection_id'])
    conv = one(db, """SELECT c.*,i.chatwoot_inbox_id FROM conversation_states c
            JOIN inbox_bindings i ON i.id=c.inbox_binding_id AND i.tenant_id=c.tenant_id
            WHERE c.tenant_id=? AND c.chatwoot_conversation_id=?""",
               conn['tenant_id'], payload['conversation']['id'])
    require(conn['account_id'] == row['account_id'] == payload['account']['id']
            and row['inbox_id'] == payload['inbox']['id'] == conv['chatwoot_inbox_id']
            and payload['conversation'].get('inbox_id', row['inbox_id']) == row['inbox_id'],
            'account_or_inbox_mismatch')
    original = dict(conv)
    original.pop('chatwoot_inbox_id')
    return row, payload, original


def evidence(db):
    hook, incoming, customer = event(db, 132305, 'dead', 'incoming', False)
    require(hook['received_at'] == '2026-11-25T14:27:15.898327+00:00' and hook['processed_at'] is None
            and hook['attempts'] == 5 and hook['error_code'] == 'ValidationError'
            and incoming['content_type'] == 'text' and incoming['content']
            and incoming.get('status') == 'sent' and not incoming.get('attachments')
            and isinstance(incoming['content_attributes'], dict), 'unexpected_dead_letter')
    sender = one(db, 'SELECT chatwoot_contact_id FROM contacts WHERE tenant_id=? AND id=?',
                 customer['tenant_id'], customer['contact_id'])
    require(sender[0] == incoming['sender']['id'], 'different_customer')
    require(not db.execute('SELECT 1 FROM message_events WHERE conversation_state_id=? AND chatwoot_message_id=?',
                           (customer['id'], incoming['id'])).fetchone(), 'history_already_present')
    require(db.execute("""SELECT 1 FROM message_events WHERE conversation_state_id=? AND
            chatwoot_message_id>? AND direction='outgoing' AND private=0 AND status='read'
            AND unixepoch(created_at)-unixepoch(?) BETWEEN 1 AND 600 LIMIT 1""",
                       (customer['id'], incoming['id'], incoming['created_at'])).fetchone(), 'no_later_read_reply')
    require(db.execute("""SELECT 1 FROM handoff_tasks WHERE conversation_state_id=?
            AND status='completed' AND unixepoch(completed_at)>unixepoch(?) LIMIT 1""",
                       (customer['id'], incoming['created_at'])).fetchone(), 'no_completed_handoff')

    receipt, sent, target = event(db, 60269, 'live_observed', 'outgoing', True)
    delivery = one(db, 'SELECT * FROM notification_deliveries WHERE id=697')
    notification = one(db, 'SELECT * FROM notifications WHERE id=700')
    handoff = one(db, 'SELECT * FROM handoff_tasks WHERE id=421')
    cid = target['chatwoot_conversation_id']
    require(delivery['notification_id'] == notification['id']
            and delivery['status'] == 'submission_unknown' and delivery['delivered_at'] is None
            and delivery['attempts'] == 1 and delivery['error_code'] == 'dispatch_started'
            and delivery['available_at'] == '2026-11-07T01:34:24.044326+00:00'
            and notification['tenant_id'] == target['tenant_id'] and notification['conversation_id'] == cid
            and notification['event_type'] == 'handoff.overdue'
            and notification['body'] == f'handoff:421 · 会话 #{cid} 已超过 SLA'
            and handoff['conversation_state_id'] == target['id'], 'notification_mismatch')
    require(0 <= (stamp(sent['created_at']) - stamp(delivery['available_at'])).total_seconds() <= 600,
            'receipt_time_mismatch')
    other = one(db, """SELECT n.id FROM notifications n WHERE tenant_id=? AND conversation_id=?
                AND event_type='handoff.overdue' AND abs(unixepoch(created_at)-unixepoch(?))<=600""",
                target['tenant_id'], cid, delivery['available_at'])
    require(other[0] == notification['id'], 'other_notification')
    settings = json.loads(one(db, "SELECT value FROM app_settings WHERE key='notification_settings'")[0])
    require(settings['channel'] == 'chatwoot' and sent['sender']['type'] == 'agent_bot'
            and sent['sender']['id'] == settings['bot_id'], 'sender_mismatch')
    expected = set(settings.get('handoff_notify_agent_ids') or ())
    expected.add(target['assignee_id'] or notification['target_agent_id'] or settings['agent_id'])
    mentions, sep, text = sent['content'].partition('\n')
    summary = '场景：接待提醒\n原因：客户仍在等待，请及时回复。'
    ids = [int(x) for x in re.findall(r'mention://user/(\d+)/', mentions)]
    require(sep and text == summary and sorted(ids) == sorted(expected), 'content_or_recipients_mismatch')
    note = one(db, """SELECT * FROM message_events WHERE conversation_state_id=? AND private=1
                   AND direction='outgoing' AND instr(content,?)>0
                   AND abs(unixepoch(created_at)-unixepoch(?))<=600""",
               target['id'], summary, delivery['available_at'])
    require(note['chatwoot_message_id'] == sent['id'] and note['content'] == sent['content']
            and note['sender_id'] == sent['sender']['id'] and stamp(note['created_at']) == stamp(sent['created_at'])
            and sent.get('status') != 'failed' and note['status'] != 'failed', 'missing_private_receipt')
    return dict(hook=dict(hook), receipt=dict(receipt), customer=dict(customer), target=dict(target),
                delivery=dict(delivery), notification=dict(notification), handoff=dict(handoff), note=dict(note))


def reconcile(db, now, pin):
    require(db.in_transaction and re.fullmatch(r'[a-f0-9]{40}', pin), 'transaction_or_pin_missing')
    ev = evidence(db)
    p = json.loads(ev['hook']['payload'])
    message = db.execute("""INSERT INTO message_events
        (conversation_state_id,chatwoot_message_id,direction,private,content_type,content,status,created_at,
         sender_id,attribution,attachments,content_attributes)
        VALUES(?,?,'incoming',0,'text',?,'sent',?,?,'customer','[]',?)""",
        (ev['customer']['id'], p['id'], p['content'], p['created_at'], p['sender']['id'],
         json.dumps(p['content_attributes'], ensure_ascii=False))).lastrowid
    require(db.execute("""UPDATE webhook_events SET status='history_recovered',processed_at=?
        WHERE id=132305 AND status='dead' AND attempts=5 AND error_code='ValidationError'
        AND processed_at IS NULL""", (now,)).rowcount == 1, 'webhook_changed')
    require(db.execute("""UPDATE notification_deliveries SET status='delivered',delivered_at=?,error_code=NULL
        WHERE id=697 AND notification_id=700 AND status='submission_unknown' AND error_code='dispatch_started'
        AND attempts=1 AND delivered_at IS NULL""", (ev['note']['created_at'],)).rowcount == 1, 'delivery_changed')
    for item, kind, key, detail in (
        ('customer', 'webhook_event', '132305', dict(previous='dead', error='ValidationError', attempts=5,
                                                       message_row=message, outcome='history_recovered')),
        ('target', 'notification_delivery', '697', dict(previous='submission_unknown', error='dispatch_started',
                                                          receipt=60269, outcome='delivered', note=ev['note']['id'])),
    ):
        db.execute("""INSERT INTO audit_logs(tenant_id,user_id,action,resource_type,resource_id,details,created_at)
                   VALUES(?,NULL,'ops.readiness_reconciled',?,?,?,?)""",
                   (ev[item]['tenant_id'], kind, key, json.dumps(dict(detail, commit=pin, dispatched=False)), now))
    for name, table in [('customer', 'conversation_states'), ('target', 'conversation_states'),
                        ('handoff', 'handoff_tasks'), ('notification', 'notifications')]:
        require(dict(one(db, f'SELECT * FROM {table} WHERE id=?', ev[name]['id'])) == ev[name], 'unrelated_change')
    return message
