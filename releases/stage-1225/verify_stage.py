"""Production-history checks. Read-only SQLite, offline model, in-memory delivery."""
from copy import deepcopy
import json
from unittest.mock import patch

import httpx
from sqlalchemy import text


def cases(db, original, bundle, ti, service, runtime, consultation):
    assert db.execute(text('pragma query_only')).scalar_one() == 1
    assert not runtime.settings.outbound_enabled and not runtime.settings.chatwoot_write_enabled

    def saved(n):
        x, d = original(n)
        x['skills'] = bundle
        h = json.loads(db.execute(text('select trace from automation_runs where id=:id'),
                                  {'id': n}).scalar_one())['logs']
        return x, d, h

    def replay(n, topic, drafts):
        x, _, h = saved(n)
        calls = []
        def offline(payload, timeout):
            assert runtime._count_request(payload['messages'])[1] <= runtime.settings.deepseek_max_input_characters
            i = len(calls)
            calls.append(i)
            answer = dict(content=json.dumps(drafts[i], ensure_ascii=False))
            return httpx.Response(200, request=httpx.Request('POST', 'https://offline.invalid'),
                json=dict(choices=[dict(message=answer)], usage=dict(prompt_tokens=15, completion_tokens=4)))
        interpretation = None
        if x['event'] == 'customer_message':
            interpretation = (deepcopy(h[0]['interpretation']), deepcopy(h[:1]), 'offline')
        with patch.object(runtime.settings, 'reception_route_understanding_enabled', True), \
                patch.object(runtime, 'interpret', return_value=interpretation), \
                patch.object(runtime, '_post_with_deadline', offline):
            d, logs, _ = runtime.run_agent(deepcopy(x))
        budgets = [l for l in logs if l['node'] == 'context_budget']
        assert len(calls) == len(budgets) == len(drafts), n
        assert all(l['planning_answer'] == topic and l['light_interaction'] == (n == 19737) for l in budgets), n
        assert d['action'] == 'reply' and [m['text'] for m in d['messages']] == [drafts[-1]['messages'][0]['text']], n
        row = ti._row(x, db)
        old = len(row.messages)
        ti._run(service, row, bundle, d, db=db, trace={'logs': logs}, snapshot=x, rid=-n)
        ti._deliver(service, row)
        sent = [m for m in row.messages[old:] if m.get('status') == 'simulated_delivered']
        assert len(sent) == 1 and sent[0]['content'] == d['messages'][0]['text']
        assert row.controls['route_variant'] == x['route_variant']
        assert row.memory.get('discussion_route') == x['profile'].get('discussion_route')
        return row

    for n, topic in [(19726, 'departure'), (19731, 'party'), (17742, 'departure'), (17220, 'departure'),
                     (17743, ''), (19151, ''), (19608, '')]:
        x, d, h = saved(n)
        assert consultation.planning_answer(dict(x, route_understanding=h[0]['interpretation'])) == topic, n
        if n in (19726, 19731):
            assert consultation.planning_excess(d, topic), n
            assert consultation.planning_answer(dict(x, route_understanding_fallback='timeout')) == topic, n
    replay(19726, 'departure', [
        dict(messages=[dict(text='9/25到10/14長假期間價格另核。')]),
        dict(messages=[dict(text='最快九月出發，時間可以慢慢看～請問幾位同行呢？', question_topic='party')])])
    x = saved(19731)[0]
    row = replay(19731, 'party', [
        dict(messages=[dict(text='九月每週二出發，想安排哪一週呢？')]),
        dict(messages=[dict(text='兩位一起去～您們旅行時喜歡自然風景還是人文景點呢？')],
             profile=dict(party_size=2), party_evidence=dict(kind='actual',message_id=x['messages'][-1]['id'],
                                                            quote=x['messages'][-1]['content']))])
    assert row.memory['party_size'] == 2
    ti._step(service, row, 899)
    assert not service.state(row).get('pending_event')
    ti._step(service, row, 1)
    assert service.state(row).get('pending_event') == 'interaction_due'
    row = replay(19737, '', [
        dict(route_choice='recommend', route_variant='tibet_overview_10d',
             messages=[dict(text='重新介紹全覽十天？')]),
        dict(messages=[dict(text='你們旅行時喜歡看雪山湖泊，還是逛古城街巷呢？')])])
    ti._step(service, row, 2)
    assert not service.state(row).get('interaction_pending')
    assert service.state(row).get('pending_event') != 'interaction_due'
    print('PASS 2309 actual histories, planning repair, timer, interaction retry and explicit requests', flush=True)
