"""Replay original Ali quote inputs using isolated sessions and controlled model responses."""
from copy import deepcopy
import json
from unittest.mock import patch

import httpx
from sqlalchemy import text


def cases(db, original, bundle, ti, service, runtime, consultation):
    assert db.execute(text('pragma query_only')).scalar_one() == 1
    assert not runtime.settings.outbound_enabled and not runtime.settings.chatwoot_write_enabled
    route = 'tibet_ali_15d'
    for rid in (19805, 19837):
        x, old = original(rid)
        x['skills'] = bundle
        assert x['route_variant'] == route and old['action'] == 'reply'
        assert runtime._ali_pricing_hint(consultation.verified_date_context(x), {})
        logs = json.loads(db.execute(text('select trace from automation_runs where id=:id'),
                                     {'id': rid}).scalar_one())['logs']
        responses = []
        if rid == 19805:
            assert x['event'] == 'customer_message'
            observed, = [l for l in logs if l.get('interpretation')]
            saved = (deepcopy(observed['interpretation']), [deepcopy(observed)], 'offline')
            expected = old['messages'][0]['text']
            assert '24,800起' in expected and len(old['messages']) == 1
            # This run persisted a rendered card. Recreate the script reference,
            # then require the original card with only paragraph spacing changed.
            answer = []
        else:
            assert x['event'] == 'introduction_completed' and x['profile']['party_size'] == 2
            questions = [m['content'] for m in x['buffered_questions']]
            assert len(questions) == 2 and '最小團數' in questions[0] and '團費' in questions[1]
            assert old['messages'][-1]['is_trip_quote'] and '5/10' in old['messages'][-1]['text']
            assert any('廣告' in str(l.get('error_code')) for l in logs)
            saved = None
            call, = [c for l in logs for c in l.get('tool_calls', []) if c['name'] == 'get_departure_quote']
            # Recompute with the actual historical arguments. Only the last
            # persisted bad draft is available, so the retry is controlled.
            responses.extend([
                dict(content=None, tool_calls=[dict(id='ali', type='function',
                     function=dict(name=call['name'], arguments=call['arguments']))]),
                dict(content=json.dumps(old, ensure_ascii=False)),
            ])
            answer = [dict(text='您們兩位可以和其他旅客一起拼團，滿4位就成團，不必等齊6位，最多6位～')]
        fixed = runtime.Decision(route_variant=route, messages=answer + [
            dict(script_id='price_ali_from', is_trip_quote=True)]).model_dump()
        responses.append(dict(content=json.dumps(fixed, ensure_ascii=False)))

        def offline(payload, timeout):
            assert responses, rid
            return httpx.Response(200, request=httpx.Request('POST', 'https://offline.invalid'),
                json=dict(choices=[dict(message=responses.pop(0))], usage=dict(prompt_tokens=12, completion_tokens=2)))

        row = ti._row(x, db)
        assert row.environment == 'evaluation' and row.conversation_state_id is None
        assert not any(m.get('status') == 'draft' for m in row.messages)
        start = len(row.messages)
        with patch.object(runtime.settings, 'reception_route_understanding_enabled', True), \
                patch.object(runtime, 'interpret', return_value=saved) as interpret, \
                patch.object(runtime, '_post_with_deadline', offline), \
                patch.object(httpx.Client, 'send', side_effect=AssertionError('external request')), \
                patch.object(httpx.AsyncClient, 'send', side_effect=AssertionError('external request')):
            decision, trace, _ = runtime.run_agent(deepcopy(x))
            assert decision['action'] == 'reply' and not responses
            assert interpret.call_count == int(rid == 19805)
            rejected = [l for l in trace if l.get('status') == 'invalid_json']
            if rid == 19837:
                assert len(rejected) == 1 and '阿里團費不可自行填寫' in rejected[0]['error_code']
                checked = decision['profile']['_departure_check']
                assert checked['route'] == route and checked['party_size'] == 2
                assert checked['result']['status'] == 'ask_date'
            else:
                assert not rejected
            ti._run(service, row, bundle, decision, db=db, trace={'logs': trace}, snapshot=x, rid=-rid)
            batch = row.messages[start:]
            assert len(batch) == len(answer) + 1 and all(m['status'] == 'draft' for m in batch)
            if answer:
                assert batch[0]['content'] == answer[0]['text'] and not batch[0].get('post_quote_minutes')
                ti._deliver(service, row, limit=1)
                assert not service.state(row).get('post_quote_pending')
            ti._deliver(service, row)
            assert ti._assert_quote(service, row) == 1
            sent = row.messages[start:]
            assert all(m['status'] == 'simulated_delivered' and not m.get('month_highlight') for m in sent)
            price, = [m for m in sent if m.get('fare_route') == route]
            assert price['post_quote_minutes'] == 5 and price['id'] == sent[-1]['id']
            assert consultation.fare_amounts(price['content']) == {24800}
            assert ''.join(price['content'].split()) == ''.join(expected.split())
            assert all(t in price['content'] for t in ('6～9月', '每月10號', '2人一間', '轉山當晚為多人房',
                                                       '保險', '轉山兩段接駁車', '不含', '單人房差'))
        print(f'PASS Ali {rid} controlled replay, verified 24800 starting fare, one 5-minute timer'
              + (', historical handwritten card rejected' if rid == 19837 else ', original terms retained'),
              flush=True)
