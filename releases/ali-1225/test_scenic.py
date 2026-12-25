"""1.0 only. Exercise the assembled prompt and a simulated model turn without delivery."""
from copy import deepcopy
import json

import httpx
import pytest

from app.config import settings
from app.reception_v3 import consultation as c, runtime


ALI = 'tibet_ali_15d'
ESS = 'tibet_essence_8d'
REQUEST = '先看經典，從四川開始沿途停靠看景318,有這個行程嗎'


def turn(question=REQUEST):
    routes = {key: {'name': key, 'aliases': [], 'version': 'test', 'interval_seconds': 2,
                    'scripts': [], 'groups': {'map': {'text': '介紹', 'assets': []}},
                    'introduction_sequence': ['map'], 'facts': []} for key in (ESS, ALI)}
    messages = [dict(id='q', direction='outgoing', content='想先看哪種體驗？', status='read'),
                dict(id='a', direction='incoming', content=question)]
    return dict(event='customer_message', now='2026-12-24T14:36:00+00:00', route_variant=ESS,
                profile={}, state={'completed_introductions': [ESS]}, messages=messages,
                buffered_questions=messages[-1:], website_facts=[], website_version='test',
                skills={'routes': routes, 'lead_capture': {}, 'common_scripts': [], 'reply': {},
                        'material_rules': [], 'silence': {}, 'handoff': {},
                        'routing': {'enabled_route_variants': list(routes),
                                    'outside_catalog_action': 'consult_advisor'}},
                available_materials=[], material_rules=[],
                route_understanding=dict(intent='inquire', has_question=True,
                                         answer_topics=['itinerary'], selected_route='', discussed_routes=[],
                                         travel_time={'task': 'none', 'start': '', 'date_scope': 'unspecified'}))


@pytest.mark.parametrize('text', [
    REQUEST, '有成都出發318國道的行程嗎？', '有318入藏團嗎', '有川藏線嗎', '走Ｇ３１８進藏？',
    '我想走川藏南线', '从四川走G318进藏可以吗？',
])
def test_road_planning_advice_is_scoped_and_does_not_mutate_context(text):
    x = turn(text)
    before = deepcopy(x)
    hint = c.reply_focus(x)
    assert all(s in hint for s in ['318', '4位', '包團', '阿里環線15天', '不承諾', '先不索取', '最多問一個'])
    assert x == before


@pytest.mark.parametrize('text', [
    '那這個從林芝進拉薩是開318公路嗎', '3/18成都轉機', '成都飛拉薩CA318', '成都318元',
    '從四川開318公里嗎', '成都出發1318元？', '這趟有走318嗎？', '我想從四川搭機去林芝',
])
def test_passage_dates_airfare_and_other_numbers_are_not_full_road_inquiries(text):
    hint = c.reply_focus(turn(text))
    assert '318' not in hint and '阿里環線' not in hint


def test_ambiguous_road_only_needs_clarification():
    hint = c.reply_focus(turn('318公路'))
    assert '途經' in hint and '包團' not in hint and '阿里' not in hint


def test_merged_turn_only():
    x = turn('從四川出發')
    x['messages'].append(dict(id='b', direction='incoming', content='有走318的團嗎？'))
    x['buffered_questions'] = x['messages'][-2:]
    assert '包團' in c.reply_focus(x)
    x['messages'].append(dict(id='c', direction='incoming', content='還是先看經典八天吧'))
    x['buffered_questions'] = x['messages'][-1:]
    assert '318' not in c.reply_focus(x)
    x['buffered_questions'] = []
    assert '318' not in c.reply_focus(x)


@pytest.mark.parametrize('case', ['private', 'advisor', 'silence', 'connection', 'selected', 'declined', 'other_market'])
def test_do_not_reopen_a_road_request(case):
    x = turn()
    if case == 'private':
        x['messages'][-1]['private'] = True
    elif case == 'advisor':
        x['messages'][-1]['direction'] = 'outgoing'
    elif case == 'silence':
        x['event'] = 'silence'
    elif case == 'connection':
        x['messages'][-1]['content'] = '本來想走318川藏公路到林芝，改成成都轉機怎麼走？'
        x['route_understanding']['travel_time']['task'] = 'explain_connections'
    elif case == 'selected':
        x['route_understanding']['selected_route'] = ESS
    elif case == 'declined':
        x['route_understanding']['intent'] = 'decline'
    else:
        x['skills']['routes'] = {'harbin': {}}
    assert '318' not in c.reply_focus(x)


@pytest.mark.parametrize('case', ['days', 'saved_days', 'disabled', 'missing'])
def test_alternative_requires_time_and_enabled_product(case):
    x = turn()
    if case == 'days':
        x['route_understanding']['travel_time']['available_days'] = 10
    elif case == 'saved_days':
        x['profile']['trip_days'] = 8
    elif case == 'disabled':
        x['skills']['routing']['enabled_route_variants'] = [ESS]
    else:
        del x['skills']['routes'][ALI]
    hint = c.reply_focus(x)
    assert '包團' in hint and '阿里環線' not in hint


def test_only_318_or_explicit_quote_and_handoff_take_priority():
    x = turn('只想走318進藏，請顧問報價，不要再問我聯絡方式')
    x['route_understanding']['answer_topics'] = ['price']
    hint = c.reply_focus(x)
    assert all(s in hint for s in ['只走318', '不套其他線報價', '已要求顧問', '拒聯不再邀'])


def test_unmatched_route_guidance_does_not_add_product_facts():
    x = turn('有走另一條公路的行程嗎？')
    hint = c.reply_focus(x)
    assert '目錄外' in hint and '阿里' not in hint and '318' not in hint
    x['route_understanding']['discussed_routes'] = [ESS]
    assert '目錄外' not in c.reply_focus(x)


def test_recommendation_is_not_a_selection(monkeypatch):
    x = turn()
    monkeypatch.setattr(settings, 'reception_route_understanding_enabled', False)
    seen = []

    def reply(payload, timeout):
        seen.append(deepcopy(payload['messages']))
        answer = {'route_choice': 'recommend', 'profile': {'discussion_route': ALI},
                  'messages': [{'text': '常規拼團沒有走完整段318，4位以上可以討論包團。'
                                        '喜歡沿途看景，也可以參考阿里環線15天。'}]}
        return httpx.Response(200, request=httpx.Request('POST', 'https://test.invalid'),
                              json={'choices': [{'message': {'content': json.dumps(answer)}}],
                                    'usage': {'prompt_tokens': 10, 'completion_tokens': 5}})

    monkeypatch.setattr(runtime, '_post_with_deadline', reply)
    decision, _, _ = runtime.run_agent(x)
    hint = c.reply_focus(x)
    assert hint and len(seen) == 1
    assert sum((m.get('content') or '').count(hint) for m in seen[0] if m['role'] == 'system') == 1
    assert decision['profile']['discussion_route'] == ALI and x['route_variant'] == ESS
    assert decision['route_choice'] == 'recommend'
