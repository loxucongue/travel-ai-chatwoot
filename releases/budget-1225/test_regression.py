"""1.0 quote-tool regression with real catalog and synthetic, network-isolated turns."""
from copy import deepcopy
import json
import os
from pathlib import Path
import socket
import sys

import httpx
import pytest


ROOT = Path(__file__).resolve().parents[2]
BACKEND = Path(os.environ.get('ALI_TEST_BACKEND', ROOT / 'tmp/budget-1225/candidate/backend'))
sys.path.insert(0, str(BACKEND.resolve()))
os.environ.update(APP_PROFILE='evaluation', DATABASE_URL='sqlite://', OUTBOUND_MODE='disabled',
                  CHATWOOT_WRITE_ENABLED='false', LIVE_SOP_ENABLED='false', RELAY_BASE_URL='', RELAY_API_TOKEN='')

from app.reception_v3 import runtime, route_understanding as interpreter
from app.reception_v3.seasonal_quotes import departure_quote


OVERVIEW, ESSENCE, LINZHI = 'tibet_overview_10d', 'tibet_essence_8d', 'tibet_linzhi_8d'
ALI, WINTER = 'tibet_ali_15d', 'tibet_winter_8d'
PEACH, LONG_PEACH = 'peach_9d_2027', 'peach_11d_2027'
ALL = (OVERVIEW, ESSENCE, LINZHI, ALI, WINTER, PEACH, LONG_PEACH)
YEAR = ('2027-01-01', '2027-12-31')
JUNE = ('2027-06-01', '2027-06-30')
SPRING = ('2027-03-21', '2027-04-07')
NOW = '2026-12-25T12:00:00+08:00'


@pytest.fixture(scope='module')
def catalog():
    assert Path(runtime.__file__).resolve().is_relative_to(BACKEND.resolve())
    path = ROOT / 'tmp/dialogue-1223/skills-only.json'
    if path.is_file():
        return json.loads(path.read_bytes())
    return json.loads((ROOT / 'tmp/ali-1225/scenes.json').read_bytes())['19273']['skills']


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Unexpected external request')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(httpx.Client, 'send', forbidden)
    monkeypatch.setattr(runtime.settings, 'reception_route_understanding_enabled', True)


def incoming(text, key='q'):
    return dict(direction='incoming', id=key, content=text, content_type='text')


def outgoing(text, **extra):
    return dict(direction='outgoing', id='answer', status='sent', content=text, content_type='text', **extra)


def lookup(route, period, party=2, group='shared'):
    return dict(route=route, start=period[0], end=period[1], party_size=party, group_type=group)


def reference(bundle, args, profile=None):
    return departure_quote(bundle, args['route'], args['start'], args['end'], NOW,
                           party_size=args['party_size'], group_type=args['group_type'],
                           traveler_profile=profile or {})


