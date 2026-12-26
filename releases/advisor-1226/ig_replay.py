"""Replay redacted webhook envelopes only, with fixed source clocks and no network."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import sys

import pytest
from sqlalchemy import select

from app import business_label_models, live_reply
from app.models import AppSetting, HandoffTask, OutboundMessage, Notification, WebhookEvent
from app.reception_v3 import live, service
from app.runtime_settings import dt
import test_ig_recall as t


class InputCaptured(BaseException):
    """Stop at the model boundary. No completion, network, or business effects."""


def inspect_next_input(s, mp, now, mid):
    # After the actual event sequence append a separate synthetic probe. Only
    # stub external data and inference; the production tick assembles the input.
    payload = t.payload(mid=mid, event='message_created', content='請問八天行程的費用？',
             created_at=now, conversation=dict(t.REMOTE, id=s.conversation.chatwoot_conversation_id),
             content_attributes={})
    event = WebhookEvent(received_at=now, connection_id=1, account_id=t.ACCOUNT, inbox_id=152413,
                         event='message_created', payload=payload, resource_id=str(mid), idempotency_key='probe')
    s.db.add(event)
    s.db.commit()
    live_reply.mirror_event(s.db, event)
    assert service.state(s.row)['pending_event'] == 'customer_message'
    mp.setattr(service, 'compile_skills', lambda _: {'routes':{}, 'silence':{'intervals_minutes':[15]}})
    mp.setattr(service, 'candidate_materials', lambda *_: [])
    mp.setattr(service, 'active_web_facts', lambda *a, **kw: ([], 'offline'))
    def capture(ctx):
        assert [m['id'] for m in ctx['messages']] == [f'cw-{mid}']
        assert [m['id'] for m in ctx['buffered_questions']] == [f'cw-{mid}']
        assert not ctx['profile'] and '請提供 LINE' not in json.dumps(ctx, ensure_ascii=False)
        raise InputCaptured()
    mp.setattr(service, 'run_agent', capture)
    with pytest.raises(InputCaptured):
        service.tick(s.db, session_id=s.row.id, advance_clock=False, environment='live')


def replay(events):
    cid = events[0]['payload']['conversation']['id']
    assert all(e['payload']['conversation']['id'] == cid for e in events)
    with pytest.MonkeyPatch.context() as mp, contextmanager(t.setup.__wrapped__)(mp) as s:
        clock = events[0]['received_at']
        mp.setattr(t.settings, 'live_sop_conversation_ids', str(cid))
        for module in (live_reply, live, service):
            mp.setattr(module, 'utcnow', lambda: clock)
        s.conversation.chatwoot_conversation_id = cid
        s.conversation.labels = ['ai']
        s.db.add(AppSetting(key='global_message_sending',value={'enabled':True}))
        s.db.get(AppSetting,'live_reply').value = {'armed_at':(dt(clock)-timedelta(minutes=10)).isoformat()}
        s.db.commit()
        url = t.URL.rsplit('/', 1)[0] + '/' + str(cid)
        s.router.get(url).respond(200, json=dict(t.REMOTE,id=cid))
        note = s.router.post(url+'/messages').respond(
            200, json={'id':95, 'private':True, 'sender':{'type':'agent_bot', 'id':8}})
        timeline = []
        for source in events:
            clock = source['received_at']
            envelope = deepcopy(source)
            payload = envelope['payload']
            if payload['event'] == 'message_created' and not payload['attachments']:
                payload['content'] = '[文字已脫敏]'  # Fake text in lieu of a withdrawn message.
            event = WebhookEvent(**envelope,resource_id=str(payload['id']),idempotency_key=f"offline:{source['id']}")
            s.db.add(event)
            s.db.commit()
            live_reply.mirror_event(s.db, event)
            assert event.status == 'live_observed'
            state = service.state(s.row)
            if payload['event'] == 'message_created':
                assert f"cw-{payload['id']}" in state['buffered_questions']
                if cid == 2427:
                    t.plan(s)  # Simulate the in-flight invitation while preserving real callback order.
            else:
                assert f"cw-{payload['id']}" not in state['buffered_questions']
            timeline.append([source['id'],s.row.generation,len(state['buffered_questions'])])
        generation = s.row.generation
        for source in events:
            live_reply.mirror_event(s.db, s.db.get(WebhookEvent,source['id']))
        assert generation == s.row.generation
        clock = (dt(clock)+timedelta(minutes=16)).isoformat()
        service.advance(s.row, clock)
        assert not s.row.due_at and not service.state(s.row).get('pending_event')
        assert not service.state(s.row).get('next_check_at')
        assert not any(m.get('status') == 'draft' for m in s.row.messages)
        expected = sum(e['event'] == 'message_updated' for e in events)
        notes = list(s.db.scalars(select(Notification)))
        assert len(notes) == expected
        kind = '文字訊息' if cid == 2427 else 'IG 貼文分享'
        assert all(kind in n.body and '脫敏' not in n.body for n in notes)
        for _ in range(expected):
            assert t.notification_dispatch.process_notification_delivery(s.factory)
        assert not t.notification_dispatch.process_notification_delivery(s.factory)
        assert note.call_count == expected and len(s.router.calls) == 2*expected
        assert all(json.loads(call.request.content)['private'] for call in note.calls)
        assert not s.db.scalar(select(HandoffTask)) and not s.db.scalar(select(OutboundMessage))
        inspect_next_input(s, mp, clock, max(e['payload']['id'] for e in events) + 1)
        return dict(conversation=cid, events=timeline, redelivered=len(events), private_mock=expected,
                    public=0, stale_drafts=0, stale_wake=0, synthetic_next_input='new_message_only')


if __name__ == '__main__':
    data = json.loads(Path(sys.argv[1]).read_text('utf8'))
    for cid in (2427,2451):
        print(json.dumps(replay([e for e in data if e['payload']['conversation']['id']==cid])))
