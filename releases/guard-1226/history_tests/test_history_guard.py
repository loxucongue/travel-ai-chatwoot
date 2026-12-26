"""Extra negative controls for the historical 288-case replay."""
from copy import deepcopy
from types import SimpleNamespace
import time

import pytest
from sqlalchemy import select
from app.models import HandoffTask, ConversationState, MessageEvent, utcnow
from app.reception_v3 import service, live, runtime, repetition, route_understanding
from conftest import session_factory, safe_test_runtime
from live_fixture import setup
from test_manual_lead_assist import captured
from test_advisor_followup_boundaries_20261029 import candidate, context as advisor_context
from test_daily_followup_20261014 import spec
from test_reception_v3 import answer, create, delivered, step
from test_route_understanding_20261031 import ctx, result, semantic_model, NINE, ELEVEN


@pytest.mark.parametrize('case', ['private', 'failed', 'unconfirmed', 'before', 'same', 'empty', 'bot'])
def test_unverified_supplement_keeps_contact_timer(session_factory, monkeypatch, case):
    setup(session_factory, monkeypatch)
    with session_factory() as db:
        row, _ = captured(db, manual=True)
        task = db.scalar(select(HandoffTask))
        previous = (task.version, task.sla_due_at)
        assert previous[1]
        message = MessageEvent(conversation_state_id=1, chatwoot_message_id=125, direction='outgoing',
            private=case == 'private', content='' if case == 'empty' else '補充資料',
            attribution='ai' if case == 'bot' else 'human',
            status={'failed':'failed', 'unconfirmed':'submission_unknown'}.get(case, 'sent'),
            created_at=service.later(task.created_at, {'before':-1,'same':0}.get(case, 2)))
        live.record_human_reply(db, db.get(ConversationState, 1), message)
        db.flush()
        db.refresh(task)
        assert (task.version, task.sla_due_at) == previous
        assert task.status == 'pending' and not task.claimed_at and task.ai_assist_allowed
        assert row.controls['simulation']['status'] == 'running'


def test_confirmed_supplement_acknowledges_once_without_claiming(session_factory, monkeypatch):
    setup(session_factory, monkeypatch)
    with session_factory() as db:
        row, _ = captured(db, manual=True)
        task = db.scalar(select(HandoffTask))
        original = task.version
        assert task.sla_due_at
        message = MessageEvent(conversation_state_id=1, chatwoot_message_id=125, direction='outgoing',
            private=False, content='補充資料', attribution='human', status='delivered',
            created_at=service.later(task.created_at, 2))
        db.add(message)
        db.flush()
        for _ in range(2):
            live.record_human_reply(db, db.get(ConversationState, 1), message)
            db.flush()
            db.refresh(task)
            assert task.status == 'pending' and not task.claimed_at and task.sla_due_at is None
            assert task.version == original + 1 and task.ai_assist_allowed
            assert row.controls['simulation']['status'] == 'running'


@pytest.mark.parametrize('event', ['customer_message', 'interaction_due', 'introduction_completed'])
def test_old_advisor_flag_cannot_trigger_a_paid_review_on_other_turns(monkeypatch, event):
    calls = candidate(monkeypatch)
    monkeypatch.setattr(repetition, '_post_with_deadline', lambda *a: pytest.fail('unexpected review'))
    decision, logs, _ = runtime.run_agent({**advisor_context(), 'event':event})
    assert not calls and decision['action'] == 'wait' and not decision['messages']
    assert logs[-1]['error_code'] == 'not_due'


def test_advisor_review_bounded_and_fails_closed(monkeypatch):
    calls = candidate(monkeypatch)
    budgets = []
    def timeout(payload, seconds):
        budgets.append((seconds, payload['max_tokens']))
        raise TimeoutError('review')
    monkeypatch.setattr(repetition, '_post_with_deadline', timeout)
    decision, logs, _ = runtime.run_agent(advisor_context())
    assert len(calls) == len(budgets) == 1
    assert 0 < budgets[0][0] <= 12 and budgets[0][1] <= 700
    assert logs[-1]['node'] == 'repetition_review' and logs[-1]['status'] == 'failed'
    assert logs[-1]['followup_suppressed']
    assert decision['action'] == 'wait' and not decision['messages']


def test_exact_duplicate_skips_paid_advisor_review(monkeypatch):
    context = advisor_context()
    calls = candidate(monkeypatch, context['messages'][-1]['content'])
    monkeypatch.setattr(repetition, '_post_with_deadline', lambda *a: pytest.fail('unexpected review'))
    decision, logs, _ = runtime.run_agent(context)
    assert len(calls) == 1 and logs[-1]['error_code'] == 'duplicate'
    assert decision['action'] == 'wait' and not decision['messages']


def test_same_daily_text_never_delivered_twice(session_factory, monkeypatch):
    with session_factory() as db:
        row = create(db, monkeypatch)
        monkeypatch.setattr(service, 'compile_skills', lambda db: spec())
        calls = []
        def repeat(context):
            calls.append(context['event'])
            return answer(messages=[{'text':'給您看旅行照片'}])
        monkeypatch.setattr(service, 'run_agent', repeat)
        row.virtual_now = '2026-10-18T20:00:00+08:00'
        row.messages = [{'id':'customer', 'direction':'incoming', 'content':'先看看', 'created_at':row.virtual_now}]
        value = {'opening_started':True, 'followup_last_customer_at':row.virtual_now,
                 'followup_settings':spec()['silence']}
        service.schedule_followup(value, spec(), row.virtual_now, reset=True)
        service.save(row, value)
        db.commit()
        for _ in range(2):
            service.advance_next(row)
            db.commit()
            step(db, row, 0)
            step(db, row, 2)
        assert calls == ['silence_due', 'silence_due']
        assert delivered(row) == ['給您看旅行照片']
        assert not any(m.get('status') == 'draft' for m in row.messages)


def test_persisting_a_nonempty_quote_cannot_change_selected_route(monkeypatch):
    context = ctx('桃花9日多少錢？')
    semantic_model(monkeypatch, [{**result(context, 'inquire'), 'has_question':True}])
    _, logs, _ = route_understanding.interpret(context, time.monotonic() + 20)
    run = SimpleNamespace(id=2, input_snapshot=context, trace={'logs':logs})
    row = SimpleNamespace(memory={'discussion_route':ELEVEN}, controls={'route_variant':ELEVEN},
                          messages=deepcopy(context['messages']), virtual_now=utcnow(), generation=2)
    previous = deepcopy(vars(row))
    assert route_understanding.from_run(run)['intent'] == 'inquire'
    decision = runtime.Decision(route_variant=NINE, route_choice='selected',
                                messages=[{'text':'這是九日價格。'}]).model_dump()
    with pytest.raises(service.DecisionContractError, match='route_choice_conflicts_with_customer_evidence'):
        service.update_profile(None, row, run, decision)
    assert vars(row) == previous
