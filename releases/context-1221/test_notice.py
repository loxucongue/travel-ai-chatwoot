"""Exercise the real dispatch logic against an isolated SQLite DB and mocked HTTP."""
import json
import os
from pathlib import Path
import sys
from types import ModuleType
import httpx
import pytest
import respx
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / 'backend')]
os.environ.update(APP_PROFILE='evaluation', OUTBOUND_MODE='disabled', CHATWOOT_WRITE_ENABLED='false',
                  LIVE_SOP_ENABLED='false', DATABASE_URL='sqlite://', RELAY_BASE_URL='', RELAY_API_TOKEN='')
from context_notice import context_notice, context_notice_enabled
from dispatch_patch import patch_context_dispatch
from app.chatwoot import ChatwootClient
from app.config import settings
from app.db import Base
from app.models import (AdvisorAssignment, AppSetting, ChatwootConnection, ConversationState, HandoffTask,
                        InboxBinding, MessageEvent, Notification, NotificationDelivery, Tenant)
from app.reception_v3 import service
from app import notification_dispatch

CONFIG = dict(enabled=True, channel='chatwoot', event_types=['handoff.created', 'handoff.overdue'],
              agent_id=7, bot_id=8, handoff_notify_agent_ids=[7, 9, 10], assign_on_handoff=True)
REMOTE = dict(id=26, inbox_id=128859, labels=['ai', '已開口'], status='open')
URL = 'https://chatwoot.invalid/api/v1/accounts/180474'


@pytest.fixture()
def setup(monkeypatch):
    dispatcher = ModuleType('candidate_dispatch')
    exec(patch_context_dispatch(Path(notification_dispatch.__file__).read_text(encoding='utf8')), dispatcher.__dict__)
    monkeypatch.setattr(service, 'context_notice_enabled', context_notice_enabled, raising=False)
    monkeypatch.setattr(settings, 'app_profile', 'live_reply')
    monkeypatch.setattr(settings, 'outbound_mode', 'live')
    monkeypatch.setattr(settings, 'chatwoot_write_enabled', True)
    monkeypatch.setattr(settings, 'live_reply_inbox_id', REMOTE['inbox_id'])
    monkeypatch.setattr(settings, 'live_reply_account_id', 180474)
    dispatcher.client_for = lambda _: ChatwootClient('https://chatwoot.invalid', 180474, 'fake')
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        db.add_all([Tenant(id=1), AppSetting(key='notification_settings', value=CONFIG),
                    ChatwootConnection(tenant_id=1, account_id=180474, connection_key='test'),
                    InboxBinding(id=1, name='test', tenant_id=1, chatwoot_inbox_id=REMOTE['inbox_id'],
                                 channel_type='Channel::FacebookPage'),
                    ConversationState(id=1, inbox_binding_id=1, tenant_id=1, chatwoot_conversation_id=26,
                                      ai_mode='enabled', ai_label_present=True, effective_ai_state='AI_ACTIVE'),
                    MessageEvent(conversation_state_id=1, chatwoot_message_id=123, direction='incoming', content='對')])
        db.commit()
    with respx.mock(assert_all_called=False) as router:
        router.get(URL + '/conversations/26').respond(200, json=REMOTE)
        router.get(URL + '/inbox_members/128859').respond(200, json={'payload': [dict(id=i) for i in (7, 9, 10)]})
        note = router.post(URL + '/conversations/26/messages').respond(
            200, json={'id': 95, 'private': True, 'sender': {'type': 'agent_bot', 'id': 8}})
        yield factory, dispatcher, router, note
    engine.dispose()


def queue(db):
    assert context_notice(db, db.get(ConversationState, 1))
    db.commit()


def test_merged_and_repeated_notice_is_private_only(setup):
    factory, dispatch, router, note = setup
    with factory() as db:
        queue(db)
        queue(db)
        assert db.scalar(select(AdvisorAssignment)).action == 'notify'
        assert db.scalar(select(HandoffTask)) is None
        assert db.get(ConversationState, 1).ai_mode == 'enabled'
    assert dispatch.process_notification_delivery(factory)
    assert not dispatch.process_handoff_overdue(factory)
    with factory() as db:
        db.add(MessageEvent(conversation_state_id=1, chatwoot_message_id=124, direction='incoming', content='好'))
        queue(db)
        assert db.scalar(select(NotificationDelivery)).status == 'delivered'
        assert db.query(Notification).count() == db.query(NotificationDelivery).count() == 1
    assert not dispatch.process_notification_delivery(factory)
    assert note.call_count == 1 and sum(c.request.method == 'POST' for c in router.calls) == 1
    value = json.loads(note.calls[0].request.content)
    assert value['private'] is True and value['sender_type'] == 'AgentBot'
    assert '疑似缺少前文' in value['content'] and '「對」' in value['content']
    assert value['content'].count('mention://') == 3


@pytest.mark.parametrize('changes', [dict(enabled=False), dict(channel='webhook'), dict(bot_id=None),
                                    dict(agent_id=None), dict(event_types=['handoff.overdue'])])
def test_missing_config_does_not_swallow(setup, changes):
    factory, *_ = setup
    with factory() as db:
        db.get(AppSetting, 'notification_settings').value = dict(CONFIG, **changes)
        assert not context_notice(db, db.get(ConversationState, 1))
        assert not db.scalar(select(AdvisorAssignment))


def test_closed_is_excluded(setup):
    factory, *_ = setup
    with factory() as db:
        c = db.get(ConversationState, 1)
        c.status = 'resolved'
        assert not context_notice_enabled(db, c) and not context_notice(db, c)


