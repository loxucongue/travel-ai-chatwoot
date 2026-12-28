"""Offline 1.0 worker checks. Use the 11-product 1228 catalog, no network or writes."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.reception_config import ReceptionConfiguration
from app.reception_v3 import runtime, skills


NOW = '2026-12-28T03:00:00Z'
TEN = 'tibet_overview_10d'
WINTER = 'tibet_winter_8d'
PEACH = 'peach_9d_2027'
CONFIG = Path(__file__).resolve().parents[3] / 'tmp/ready-1228/harness/cfg.json'


@pytest.fixture(scope='module')
def catalog():
    cfg = ReceptionConfiguration.model_validate(json.loads(CONFIG.read_bytes())).model_dump()
    db = SimpleNamespace(get=lambda typ, key: SimpleNamespace(value=deepcopy(cfg))
                         if key == 'route_reception_config' else None)
    bundle = skills.compile_skills(db)
    assert len(bundle['routes']) == 11 and 'jiangnan_micro_5d' in bundle['routes']
    return bundle


def context(catalog, customer, route=PEACH):
    return dict(skills=deepcopy(catalog), event='customer_message', route_variant=route,
                profile={}, messages=[dict(id='u1', direction='incoming', content=customer)], state={},
                now=NOW, available_materials=[], website_facts=[], website_version='test')


def answer(**kwargs):
    return {'content': runtime.Decision(**kwargs).model_dump_json()}


def offer(route=WINTER):
    return answer(route_variant=PEACH, route_choice='recommend', profile={'discussion_route': route},
                  messages=[{'text': '可以參考這條行程。'}])


def quote(day):
    args = dict(route=WINTER, start=day, end=day, party_size=2, group_type='shared')
    return {'tool_calls': [{'id': 'q1', 'type': 'function', 'function': {
        'name': 'get_departure_quote', 'arguments': json.dumps(args)}}]}


def run(monkeypatch, ctx, *turns):
    requests = []

    def respond(payload, timeout):
        requests.append(deepcopy(payload))
        return httpx.Response(200, request=httpx.Request('POST', 'https://test.invalid'), json={
            'choices': [{'message': turns[len(requests) - 1]}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 5}})

    monkeypatch.setattr(runtime, '_post_with_deadline', respond)
    decision, logs, _ = runtime.run_agent(ctx)
    assert len(requests) == len(turns)
    return decision, [l for l in logs if l['node'] == 'reception_v3'], requests


@pytest.mark.parametrize('route, day, amount', [
    (WINTER, '2027-02-05', 10980), ('tibet_essence_8d', '2027-02-06', 11480), (TEN, '2027-02-10', 12980)])
def test_special_departures_and_permit_evidence(catalog, route, day, amount):
    def check(when=day, now=NOW, **kwargs):
        return runtime.departure_quote(catalog, route, when, when, now, **kwargs)
    result = check(party_size=2, group_type='shared')
    assert result['status'] == 'quoted' and result['price_cny'] == amount and result['route_variant'] == route
    assert result['departure_examples'] == [day] and result['special_departure']
    assert 'single_supplement_cny' not in result
    assert result['script_id'] in {s['id'] for s in catalog['routes'][route]['scripts']}
    assert check('2027-02-07')['status'] == 'holiday'
    assert check(group_type='private')['status'] == 'advisor'
    assert check(party_size=7)['status'] == 'advisor'
    assert check(day.replace('2027', '2028'))['status'] == 'unavailable'
    # Under 30 days only confirmed traveler evidence can change this result.
    for document, residence, text, permit, status in (
            ('unknown', 'unknown', '', 'unknown', 'ask_document'),
            ('taiwan_permit', 'taiwan', '我用台胞證', 'required', 'advisor'),
            ('home_return', 'hong_kong', '我用香港回鄉證', 'exempt', 'quoted')):
        evidence = [{'message_id': 'u1', 'quote': text}] if text else []
        profile = {'_traveler_documents': dict(document=document, residence=residence, scope='self', evidence=evidence)}
        checked = check(now='2027-01-25T00:00:00Z', traveler_profile=profile)
        assert checked['traveler_permit_status'] == permit and checked['status'] == status
        if permit == 'exempt':
            assert checked['price_cny'] == amount and checked['departure_examples'] == [day]
        else:
            assert 'price_cny' not in checked and 'script_id' not in checked
    assert check(now='2027-01-25T00:00:00Z')['status'] == 'ask_document'


def test_april_closed_route_blocks_same_route_intro_before_delivery(catalog, monkeypatch):
    ctx = context(catalog, '4月', TEN)
    decision, logs, requests = run(monkeypatch, ctx, answer(route_variant=TEN, start_introduction=True),
        answer(route_variant=TEN, interrupt=True, messages=[{'text': '四月可以參考桃花行程。'}]))
    assert any('season_closed' in m.get('content', '') for m in requests[0]['messages'] if m['role'] == 'user')
    assert [l['status'] for l in logs] == ['quote_rejected', 'completed']
    assert '未開放' in logs[0]['validation_error']
    assert decision['profile']['departure_window'] == '4月'
    check = decision['profile']['_departure_check']
    assert check['route'] == TEN and check['start'] == '2027-04-01' and check['end'] == '2027-04-30'
    assert check['result']['status'] == 'unavailable' and check['result']['reason_code'] == 'season_closed'
    assert not decision['start_introduction'] and decision['interrupt']
    assert decision['messages'][0]['text'] == '四月可以參考桃花行程。'


def test_open_route_introduction_still_runs(catalog, monkeypatch):
    decision, logs, _ = run(monkeypatch, context(catalog, '6月', TEN),
                            answer(route_variant=TEN, start_introduction=True))
    assert decision['start_introduction'] and logs[0]['status'] == 'completed'
    assert decision['profile']['_departure_check']['result']['status'] == 'quoted'


@pytest.mark.parametrize('text', ['8天，不去珠峰，先看行程', '想看看冬季的風景'])
def test_undated_offer_needs_no_date_or_fare(catalog, monkeypatch, text):
    decision, logs, _ = run(monkeypatch, context(catalog, text), offer())
    assert decision['route_choice'] == 'recommend' and not logs[0]['tool_calls']
    assert '_offered_departure_check' not in decision['profile']


def test_dated_alternative_uses_latest_message_no_silent_switch(catalog, monkeypatch):
    ctx = context(catalog, '2027年5月')
    ctx['profile'] = {'departure_window': '2027-01', '_departure_check': {
        'route': PEACH, 'start': '2027-01-28', 'end': '2027-01-28', 'result': {'status': 'quoted'}}}
    d, logs, _ = run(monkeypatch, ctx, offer(), offer('tibet_linzhi_8d'))
    assert [l['status'] for l in logs] == ['quote_rejected', 'completed']
    assert d['route_variant'] == PEACH and d['profile']['discussion_route'] == 'tibet_linzhi_8d'
    assert '_offered_departure_check' not in d['profile']


def test_winter_recommendation_rechecks_and_persists_evidence(catalog, monkeypatch):
    ctx = context(catalog, '8天，不去珠峰，先看行程')
    ctx['profile'] = dict(departure_window='2027-01-28', party_size=2)
    decision, logs, _ = run(monkeypatch, ctx, offer(), quote('2027-01-28'), offer())
    assert '須用get_departure_quote' in logs[0]['validation_error']
    assert logs[1]['tool_calls'][0]['name'] == 'get_departure_quote'
    checked = decision['profile']['_offered_departure_check']
    assert checked['route'] == WINTER and checked['result']['status'] == 'quoted'
    assert checked['party_size'] == 2 and checked['start'] == checked['end'] == '2027-01-28'
    assert decision['route_variant'] == PEACH and decision['messages'][0]['text'] == '可以參考這條行程。'


@pytest.mark.parametrize('month', ['2027-05', '五月', '2027-01', '一月'])
def test_mismatched_tool_result_does_not_override_known_month(catalog, monkeypatch, month):
    ctx = context(catalog, '先看行程')
    ctx['profile'] = {'departure_window': month}
    final = answer(route_variant=PEACH, messages=[{'text': '我先幫您看看其他行程。'}])
    d, logs, _ = run(monkeypatch, ctx, quote('2027-01-28'), offer(), final)
    assert logs[1]['status'] == 'quote_rejected' and d['route_choice'] == 'unchanged'
    assert '_offered_departure_check' not in d['profile']


@pytest.mark.parametrize('month,content,ok', [
    ('2027-12','可以先參考冬遊藍冰。',True),
    ('2027-05','可以先參考冬遊藍冰。',False),
    ('2027-12','12 月團費 9280 元，保證有團。',False),
    ('2027-12','可以出發，有名額。',False)])
def test_future_idea_never_authorizes_an_unchecked_departure(catalog, month, content, ok):
    from app.reception_v3 import winter_offer
    ctx=context(catalog,month,route='')
    ctx['messages'].insert(0, dict(id='q',direction='outgoing',question_topic='departure',
                           content='您預計什麼時候出發？',status='read'))
    ctx['route_understanding']=dict(has_question=False, intent='other',answer_topics=[],
                                   travel_time=dict(date_scope='departure_window',task='none',start=month))
    d=runtime.Decision(route_choice='recommend',profile=dict(discussion_route=WINTER),
                       messages=[{'text':content}]).model_dump()
    checks={}
    issue=winter_offer.review(ctx,ctx['messages'][-1],None,{},checks,d)
    assert (issue is None)==ok and not checks


@pytest.mark.parametrize('question', ['5月出發可以嗎？', '改成五月，怎麼去？', '2027年5月我想去西藏'])
def test_customer_changed_month_overrides_a_stale_tool_call(catalog, monkeypatch, question):
    ctx=context(catalog,question)
    ctx['profile']={'departure_window':'2027-01','_departure_check': {
        'route':PEACH,'start':'2027-01-28','end':'2027-01-28','result':{'status':'quoted'}}}
    d, logs, _=run(monkeypatch,ctx,quote('2027-01-28'),offer(),offer('tibet_linzhi_8d'))
    assert logs[1]['status']=='quote_rejected'
    assert d['profile']['discussion_route']=='tibet_linzhi_8d' and '_offered_departure_check' not in d['profile']
