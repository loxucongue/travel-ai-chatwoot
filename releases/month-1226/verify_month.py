"""Replay the real 2440 quote and wake. Branches use detached sessions and an offline model."""
from copy import deepcopy
import json
from unittest.mock import patch

import httpx
from sqlalchemy import text


def cases(db, original, bundle, ti, service, runtime, consultation):
    assert db.execute(text('pragma query_only')).scalar_one() == 1
    assert not runtime.settings.outbound_enabled and not runtime.settings.chatwoot_write_enabled
    with patch.object(httpx.Client, 'send', side_effect=AssertionError('external request')), \
            patch.object(httpx.AsyncClient, 'send', side_effect=AssertionError('external request')), \
            patch.object(runtime, 'interpret', side_effect=AssertionError('unexpected inference')):
        _replay(db, original, bundle, ti, service, runtime, consultation)
    assert db.execute(text('pragma query_only')).scalar_one() == 1


def _historical_fare(runtime, source, history, original):
    # 19758 predates the fare receipt policy. Replay its two requests to
    # generate the current fare_request evidence instead of fabricating it.
    record = next(l for l in history if l.get('interpretation'))
    saved = (deepcopy(record['interpretation']), [deepcopy(record)], 'offline')
    responses = [dict(content=None, tool_calls=[dict(id=f'q{i}', type='function',
                      function=dict(name=c['name'], arguments=c['arguments']))])
                 for i, c in enumerate(c for l in history for c in l.get('tool_calls', [])
                                       if c['name'] == 'get_departure_quote')]
    assert len(responses) == 2
    responses.append(dict(content=json.dumps(original, ensure_ascii=False)))

    def offline(payload, timeout):
        return httpx.Response(200, request=httpx.Request('POST', 'https://offline.invalid'),
            json=dict(choices=[dict(message=responses.pop(0))], usage=dict(prompt_tokens=20, completion_tokens=5)))

    with patch.object(runtime.settings, 'reception_route_understanding_enabled', True), \
            patch.object(runtime, 'interpret', return_value=saved), \
            patch.object(runtime, '_post_with_deadline', offline):
        decision, logs, _ = runtime.run_agent(deepcopy(source))
    assert not responses and decision['action'] == 'reply'
    assert decision['profile']['_departure_check']['result'] == original['profile']['_departure_check']['result']
    return decision, logs


