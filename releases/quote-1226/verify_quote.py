"""Replay historical drafts through the installed worker. No provider or channel writes."""
from copy import deepcopy
import json
from unittest.mock import patch

import httpx
from sqlalchemy import text


def cases(db, original, bundle, ti, service, runtime, consultation):
    assert db.execute(text('pragma query_only')).scalar_one() == 1
    assert not runtime.settings.outbound_enabled and not runtime.settings.chatwoot_write_enabled
    ten = 'tibet_overview_10d'

    def replay(n, *, repair=None, checks=0):
        x, old = original(n)
        x['skills'] = bundle
        history = json.loads(db.execute(text('select trace from automation_runs where id=:n'),
                                        {'n': n}).scalar_one())['logs']
        interpretation = next(l for l in history if l.get('interpretation'))
        # Re-run the historical tool arguments, never feed a stored tool result to the checker.
        calls = [c for l in history for c in l.get('tool_calls', []) if c['name'] == 'get_departure_quote']
        assert len(calls) == checks, n
        responses = [dict(content=None, tool_calls=[dict(id=f'quote{i}', type='function',
                      function=dict(name=c['name'], arguments=c['arguments']))]) for i, c in enumerate(calls)]
        drafts = [old] if repair is None else [old, repair(deepcopy(old))]
        responses.extend(dict(content=json.dumps(d, ensure_ascii=False)) for d in drafts)

        def offline(payload, timeout):
            assert responses, n
            return httpx.Response(200, request=httpx.Request('POST', 'https://offline.invalid'),
                json=dict(choices=[dict(message=responses.pop(0))], usage=dict(prompt_tokens=12, completion_tokens=2)))

        saved = (deepcopy(interpretation['interpretation']), [deepcopy(interpretation)], 'offline')
        row = ti._row(x, db)
        assert row.environment == 'evaluation' and row.conversation_state_id is None
        assert not any(m.get('status') == 'draft' for m in row.messages)
        start = len(row.messages)
        with patch.object(runtime.settings, 'reception_route_understanding_enabled', True), \
                patch.object(runtime, 'interpret', return_value=saved), \
                patch.object(runtime, '_post_with_deadline', offline), \
                patch.object(httpx.Client, 'send', side_effect=AssertionError('external request')), \
                patch.object(httpx.AsyncClient, 'send', side_effect=AssertionError('external request')):
            d, logs, _ = runtime.run_agent(deepcopy(x))
            assert not responses, n
            ti._run(service, row, bundle, d, db=db, trace={'logs': logs}, snapshot=x, rid=-n)
            batch = row.messages[start:]
            assert all(m['status'] == 'draft' and m['run_id'] == -n for m in batch)
            if d['action'] == 'reply':
                index, = [i for i, m in enumerate(batch) if m.get('fare_route')]
                part = batch[index]
                request = service.state(row)['pending_fare']
                assert part['fare_request_id'] == request['request_id'] == x['messages'][-1]['id']
                assert part['fare_route'] == request['route']
                # Text or images ahead of the actual price cannot settle the request.
                if index:
                    ti._deliver(service, row, limit=index)
                    assert service.state(row).get('pending_fare') == request
                ti._deliver(service, row, limit=1)
                assert row.messages[start + index]['status'] == 'simulated_delivered'
                assert not service.state(row).get('pending_fare')
                ti._deliver(service, row)
                assert all(m['status'] == 'simulated_delivered' for m in row.messages[start:])
            else:
                assert d['action'] == 'handoff' and not batch and service.state(row).get('handoff')
        return old, d, logs, row.messages[start:]

    def verified_tiers(sent):
        price, = [m['content'] for m in sent if m.get('fare_route') == ten]
        assert consultation.fare_amounts(price) == {12880, 12680, 12480}
        for label, amount in [('1位／2位／3位拼團', '12,880'), ('4位／5位拼團', '12,680'), ('6位獨立包團', '12,480')]:
            assert any(label in line and amount in line for line in price.splitlines())
        assert all('6位拼團' not in m['content'] for m in sent)
        return price

    old, d, logs, sent = replay(19770, checks=1)
    lead = old['messages'][-1]['text']
    assert consultation.fare_lead(lead) and not consultation.fare_amounts(lead)
    assert any(l.get('fare_recovery') == 'verified_size_options' for l in logs)
    assert lead in verified_tiers(sent) and not any(m['content'] == lead for m in sent)
    assert d['profile']['_offered_departure_check']['result']['price_cny'] == 12880
    print('PASS 2441/19770 verified Sep tiers in one bubble, pending until simulated price receipt', flush=True)

    def corrected(draft):
        # Historical generation was superseded. This is a *simulated* retry on a detached copy.
        quote, = [m for m in draft['messages'] if m.get('quote_options')]
        assert '6位拼團' in quote['text'] and 'price_group_12880_private_6' in quote['quote_options']
        quote['text'] = ''
        return draft

    _, d, logs, sent = replay(19771, repair=corrected)
    assert d['action'] == 'reply' and sum(bool(l.get('fare_issue')) for l in logs) == 1
    verified_tiers(sent)
    print('PASS 2441/19771 superseded draft rejected, simulated retry renders 6 private at 12480', flush=True)

    old, d, logs, sent = replay(19773, repair=lambda draft: draft)
    assert '上面給您的優惠價' in old['messages'][0]['text']
    assert sum(bool(l.get('fare_issue')) for l in logs) == 2
    assert d['action'] == 'handoff' and not sent
    print('PASS 2441/19773 repeated false price reference blocked, no customer draft', flush=True)

    old, _, _, sent = replay(19758, checks=2)
    quote, = sent
    assert quote['fare_route'] == 'tibet_essence_8d' and quote['content'] == old['messages'][0]['text']
    assert consultation.fare_amounts(quote['content']) == {9480}
    assert all(t in quote['content'] for t in ('5/6', '6/30', '包含', '不含'))
    print('PASS 2440/19758 unchanged 8d May-Jun fare 9480 and terms', flush=True)

    old, _, _, sent = replay(19729)
    lead = old['messages'][0]['text']
    assert old['messages'][1]['script_id'] == 'price_shared_1' and consultation.fare_lead(lead)
    price, = [m['content'] for m in sent if m.get('fare_route') == 'peach_11d_2027']
    assert lead in price and consultation.fare_amounts(price) == {12780}
    assert not any(m['content'] == lead for m in sent)
    print('PASS 2297/19729 peach 11d lead and actual 12780 fare in the same bubble', flush=True)
