"""Run against the assembled worker. All notifications go to an HTTP mock."""
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest
import respx
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import live_reply, notification_dispatch, webhook_recovery
from app.automation_models import AutomationRun, AutomationSession
from app.chatwoot import ChatwootClient
from app.config import settings
from app.db import Base
from app.models import (AdvisorAssignment, AppSetting, ChatwootConnection, ConversationState,
                        HandoffTask, InboxBinding, MessageEvent, Notification, NotificationDelivery,
                        OutboundMessage, Tenant, utcnow)
from app.reception_v3 import live, service
from app.runtime_settings import dt
from app.webhook_ingest import ingest_payload
from app.models import WebhookEvent


IG = 'Channel::Instagram'
CONFIG = dict(enabled=True, channel='chatwoot', event_types=['handoff.created', 'handoff.overdue'],
              agent_id=7, bot_id=8, handoff_notify_agent_ids=[7, 9, 10], assign_on_handoff=True)
REMOTE = dict(id=2427, inbox_id=152413, channel=IG, status='open', labels=['ai'])
ACCOUNT = 180474
URL = f'https://chatwoot.invalid/api/v1/accounts/{ACCOUNT}/conversations/2427'
MID = 1112208192


@pytest.fixture()
def setup(monkeypatch):
    monkeypatch.setattr(settings, 'app_profile', 'live_reply')
    monkeypatch.setattr(settings, 'outbound_mode', 'live')
    monkeypatch.setattr(settings, 'chatwoot_write_enabled', True)
    monkeypatch.setattr(settings, 'live_reply_inbox_id', REMOTE['inbox_id'])
    monkeypatch.setattr(settings, 'live_reply_account_id', ACCOUNT)
    monkeypatch.setattr(notification_dispatch, 'client_for',
                        lambda _: ChatwootClient('https://chatwoot.invalid', ACCOUNT, 'fake'))
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    older = (dt(utcnow()) - timedelta(minutes=30)).isoformat()
    with factory() as db:
        db.add_all([Tenant(id=1), AppSetting(key='notification_settings', value=CONFIG),
                    AppSetting(key='live_reply', value={'armed_at':older}),
                    ChatwootConnection(id=1, tenant_id=1, account_id=ACCOUNT, connection_key='test'),
                    InboxBinding(id=6, name='test', tenant_id=1, chatwoot_inbox_id=REMOTE['inbox_id'], channel_type=IG),
                    ConversationState(id=1, inbox_binding_id=6, tenant_id=1, chatwoot_conversation_id=REMOTE['id'],
                                      ai_mode='enabled', ai_label_present=True, effective_ai_state='AI_ACTIVE'),
                    AutomationSession(id=1, owner_id=1, conversation_state_id=1, environment='live', mode='journey',
                        inbox_binding_id=6, controls={'simulation':{'status':'running'},
                            'v3':{'opening_started':True, 'buffered_questions':[]}})])
        db.commit()
    with respx.mock(assert_all_called=False) as router, factory() as db:
        router.get(URL).respond(200, json=REMOTE)
        note = router.post(URL+'/messages').respond(
            200, json={'id':95, 'private':True, 'sender':{'type':'agent_bot', 'id':8}})
        yield SimpleNamespace(db=db, factory=factory, router=router, note=note,
            conversation=db.get(ConversationState, 1), row=db.get(AutomationSession, 1))
    engine.dispose()


def payload(mid=MID, **overrides):
    return dict(dict(event='message_updated', account={'id':ACCOUNT}, conversation=REMOTE,
        id=mid, message_type='incoming', content='This message was deleted', content_type='text',
        created_at=utcnow(), private=False, content_attributes={'deleted':True}), **overrides)


def mirror(s, **overrides):
    result = ingest_payload(s.db, s.db.get(ChatwootConnection, 1), payload(**overrides))
    if not result.duplicate:
        event = s.db.get(WebhookEvent, result.event_id)
        live_reply.mirror_event(s.db, event)
        assert event.status == 'live_observed'