def _replay(db, original, bundle, ti, service, runtime, consultation):
    interaction = service.interaction_followup
    trace, binding, inbox = db.execute(text("""
        select a.trace, b.id, b.chatwoot_inbox_id
        from automation_runs a join automation_runs w on w.session_id=a.session_id
        join automation_sessions s on s.id=a.session_id
        join inbox_bindings b on b.id=s.inbox_binding_id
        where a.id=19758 and w.id=19759 and b.tenant_id=1""")).one()
    source, fare = original(19758)
    wake, old_reply = original(19759)
    assert source['event'] == 'customer_message' and wake['event'] == 'interaction_due'
    assert source['route_variant'] == wake['route_variant'] == 'tibet_essence_8d'
    turn = source['messages'][-1]['id']
    assert wake['state']['interaction_pending']['round_id'] == turn == wake['messages'][-2]['id']
    assert wake['messages'][-1]['content'] == fare['messages'][0]['text']
    policy = bundle['interaction_followup']
    assert policy['enabled'] and inbox in policy['inbox_ids'] and policy['minutes'] == 15

    source['skills'] = bundle
    decision, logs = _historical_fare(runtime, source, json.loads(trace)['logs'], fare)
    row = ti._row(source, db)
    assert row.environment == 'evaluation' and row.conversation_state_id is None
    row.inbox_binding_id = binding
    start = len(row.messages)
    ti._run(service, row, bundle, decision, db=db, trace={'logs': logs}, snapshot=source, rid=-19758)
    quote, story = row.messages[start:]
    assert quote['content'] == wake['messages'][-1]['content']
    assert quote['fare_request_id'] == story['month_highlight']['round_id'] == turn
    assert consultation.fare_amounts(quote['content']) == {9480}
    assert quote['plan_id'] == story['plan_id'] and story['month_highlight']['months'] == [5, 6]
    assert not story.get('proactive') and not story.get('interaction_touch')
    ti._deliver(service, row, limit=1)
    assert row.messages[start]['status'] == 'simulated_delivered' and row.messages[-1]['status'] == 'draft'
    assert not service.state(row).get('pending_fare') and not service.state(row).get('interaction_pending')

    # Synthetic interruption after the actual quote, before the optional benefit.
    interrupted = deepcopy(row)
    service.add_message(db, interrupted, '我們兩位', 'new-after-fare')
    ti._step(service, interrupted, 901)
    assert [m['status'] for m in interrupted.messages[start:start+2]] == ['simulated_delivered', 'cancelled']
    state = service.state(interrupted)
    assert state['pending_event'] == 'customer_message' and not state.get('interaction_pending')
    assert not state.get('delivery_due_at') and not state.get('pending_fare')
    assert len(interrupted.messages) == start+3

    assert ti._deliver(service, row) == 1
    assert row.messages[-1]['status'] == 'simulated_delivered'
    pending = service.state(row)['interaction_pending']
    assert pending['round_id'] == turn and pending['anchor_id'] == story['id']
    assert pending['due_at'] == service.later(row.messages[-1]['confirmed_at'], 900)
    ti._step(service, row, 899)
    assert not service.state(row).get('pending_event')
    ti._step(service, row, 1)
    assert row.virtual_now == pending['due_at'] and service.state(row)['pending_event'] == 'interaction_due'
    assert service.active_followup_time(row.virtual_now, bundle['silence'])
    assert interaction.eligible(service.state(row), row.memory)

    # Reuse 19759's channel and itinerary context, with the just-delivered
    # candidate messages, clock and memory. No control-row writes or sends.
    context = dict(wake, messages=row.messages, state=service.state(row), profile=row.memory,
                   now=row.virtual_now, skills=bundle, buffered_questions=[])
    focus = interaction._month_focus(context)
    assert focus and focus in interaction.task(context)['instruction']
    assert focus in interaction.repair_hint(context)
    assert not interaction.validation_error(old_reply, context)
    repeat = dict(action='reply', messages=[dict(text='五、六月來拉薩正好綠意盎然，您喜歡逛八廓街嗎？')])
    paraphrase = dict(action='reply', messages=[dict(text='這個時間選得很好，您會想在老街拍照嗎？')])
    wait = dict(action='wait', messages=[])
    for bad in (repeat, paraphrase):
        assert interaction.validation_error(bad, context) == focus
    assert not interaction.validation_error(wait, context)

    def branch(drafts, *, silent=False, interrupt=False):
        branch_row = deepcopy(row)
        before = len(branch_row.messages)
        attempts = []

        def offline(payload, timeout):
            assert focus in str(payload['messages'])
            reply = drafts[len(attempts)]
            attempts.append(reply)
            return httpx.Response(200, request=httpx.Request('POST', 'https://offline.invalid'),
                json=dict(choices=[dict(message=dict(content=json.dumps(reply, ensure_ascii=False)))],
                          usage=dict(prompt_tokens=20, completion_tokens=5)))

        with patch.object(runtime, '_post_with_deadline', offline):
            decision, logs, _ = runtime.run_agent(deepcopy(context))
        assert attempts == drafts
        assert sum(l.get('status') == 'invalid_json' for l in logs) == len(drafts)-1
        assert sum(bool(l.get('light_interaction')) for l in logs if l.get('node')=='context_budget') == len(drafts)
        assert not any(l.get('tool_calls') for l in logs)
        ti._run(service, branch_row, bundle, decision, db=db, trace={'logs': logs},
                snapshot=deepcopy(context), rid=-19759)
        state = service.state(branch_row)
        assert not state.get('interaction_pending') and state['interaction_consumed_round'] == turn
        assert not state.get('handoff') and branch_row.controls['route_variant'] == source['route_variant']
        if silent:
            assert decision['action'] == 'wait' and not decision['messages']
            assert len(branch_row.messages) == before
        else:
            touch, = branch_row.messages[before:]
            assert touch['status'] == 'draft' and touch['proactive'] and touch['interaction_touch']
            assert interaction.delivery_allowed(touch, state, branch_row.memory, branch_row.messages, policy, inbox)
            assert touch['content'] == old_reply['messages'][0]['text']
            assert not touch.get('month_highlight') and not touch.get('fare_route')
            if interrupt:
                service.add_message(db, branch_row, '請問住宿呢？', 'new-after-wake')
                assert branch_row.messages[before]['status'] == 'cancelled'
                assert not interaction.delivery_allowed(touch, service.state(branch_row), branch_row.memory,
                                                        branch_row.messages, policy, inbox)
            else:
                assert ti._deliver(service, branch_row) == 1
                assert branch_row.messages[before]['status'] == 'simulated_delivered'
        ti._step(service, branch_row, 901)
        state = service.state(branch_row)
        assert not state.get('interaction_pending') and state.get('pending_event') != 'interaction_due'
        if interrupt:
            assert state.get('pending_event') == 'customer_message'
        sent = [m for m in branch_row.messages[start:] if m.get('status') == 'simulated_delivered']
        assert len(sent) == (2 if silent or interrupt else 3)
        assert sum(bool(m.get('month_highlight')) for m in sent) == 1
        assert sum(bool(m.get('fare_route')) for m in sent) == 1

    branch([old_reply])
    branch([repeat, old_reply])
    branch([wait], silent=True)
    branch([repeat, paraphrase], silent=True)
    branch([old_reply], interrupt=True)
    print('PASS 2440/19758->19759 same session, 9480, one benefit, 899/900s, historical wake, '
          'simulated repeat repair, wait, rejected retry, interrupted benefit and wake', flush=True)