@pytest.mark.parametrize('status', ['failed', 'cancelled'])
def test_failed_outgoing_does_not_cancel_note(setup, status):
    factory, dispatch, router, note = setup
    remote = dict(REMOTE, messages=[dict(id=124, message_type=1, status=status)])
    router.get(URL + '/conversations/26').respond(200, json=remote)
    with factory() as db:
        db.add(MessageEvent(conversation_state_id=1, chatwoot_message_id=124, direction='outgoing', status=status))
        queue(db)
    assert dispatch.process_notification_delivery(factory) and note.call_count == 1


@pytest.mark.parametrize('change', ['other_channel', 'inactive', 'human', 'agent_reply', 'customer_clarifies'])
def test_stale_note_cancelled_without_post(setup, change):
    factory, dispatch, router, note = setup
    with factory() as db:
        queue(db)
        if change == 'other_channel':
            db.get(AppSetting, 'notification_settings').value = dict(CONFIG, channel='webhook')
        elif change == 'inactive':
            db.get(InboxBinding, 1).ai_enabled = False
        elif change == 'human':
            db.get(ConversationState, 1).effective_ai_state = 'HUMAN_HANDOFF'
        else:
            db.add(MessageEvent(conversation_state_id=1, chatwoot_message_id=124,
                                direction='outgoing' if change == 'agent_reply' else 'incoming', content='阿里'))
        db.commit()
    assert dispatch.process_notification_delivery(factory)
    if change == 'customer_clarifies':
        with factory() as db:
            db.scalar(select(NotificationDelivery)).available_at = '2000-01-01'
            db.commit()
        assert dispatch.process_notification_delivery(factory)
    with factory() as db:
        assert db.scalar(select(NotificationDelivery)).status == 'cancelled'
    assert not router.calls


def test_second_confirmation_renews_pending_anchor(setup):
    factory, dispatch, _, note = setup
    with factory() as db:
        queue(db)
        db.add(MessageEvent(conversation_state_id=1, chatwoot_message_id=124, direction='incoming', content='好'))
        db.commit()
    assert dispatch.process_notification_delivery(factory) and not note.called
    with factory() as db:
        queue(db)
        db.scalar(select(NotificationDelivery)).available_at = '2000-01-01'
        db.commit()
    assert dispatch.process_notification_delivery(factory) and note.call_count == 1


@pytest.mark.parametrize('remote', [dict(labels=['人工接管']), dict(status='resolved'),
                                    dict(messages=[dict(id=124, message_type=0)])])
def test_remote_has_advanced(setup, remote):
    factory, dispatch, router, note = setup
    router.get(URL + '/conversations/26').respond(200, json=dict(REMOTE, **remote))
    with factory() as db:
        queue(db)
    assert dispatch.process_notification_delivery(factory)
    assert not note.called
    with factory() as db:
        assert db.scalar(select(NotificationDelivery)).status == 'cancelled'


def test_uncertain_receipt_is_not_resent(setup):
    factory, dispatch, _, note = setup
    note.mock(side_effect=httpx.ReadTimeout('simulated'))
    with factory() as db:
        db.scalar(select(MessageEvent)).content = '[@X](mention://user/2/X)'
        queue(db)
    assert dispatch.process_notification_delivery(factory)
    assert not dispatch.process_notification_delivery(factory)
    assert note.call_count == 1 and 'mention://user/2/' not in json.loads(note.calls[0].request.content)['content']
    with factory() as db:
        db.add(MessageEvent(conversation_state_id=1, chatwoot_message_id=124, direction='incoming', content='好'))
        queue(db)
        assert db.scalar(select(NotificationDelivery)).status == 'submission_unknown'
    assert not dispatch.process_notification_delivery(factory) and note.call_count == 1


def test_second_confirmation_seen_remotely_first(setup):
    factory, dispatch, router, note = setup
    remote = dict(REMOTE, messages=[dict(id=124, message_type=0)])
    router.get(URL + '/conversations/26').respond(200, json=remote)
    with factory() as db:
        queue(db)
        assert db.scalar(select(Notification)).target_agent_id == 7
    assert dispatch.process_notification_delivery(factory) and not note.called
    with factory() as db:
        queue(db)
        assert db.scalar(select(NotificationDelivery)).status == 'cancelled'
        db.add(MessageEvent(conversation_state_id=1, chatwoot_message_id=124, direction='incoming', content='對'))
        queue(db)
        assert db.query(Notification).count() == db.query(NotificationDelivery).count() == 1
    assert dispatch.process_notification_delivery(factory) and note.call_count == 1
    assert not dispatch.process_notification_delivery(factory)


def test_existing_handoff_assignment_preserved(setup):
    factory, dispatch, router, note = setup
    with factory() as db:
        n = Notification(tenant_id=1, event_type='handoff.created', title='人工接待', body='人工接待', conversation_id=26)
        db.add(n)
        db.flush()
        db.add(NotificationDelivery(notification_id=n.id))
        db.commit()
    assignment = router.post(URL + '/conversations/26/assignments').respond(200, json={'id': 7})
    assert dispatch.process_notification_delivery(factory)
    assert assignment.call_count == note.call_count == 1


def test_atomic_rollback(setup):
    factory, *_ = setup
    with factory() as db:
        assert context_notice(db, db.get(ConversationState, 1))
        db.rollback()
        assert all(db.query(model).count() == 0 for model in (AdvisorAssignment, Notification, NotificationDelivery))