def seed(s, text='LINE abc_99999', attachments=None, mid=MID):
    m = MessageEvent(conversation_state_id=1, chatwoot_message_id=mid, direction='incoming',
                     attachments=attachments or [], content=text, created_at=utcnow())
    s.db.add(m)
    s.conversation.last_customer_message_at = m.created_at
    s.conversation.last_message = text
    service.add_message(s.db, s.row, text, f'cw-{mid}', attachments=attachments)
    s.db.commit()
    return m


def plan(s):
    state = service.state(s.row)
    state.update(pending_event=None, buffered_questions=[], next_check_at=utcnow(),
                 post_quote_pending=True, interaction_pending={'due_at':utcnow()})
    service.append_plan(s.row, state, [{'content':'請提供 LINE', 'content_type':'text'}], 'reply', 1)
    service.save(s.row, state)
    s.db.commit()


def dispatch(s):
    assert notification_dispatch.process_notification_delivery(s.factory)
    s.db.expire_all()
    return s.db.scalar(select(NotificationDelivery))


@pytest.mark.parametrize('text,attachment,expected', [
    ('LINE abc_99999', None, '文字訊息'), ('費用多少呢？', None, '詢問費用'),
    ('請問幾號出發？', None, '詢問團期'), ('👍', None, '表情符號'),
    ('王小明', None, '文字訊息'), ('<@all> https://private.invalid', None, '文字訊息'),
    ('+885123456789', None, '文字訊息'), ('ID：ABC-123', None, '文字訊息'),
    ('圖說', 'image', '圖片'), ('https://private.invalid', 'ig_post', 'IG 貼文分享')])
def test_private_once_no_leak_and_no_ai_timer(setup, text, attachment, expected):
    s = setup
    m = seed(s, text, [{'file_type':attachment, 'extension':'jpg', 'data_url':'private.invalid'}] if attachment else [])
    plan(s)
    generation = s.row.generation
    mirror(s)
    mirror(s, status='read')
    assert not m.content and not m.attachments and m.content_attributes['deleted']
    assert not s.conversation.last_customer_message_at
    assert s.row.generation == generation + 1
    assert not any(v.get('status') == 'draft' for v in s.row.messages)
    service.advance(s.row, (dt(utcnow()) + timedelta(minutes=16)).isoformat())
    value = service.state(s.row)
    assert not any(value.get(k) for k in ('pending_event', 'next_check_at', 'interaction_pending', 'post_quote_pending'))
    assert s.row.controls['simulation']['status'] == 'running'
    assert dispatch(s).status == 'delivered'
    assert not notification_dispatch.process_notification_delivery(s.factory)
    assert len(s.router.calls) == 2 and s.note.call_count == 1
    data = json.loads(s.note.calls.last.request.content)
    assert data['private'] is True and expected in data['content'] and '台北時間' in data['content']
    assert text not in data['content'] and 'private.invalid' not in data['content'] and '@' not in data['content']
    assert not s.db.scalar(select(HandoffTask)) and not s.db.scalar(select(OutboundMessage))
    assert s.db.scalar(select(AdvisorAssignment)).status == 'synced'


def test_two_post_shares_and_duplicate_callbacks(setup):
    s = setup
    for mid in (MID, MID+1):
        seed(s, '', [{'file_type':'ig_post','extension':'jpg'}], mid)
    for mid in (MID+1, MID, MID+1):
        mirror(s, mid=mid)
    assert len(s.db.scalars(select(Notification)).all()) == 2
    assert dispatch(s) and dispatch(s)
    assert s.note.call_count == 2 and not notification_dispatch.process_notification_delivery(s.factory)