def exercise(monkeypatch, catalog, route, question, lookups, *, topics=('departure',), travel=None,
             prior=(), profile=None, event='customer_message', intent='inquire',
             answer='您比較方便安排在上旬，還是下旬呢？', blocked=False, visible_check=None):
    """Only replace the two model calls. Compare actual tool responses with the catalog."""
    newest = incoming(question)
    profile = profile or {}
    context = dict(event=event, route_variant=route, now=NOW, messages=[*prior, newest],
                   buffered_questions=[newest] if event == 'customer_message' else [],
                   state={'completed_introductions':[route]}, profile=deepcopy(profile),
                   skills=deepcopy(catalog), available_materials=[], material_rules=[],
                   website_facts=[], website_version='fixture')
    seen, results = [], {}

    def interpret(ctx, deadline):
        evidence = dict(message_id='q', quote=question)
        time = dict(task='none')
        if travel:
            time.update(task='check_departures', date_scope='departure_window',
                        start=travel[0], end=travel[1], evidence=[evidence])
        parsed = interpreter.validate(dict(intent=intent, evidence=[evidence],
            discussed_routes=list(dict.fromkeys([route, *(a['route'] for a in lookups)])),
            answer_topics=list(topics), has_question=bool(topics), travel_time=time), interpreter.task(ctx))
        return parsed, [dict(node='route_understanding', status='completed',
                             customer_message_ids=['q'], interpretation=parsed)], 'mock-understanding'

    def model(payload, timeout):
        names = {t['function']['name']: t['function'] for t in payload['tools']}
        assert 'get_departure_quote' in names
        offered = names['get_departure_quote']['parameters']['properties']['route']['enum']
        assert set(ALL) <= set(offered)
        if visible_check is not None:
            records = [json.loads(m['content']) for m in payload['messages']
                       if m['role'] == 'user' and isinstance(m['content'], str) and m['content'].startswith('{')]
            task = next(item for item in records if item.get('event') == event and 'consultation' in item)
            assert ('_departure_check' in task['profile']) == visible_check
            if visible_check:
                assert task['profile']['_departure_check'] == profile['_departure_check']
            else:
                assert all('_departure_check' not in (m.get('profile') or {}) for m in records)
        if not seen and lookups:
            message = dict(content=None, tool_calls=[
                dict(id=f'quote-{i}', type='function',
                     function=dict(name='get_departure_quote', arguments=json.dumps(args)))
                for i, args in enumerate(lookups)])
        else:
            assert len(seen) == int(bool(lookups)), 'unexpected model retry'
            results.update({m['tool_call_id']: json.loads(m['content']) for m in payload['messages']
                            if m['role'] == 'tool'})
            message = dict(content=json.dumps(dict(messages=[dict(text=answer)]), ensure_ascii=False))
        seen.append(len(payload['messages']))
        return httpx.Response(200, request=httpx.Request('POST', 'https://offline.invalid'),
                              json=dict(choices=[dict(message=message)], usage=dict(prompt_tokens=20, completion_tokens=5)))

    monkeypatch.setattr(runtime, 'interpret', interpret)
    monkeypatch.setattr(runtime, '_post_with_deadline', model)
    decision, logs, _ = runtime.run_agent(context)
    assert decision['action'] == 'reply' and [m['text'] for m in decision['messages']] == [answer]
    assert decision['route_variant'] in ('', route)
    assert len(seen) == 1 + bool(lookups)
    assert len(results) == len(lookups)
    assert context['profile'] == profile, 'runtime must not edit stored date evidence in place'
    calls = [call for log in logs if log.get('node') == 'reception_v3' for call in log.get('tool_calls', [])]
    assert [json.loads(c['arguments']) for c in calls] == lookups
    if blocked:
        assert results['quote-0']['error'] == 'unrequested_departure_range'
        assert results['quote-0']['instruction'] and 'price_cny' not in results['quote-0']
        assert '_departure_check' not in decision['profile']
        assert '_offered_departure_check' not in decision['profile']
    else:
        for index, args in enumerate(lookups):
            result = results[f'quote-{index}']
            assert result == reference(context['skills'], args, profile)
            if args['route'] == route:
                assert decision['profile']['_departure_check'] == {**args, 'result':result}
    return decision, results


@pytest.mark.parametrize('route,period,question', [
    (OVERVIEW, JUNE, '2027年6月10天團何時可以出發？'),
    (ESSENCE, ('2027-06-10',)*2, '2027年6月10日有精華八天團嗎？'),
    (LINZHI, ('2027-06-29','2027-07-08'), '6月底或7月初，哪天有林芝8日？'),
    (ALI, ('2027-06-10',)*2, '2027年6月10日轉山團有出發嗎？'),
    (WINTER, ('2027-02-05',)*2, '冬遊藍冰2月5日有團嗎？'),
    (PEACH, SPRING, '桃花9天三月底到四月初的團期呢？'),
    (LONG_PEACH, SPRING, '桃花11天三月底到四月初有哪幾個日期？'),
])
def test_departures(monkeypatch, catalog, route, period, question):
    exercise(monkeypatch, catalog, route, question, [lookup(route, period)], travel=period,
             answer='出發日期跟名額要分開確認喔～')


@pytest.mark.parametrize('route', ALL)
def test_explicit_annual_calendar(monkeypatch, catalog, route):
    exercise(monkeypatch, catalog, route, '請列出2027年整年的出團日期，想先看看全年的安排。',
             [lookup(route, YEAR)], travel=YEAR)


@pytest.mark.parametrize('route', [OVERVIEW, ESSENCE, LINZHI, ALI, WINTER])
def test_price_with_undecided_month(monkeypatch, catalog, route):
    exercise(monkeypatch, catalog, route, '月份還沒決定，兩人拼團大概多少錢？',
             [lookup(route, YEAR)], topics=('price',), answer='您想先比較淡旺季的差別嗎？')


@pytest.mark.parametrize('routes,period,question', [
    ((ESSENCE, OVERVIEW), JUNE, '6月份精華8天和全覽10天出發日期差多少？'),
    ((LINZHI, ALI), ('2027-06-01','2027-09-30'), '6月至9月底，林芝八天跟阿里轉山有哪些團期？'),
    ((LONG_PEACH, PEACH), SPRING, '三月下旬到四月初的桃花9天和11天哪幾天出團？'),
    ((WINTER, ESSENCE), ('2027-02-01','2027-02-28'), '二月想看看藍冰8天跟精華8天，請問都有出團嗎？'),
])
def test_compare_without_switching(monkeypatch, catalog, routes, period, question):
    exercise(monkeypatch, catalog, routes[0], question, [lookup(r, period) for r in routes],
             intent='compare', travel=period, answer='這兩條線的安排可以按您的假期來比較。')


