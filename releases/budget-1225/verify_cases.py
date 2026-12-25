"""Run on the mounted worker in a private network. No remote sends or real edits."""
from copy import deepcopy
import json
from unittest.mock import patch

import httpx
from sqlalchemy import text


def cases(db, original, bundle, ti, service, runtime, consultation):
    assert db.execute(text('pragma query_only')).scalar_one() == 1
    assert not runtime.settings.outbound_enabled and not runtime.settings.chatwoot_write_enabled

    def saved(n):
        x, decision = original(n)
        trace = json.loads(db.execute(text('select trace from automation_runs where id=:id'), {'id': n}).scalar_one())
        x['skills'] = bundle
        return x, decision, trace['logs']

    def run(x, history, answer, tool=None):
        before = deepcopy(x['profile'])
        calls = []
        def transport(payload, timeout):
            assert runtime._count_request(payload['messages'])[1] <= runtime.settings.deepseek_max_input_characters
            if tool and not calls:
                message = dict(content=None, tool_calls=[dict(id='quote', type='function',
                    function=dict(name='get_departure_quote', arguments=json.dumps(tool)))])
            else:
                if tool:
                    replies = [json.loads(m['content']) for m in payload['messages'] if m['role'] == 'tool']
                    assert len(replies) == 1 and replies[0].get('error') == 'unrequested_departure_range'
                message = dict(content=json.dumps({'messages':[{'text':answer}]}, ensure_ascii=False))
            calls.append(1)
            return httpx.Response(200, request=httpx.Request('POST', 'https://offline.invalid'),
                json=dict(choices=[dict(message=message)], usage=dict(prompt_tokens=20, completion_tokens=4)))

        interpretation = None
        if x['event'] == 'customer_message':
            assert history[0]['node'] == 'route_understanding' and history[0]['status'] == 'completed'
            interpretation = (deepcopy(history[0]['interpretation']), deepcopy(history[:1]), 'offline')
        with patch.object(runtime.settings, 'reception_route_understanding_enabled', True), \
                patch.object(runtime, 'interpret', return_value=interpretation), \
                patch.object(runtime, '_post_with_deadline', transport):
            decision, logs, _ = runtime.run_agent(x)
        assert x['profile'] == before and len(calls) == (2 if tool else 1)
        assert decision['action'] == 'reply' and [m['text'] for m in decision['messages']] == [answer]
        assert '_departure_check' not in decision['profile']
        return decision, logs

    def budget(logs):
        return next(l for l in logs if l['node'] == 'context_budget')

    identity = '了解～請問您這次會使用台胞證嗎？'
    for conversation, intro, reply, answer in [
            (2433, 19605, 19608, identity),
            (2147, 17219, 17220, '時間還沒定也沒關係～您預計幾位同行呢？')]:
        x, old, history = saved(intro)
        assert x['event'] == 'introduction_completed' and not x.get('buffered_questions')
        tool = {k:v for k,v in old['profile']['_departure_check'].items() if k != 'result'}
        assert runtime._broad_check(tool)
        run(x, history, '您比較想先看沿途的住宿還是用車呢？', tool)

        x, old, history = saved(reply)
        assert runtime._broad_check(x['profile']['_departure_check'])
        decision, logs = run(x, history, answer)
        old_size, new = budget(history)['input_characters'], budget(logs)
        assert new['skipped_prior_calendar'] and new['input_characters'] < old_size
        if conversation == 2433:
            assert old_size == 310467 and new['input_characters'] < 240000
            docs = decision['profile'][runtime.traveler_documents.KEY]
            assert docs['residence'] == 'taiwan' and docs['document'] == 'unknown'
        row = ti._row(x, db)
        start = len(row.messages)
        ti._run(service, row, bundle, decision, db=db, trace={'logs':logs}, snapshot=x, rid=-reply)
        ti._deliver(service, row)
        sent = row.messages[start:]
        assert len(sent) == 1 and sent[0]['status'] == 'simulated_delivered'
        assert sent[0]['content'] == answer
        print('BUDGET',conversation,old_size,new['input_characters'],'one simulated reply',flush=True)

    # Reuse only a calendar from the five affected sessions. All conversation
    # text, question IDs and route interpretation are from a matching replay.
    rows = db.execute(text('''select c.chatwoot_conversation_id, s.memory
        from conversation_states c join automation_sessions s on c.id=s.conversation_state_id
        where s.environment='live' and c.chatwoot_conversation_id in (489,902,975,2147,2433)'''))
    seen = []
    for cid, raw in rows:
        check = json.loads(raw).get('_departure_check') or {}
        if not runtime._broad_check(check):
            continue  # A newer customer request may have legitimately replaced the check.
        x, _, history = saved(17220 if cid == 2147 else 19608)
        assert check['route'] == x['route_variant']
        x['profile']['_departure_check'] = check
        _, logs = run(x, history, identity if cid != 2147 else answer)
        b = budget(logs)
        assert b['skipped_prior_calendar'] and b['input_characters'] <= b['limit']
        seen.append(cid)
    print('PRIOR_CALENDARS',sorted(seen),flush=True)