def test_recall_precedes_create_and_delayed_snapshot(setup):
    s = setup
    mirror(s)
    mirror(s, event='message_created', content='stale', content_attributes={})
    mirror(s, content='stale', content_attributes={'deleted':False})
    assert not s.row.messages
    m = s.db.scalar(select(MessageEvent))
    assert not m.content and m.content_attributes == {'deleted':True}


@pytest.mark.parametrize('withdraw', [MID, MID + 1])
def test_other_buffered_question_survives(setup, withdraw):
    s = setup
    seed(s, '九月？')
    seed(s, '兩人', mid=MID+1)
    mirror(s, mid=withdraw)
    value = service.state(s.row)
    assert value.get('pending_event') == 'customer_message'
    assert value['buffered_questions'] == [f'cw-{MID*2+1-withdraw}']
    assert s.row.due_at


def test_old_withdrawal_does_not_cancel_new_answer(setup):
    s = setup
    seed(s)
    seed(s, '西藏八天價格？', mid=MID+1)
    plan(s)
    generation = s.row.generation
    mirror(s)
    assert s.row.generation == generation and s.row.messages[-1]['status'] == 'draft'
    assert s.conversation.last_message == '西藏八天價格？'


def test_private_human_outgoing_or_spoof_ignored(setup):
    for changes in ({'private':True}, {'content_attributes':{}}, {'content_attributes':{'deleted':'true'}},
                    {'content_attributes':{'deleted':True, 'external_echo':True}}, {'message_type':'outgoing'}):
        event = SimpleNamespace(payload=payload(**changes), event='message_updated',
                                inbox_id=152413, account_id=ACCOUNT, connection_id=1)
        assert not live.consume_ig_recall(setup.db, event, True)
    assert not setup.db.scalar(select(Notification))


def test_human_control_survives(setup):
    s = setup
    seed(s)
    service.control(s.row, 'stop')
    s.row.controls = {**s.row.controls, 'human':True}
    mirror(s)
    assert s.row.controls['simulation']['status'] == 'stopped' and s.row.controls['human']
    assert not s.row.due_at and not s.db.scalar(select(HandoffTask))


def test_preflight_seen_before_callback(setup, monkeypatch):
    s = setup
    seed(s)
    plan(s)
    monkeypatch.setattr(webhook_recovery, 'MARKER', SimpleNamespace(exists=lambda:True))
    client = SimpleNamespace(get_messages=lambda _: [payload()])
    assert not webhook_recovery.before_send(s.db, client, s.conversation, s.row)
    assert s.row.messages[-1]['status'] == 'cancelled' and not s.db.scalar(select(Notification))
    mirror(s)
    assert s.db.scalar(select(Notification))


def test_profile_and_reentry_after_withdrawal(setup):
    s = setup
    seed(s)
    s.db.add(AutomationRun(session_id=s.row.id, generation=s.row.generation, module='reply',
        idempotency_key='model-run', input_snapshot={'profile':{'party_size':2},
            'buffered_questions':[{'id':f'cw-{MID}'}]}))
    s.row.memory = {'party_size':2, 'contact_value':'abc_99999', 'contact_status':'captured'}
    plan(s)
    mirror(s)
    assert s.row.memory == {'party_size':2}
    seed(s, '八月價格多少？', mid=MID+1)
    assert service.state(s.row)['buffered_questions'] == [f'cw-{MID+1}']


@pytest.mark.parametrize('change', ['domain', 'account', 'identity', 'channel', 'remote_inbox', 'local_inbox'])
def test_dispatch_scope_checked_again(setup, change, monkeypatch):
    s = setup
    seed(s)
    mirror(s)
    if change == 'channel':
        s.db.get(AppSetting, 'notification_settings').value = dict(CONFIG, channel='webhook')
    elif change == 'account':
        monkeypatch.setattr(settings, 'live_reply_account_id', ACCOUNT+1)
    elif change == 'identity':
        s.router.get(URL).respond(200, json=dict(REMOTE, id=99))
    elif change == 'domain':
        s.conversation.inbox.channel_type = 'Channel::FacebookPage'
    elif change == 'remote_inbox':
        s.router.get(URL).respond(200, json=dict(REMOTE, inbox_id=99))
    else:
        s.conversation.inbox.status = 'inactive'
    s.db.commit()
    assert dispatch(s).status in ('dead','cancelled') and not s.note.called