def test_previous_price_renewed_with_different_party_size(monkeypatch, catalog):
    period = ('2027-06-01','2027-09-30')
    first = lookup(OVERVIEW, period, party=2)
    prior = [incoming('6月至9月兩人拼團多少？', 'q0'), outgoing('我先按兩人拼團核對。', is_trip_quote=True)]
    profile = {'_departure_check':dict(**first, result=reference(deepcopy(catalog), first))}
    query = lookup(OVERVIEW, period, party=4)
    decision, _ = exercise(monkeypatch, catalog, OVERVIEW, '剛才那個價格換成四個人呢？', [query],
                            prior=prior, profile=profile, topics=('price',), visible_check=True)
    assert decision['profile']['_departure_check']['party_size'] == 4
    assert profile['_departure_check']['party_size'] == 2


@pytest.mark.parametrize('end,blocked', [('2027-04-03', False), ('2027-04-04', True)])
def test_unrequested_range_cutoff(monkeypatch, catalog, end, blocked):
    exercise(monkeypatch, catalog, ESSENCE, '還沒有安排時間。', [lookup(ESSENCE, ('2027-01-01', end))],
             topics=(), intent='other', blocked=blocked)


@pytest.mark.parametrize('period,visible', [(JUNE, True), (YEAR, False)])
def test_unrelated_document_turn_retains_narrow_evidence_only(monkeypatch, catalog, period, visible):
    args = lookup(OVERVIEW, period)
    profile = {'_departure_check':dict(**args, result=reference(deepcopy(catalog), args))}
    exercise(monkeypatch, catalog, OVERVIEW, '台胞證要準備什麼？', [], profile=profile, topics=('documents',),
             answer='您手邊的台胞證還在有效期限內嗎？', visible_check=visible)


@pytest.mark.parametrize('route,question', [
    ('beijing_micro_5d', '故宮怎麼安排？'), ('yunnan_tw_8d', '會去大理嗎？'),
    ('harbin_tw_9d', '雪鄉是住一晚嗎？'), (ESSENCE, '請問用什麼車？'), (ALI, '文布南村有什麼特色？')
])
def test_unrelated_turn_without_tool_calls(monkeypatch, catalog, route, question):
    decision, _ = exercise(monkeypatch, catalog, route, question, [], topics=('itinerary',),
                           answer='您比較想先看照片還是文字介紹呢？')
    assert '_departure_check' not in decision['profile']


@pytest.mark.parametrize('route,title,text,event', [
    (OVERVIEW, '上珠峰「4-6人的林芝+拉薩+珠峰10日」', '我是台灣旅客。', 'customer_message'),
    (OVERVIEW, '上珠峰「4-6人的林芝+拉薩+珠峰10日」', '我是台灣旅客。', 'introduction_completed'),
    (ESSENCE, '上珠峰「4-6人的西藏拉薩+珠峰8日」', '我還沒定下具體時間。', 'customer_message'),
])
def test_no_annual_lookup_from_title_alone(monkeypatch, catalog, route, title, text, event):
    args = lookup(route, YEAR)
    profile = {'_departure_check':dict(**args, result=reference(deepcopy(catalog), args))}
    exercise(monkeypatch, catalog, route, text, [args], topics=(), intent='other', profile=profile,
             prior=[incoming(title, 'button'), outgoing('這條線會走到珠峰。')], event=event,
             answer='想先了解沿途的住宿還是用車呢？', blocked=True, visible_check=False)


@pytest.mark.parametrize('customer,allowed', [
    ('我是台灣人', False), ('我是外國人', False), ('我是台灣旅客。', False),
    ('我還沒定下具體時間。', False), ('上珠峰「4-6人的西藏拉薩+珠峰8日」', False),
    ('我們四個人', True), ('3位', True), ('3', True), ('包團', True),
    ('什麼時候出團？', True), ('费用多少？', True), ('明年有哪些？', True),
    ('Dates and prices?', True), ('都還沒定，全年怎麼算？', True),
])
def test_calendar_source(customer, allowed):
    m = incoming(customer)
    meaning = dict(intent='other', has_question=False, travel_time={
        'task':'none', 'evidence':[dict(message_id='q', quote=customer)]})
    x = dict(messages=[m], buffered_questions=[m], event='customer_message', route_understanding=meaning)
    assert runtime._quote_scope(x) is allowed
    assert runtime._quote_scope({**x, 'route_understanding':None})