def test_ambiguous_receipt_not_retried(setup):
    s = setup
    seed(s)
    mirror(s)
    s.note.respond(200, json={'id':123, 'private':False})
    assert dispatch(s).status == 'submission_unknown'
    mirror(s, status='delivered')
    assert not notification_dispatch.process_notification_delivery(s.factory) and s.note.call_count == 1


def test_receipt_after_recall_does_not_rearm_timer(setup):
    s = setup
    seed(s)
    plan(s)
    part = s.row.messages[-1]
    s.row.messages = s.row.messages[:-1] + [{**part, 'status':'submitting'}]
    mirror(s)
    service.complete_delivery(s.row, part['id'], 'submitted')
    assert not service.state(s.row).get('next_check_at')
    assert s.row.messages[-1]['status'] == 'submitted'


def test_earlier_quote_draft_and_price_survive_unrelated_recall(setup):
    s = setup
    seed(s, '八天費用多少？')
    state = service.state(s.row)
    state.update(buffered_questions=[], pending_event=None)
    service.append_plan(s.row, state, [{'content':'每人 CNY 9480', 'content_type':'text'}], 'reply', 1)
    service.save(s.row, state)
    seed(s, '謝謝', mid=MID+1)
    mirror(s, mid=MID+1)
    assert s.row.messages[1]['status'] == 'draft' and '9480' in s.row.messages[1]['content']
    assert service.state(s.row)['delivery_due_at']


def test_sibling_question_already_merged_into_same_draft_is_retried_alone(setup):
    s = setup
    seed(s)
    seed(s, '八月費用？', mid=MID+1)
    run = AutomationRun(session_id=1, generation=s.row.generation, module='reply',
        idempotency_key='merged', input_snapshot={'profile':{}, 'buffered_questions':s.row.messages})
    s.db.add(run)
    s.db.flush()
    state = service.state(s.row)
    state.update(buffered_questions=[], pending_event=None)
    service.append_plan(s.row, state, [{'content':'收到聯絡方式', 'content_type':'text'}], 'reply', 1, run.id)
    service.save(s.row, state)
    mirror(s)
    assert s.row.messages[-1]['status'] == 'cancelled'
    assert service.state(s.row)['pending_event'] == 'customer_message'
    assert service.state(s.row)['buffered_questions'] == [f'cw-{MID+1}']


def test_recovery_scope_and_ordinary_messages(setup):
    s = setup
    seed(s)
    plan(s)
    s.conversation.inbox.channel_type = 'Channel::FacebookPage'
    s.db.commit()
    event = SimpleNamespace(payload=payload(conversation=dict(REMOTE, channel='Channel::FacebookPage')),
        event='message_updated', inbox_id=152413, account_id=ACCOUNT, connection_id=1)
    assert not live.consume_ig_recall(s.db, event, True)
    assert s.row.messages[-1]['status'] == 'draft'
    now = webhook_recovery.CUTOFF + 500
    last = payload(created_at=now-200)
    assert webhook_recovery.candidate(REMOTE,[last],set(),set(),now) == 'withdrawn'
    facebook = dict(REMOTE, channel='Channel::FacebookPage')
    assert webhook_recovery.candidate(facebook,[last],set(),set(),now) == 'candidate'
    assert webhook_recovery.candidate(REMOTE,[dict(last,content_attributes={})],set(),set(),now) == 'candidate'


def mark_old_worker_deleted(s, message):
    # The old listener had already consumed the webhook; only the mirror changed.
    message.content = 'This message was deleted'
    message.content_attributes = {'deleted':True}
    s.db.commit()
    s.db.expire_all()


def test_restart_legacy_direct_draft_never_reaches_channel(setup, monkeypatch):
    s = setup
    m = seed(s)
    plan(s)
    mark_old_worker_deleted(s, m)
    monkeypatch.setattr(live, 'client_for', lambda *_:pytest.fail('unexpected network read'))
    with s.factory() as fresh:
        row = fresh.get(AutomationSession,1)
        row.virtual_now = (dt(row.virtual_now) + timedelta(minutes=1)).isoformat()
        live.deliver_one(fresh,row)
    assert s.row.messages[-1]['status'] == 'cancelled'
    assert s.row.messages[0]['direction'] == 'withdrawn'
    assert not s.db.scalar(select(Notification)) and not s.db.scalar(select(OutboundMessage))
    assert not live.reconcile_ig_recalls(s.db, s.conversation, s.row)


@pytest.mark.parametrize('kind', ['old_timer', 'recovery_placeholder', 'old_before_new', 'new_direct_quote'])
def test_restart_legacy_model_input(setup, kind, monkeypatch):
    s = setup
    m = seed(s, 'This message was deleted' if kind == 'recovery_placeholder' else 'LINE abc_99999')
    if kind in ('old_before_new', 'new_direct_quote'):
        seed(s,'8日團多少錢？',mid=MID+1)
        s.row.memory = {'contact_value':'abc_99999','contact_channel':'LINE','party_size':2}
    if kind == 'old_timer':
        value = service.state(s.row)
        value.update(buffered_questions=[], pending_event=None, next_check_at=s.row.virtual_now)
        service.save(s.row,value)
        service.advance(s.row, (dt(utcnow())+timedelta(minutes=16)).isoformat())
        assert service.state(s.row)['pending_event'] == 'silence_due'
    if kind == 'new_direct_quote':
        value = service.state(s.row)
        value.update(buffered_questions=[], pending_event=None)
        service.append_plan(s.row,value,[{'content':'每人 CNY 9480', 'content_type':'text'}],'reply',1)
        service.save(s.row,value)
    mark_old_worker_deleted(s,m)
    monkeypatch.setattr(service,'run_agent',lambda *_:pytest.fail('withdrawn message reached model'))
    if kind == 'new_direct_quote':
        assert live.reconcile_ig_recalls(s.db,s.conversation,s.row)
        s.db.commit()
        assert s.row.messages[-1]['status']=='draft' and '9480' in s.row.messages[-1]['content']
    else:
        with s.factory() as fresh:
            service.tick(fresh, session_id=1, advance_clock=False, environment='live')
    assert s.row.messages[0]['direction'] == 'withdrawn' and not s.row.messages[0].get('content')
    value = service.state(s.row)
    if kind == 'old_before_new':
        assert value['pending_event'] == 'customer_message' and value['buffered_questions'] == [f'cw-{MID+1}']
        assert s.row.memory == {'party_size':2}
    else:
        assert not value.get('pending_event') and not value.get('next_check_at')
    assert not s.db.scalar(select(Notification)) and not s.db.scalar(select(AutomationRun))
    assert not live.reconcile_ig_recalls(s.db,s.conversation,s.row)


def test_old_non_ig_and_same_message_id_in_other_conversation_ignored(setup):
    s = setup
    m = seed(s)
    s.db.add(MessageEvent(conversation_state_id=2,chatwoot_message_id=MID,
                          direction='incoming', content_attributes={'deleted':True}))
    s.db.commit()
    assert not live.reconcile_ig_recalls(s.db,s.conversation,s.row)
    s.conversation.inbox.channel_type='Channel::FacebookPage'
    mark_old_worker_deleted(s,m)
    assert not live.reconcile_ig_recalls(s.db,s.conversation,s.row)
    assert s.row.messages[0]['direction']=='incoming'
