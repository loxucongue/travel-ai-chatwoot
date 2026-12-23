"""Offline tests against a built 1.0 backend. No production credentials or message sends."""
from copy import deepcopy
import json

import httpx
import pytest

from app import model_transport
from app.config import settings
from app.reception_v3 import consultation as c, route_understanding, runtime


ALI = 'tibet_ali_15d'
WINTER = 'tibet_winter_8d'
TITLE = '6~9月【阿里大環線+轉山15日】'
PREV = '兩天都有導遊陪走，您是想去朝聖，還是想近看神山呢？'


def turn(route=ALI):
    selector = '這次預計幾位一起去呢？'
    routes = {key: {'name': key, 'aliases': [], 'version': 'test', 'interval_seconds': 2,
                    'scripts': [], 'groups': {'map': {'text': '介紹', 'assets': []}},
                    'introduction_sequence': ['map'], 'facts': []} for key in (ALI, WINTER)}
    routes[ALI].update(ali_supplement={'revision': '20261222-1'},
                       intake={'field': 'party_size', 'question': selector})
    messages = [
        dict(id='title', direction='incoming', content=TITLE),
        dict(id='menu', direction='outgoing', content=selector, status='submitted',
             content_type='input_select', v3_kind='intake'),
        dict(id='q', direction='outgoing', content=PREV, status='read'),
        dict(id='a', direction='incoming', content='其實是因為想去阿里'),
    ]
    return dict(event='customer_message', now='2026-12-23T09:54:18+00:00', route_variant=route,
                state={'completed_introductions': [route]}, profile={}, messages=messages,
                buffered_questions=messages[-1:], website_facts=[], website_version='test',
                skills={'routes': routes, 'lead_capture': {}, 'common_scripts': [], 'reply': {},
                        'material_rules': [], 'silence': {}, 'routing': {'enabled_route_variants': list(routes)},
                        'handoff': {}}, available_materials=[], material_rules=[],
                route_understanding=dict(intent='other', has_question=False, answer_topics=[],
                                         discussed_routes=[route] if route else [], selected_route='',
                                         travel_time={'task': 'none', 'start': '', 'date_scope': 'unspecified'}))


@pytest.mark.parametrize('title', [TITLE, '6~9月「阿里轉山+北中線15日」', '６～９月【阿里大環線＋轉山１５天】'])
def test_ali_ad_heading_only(title):
    x = turn()
    x['messages'][0]['content'] = title
    saved = deepcopy(x)
    assert c.verified_date_context(x)['product_title_message_ids'] == ['title']
    assert route_understanding.task(x)['product_title_message_ids'] == ['title']
    assert not c.product_title_only(title, {WINTER: x['skills']['routes'][WINTER]})
    assert saved == x


@pytest.mark.parametrize('text', ['6～9月', '六月', '我們打算' + TITLE, TITLE+'，7/10有團嗎？',
                                  '我們6月想去阿里', '6月10日', '6～9月【西藏10天】', '6月【阿里大環線+轉山15日】'])
def test_customer_dates_survive(text):
    x = turn()
    x['messages'][-1]['content'] = text
    x['profile'] = {'departure_date_start': '2027-06-10', '_consultation_needs': {
        'departure': {'message_id': 'a', 'status': 'known', 'quote': text}}}
    view = c.verified_date_context(x)
    assert view['product_title_message_ids'] == ['title']
    assert view['profile'] == x['profile']


def test_2344_response_to_preference_and_delivered_intake():
    x = turn()
    before = deepcopy(x)
    view = c.task(x)
    assert view['asked']['party'] == 'menu'
    assert '動機或偏好' in c.reply_focus(x)
    assert '不預設' in c.reply_focus(x)
    assert x == before


@pytest.mark.parametrize('change', [{'status': 'draft'}, {'status': 'failed'}, {'private': True},
                                    {'content': '您們從哪裡出發？'}, {'direction': 'incoming'}])
def test_count_only_real_delivered_selector(change):
    x = turn()
    x['messages'][1].update(change)
    assert 'party' not in c.task(x)['asked']


@pytest.mark.parametrize('event', ['interaction_due', 'silence_due', 'introduction_completed', 'human_followup'])
def test_schedulers_unchanged(event):
    x = turn()
    x.update(event=event, buffered_questions=[])
    assert not c.reply_focus(x)


@pytest.mark.parametrize('change', [{'private': True}, {'status': 'failed'}, {'status': 'draft'},
                                    {'question_topic': 'party'}, {'question_topic': 'companions'}])
def test_failed_or_unrelated_previous_question(change):
    x = turn(WINTER)
    x['messages'] = x['messages'][-2:]
    x['messages'][0].update(change)
    assert not c.reply_focus(x)


def winter():
    x = turn('')
    x['messages'] = x['messages'][-2:]
    x['messages'][0].update(question_topic='departure', content='您預計什麼時候出發？')
    x['messages'][1]['content'] = '明年12月聖誕節左右'
    x['profile'] = {'contact_status': 'provided', 'party_size_min': 4, 'group_type': 'private'}
    x['route_understanding']['travel_time'].update(date_scope='departure_window', start='2027-12')
    return x


def test_2380_plan_only():
    x = winter()
    saved = deepcopy(x)
    hint = c.reply_focus(x)
    assert '季節' in hint and '已留' in hint and '不再邀' in hint and '前文' in hint
    assert not x['profile'].get('party_size')
    assert saved == x


@pytest.mark.parametrize('change', [{'has_question': True}, {'answer_topics': ['price']}, {'intent': 'compare'},
                                    {'intent': 'select'}, {'intent': 'decline'}])
def test_no_planning_hint_for_actual_requests(change):
    x = winter()
    x['route_understanding'].update(change)
    assert not c.reply_focus(x)


@pytest.mark.parametrize('change', [{'task': 'check_departures'}, {'task': 'check_actual_connections'},
                                    {'task': 'clarify_scope'}, {'date_scope': 'whole_trip'},
                                    {'quote_party_sizes': [4]}, {'available_days': 10}])
def test_preserve_time_or_price_work(change):
    x = winter()
    x['route_understanding']['travel_time'].update(change)
    assert not c.reply_focus(x)


@pytest.mark.parametrize('text', ['只去阿里', '家人有兩位不轉山', '我不想轉山', '只走阿里，不转山可以嗎？'])
def test_ali_custom_advice_does_not_force_a_sale(text):
    x = turn()
    x['messages'][-1]['content'] = text
    x['route_understanding']['has_question'] = True
    assert '全覽10天' not in c.ali_advice(x)
    assert '不承諾' in c.reply_focus(x)
    assert '總人數' in c.reply_focus(x)
    x['route_understanding'].update(selected_route=WINTER, intent='select')
    assert not c.reply_focus(x)


def test_repair_stays_last_and_tools_work_after_customer_reply(monkeypatch):
    x = winter()
    monkeypatch.setattr(settings, 'reception_route_understanding_enabled', False)
    monkeypatch.setattr(settings, 'model_fallback_provider', 'bailian')
    monkeypatch.setattr(settings, 'gemini_model', 'qwen-plus')
    responses = [
        {'tool_calls': [{'id': 'fake', 'type': 'function',
                         'function': {'name': 'get_service_facts', 'arguments': '{}'}}]},
        {'content': json.dumps({'route_choice': 'recommend', 'messages': [{'text': '冬遊'}]})},
        {'content': json.dumps({'route_choice': 'recommend', 'profile': {'discussion_route': WINTER},
                               'messages': [{'text': '可以先參考冬遊藍冰。'}]})},
    ]
    seen = []

    def reply(payload, timeout):
        translated = model_transport._gemini_payload(payload)
        assert translated['model'] == 'qwen-plus'
        assert translated['messages'] == payload['messages'] and translated['tools'] == payload['tools']
        seen.append(deepcopy(payload['messages']))
        return httpx.Response(200, request=httpx.Request('POST', 'https://test.invalid'),
                              json={'choices': [{'message': responses.pop(0)}],
                                    'usage': {'prompt_tokens': 10, 'completion_tokens': 5}})

    monkeypatch.setattr(runtime, '_post_with_deadline', reply)
    decision, _, _ = runtime.run_agent(x)
    assert decision['profile']['discussion_route'] == WINTER
    assert len(seen) == 3
    hint = c.reply_focus(x)
    assert hint and all(sum(m.get('content') == hint for m in req) == 1 for req in seen)
    assert seen[1][-2]['role'] == 'tool' and seen[1][-1]['content'] == hint
    assert seen[2][-2]['role'] == 'assistant' and 'discussion_route' in seen[2][-1]['content']


def partial_kora():
    x = turn()
    x['messages'][-1]['content'] = '我們這一群有兩位不想轉山，其他人都想走，能這樣安排嗎？'
    x['route_understanding'].update(intent='inquire', has_question=True)
    return x


@pytest.mark.parametrize('text', [
    '不想轉山的兩位可以留在塔欽一帶，看看拉昂措。實際怎麼銜接還要核實。',
    '可以讓司機帶他們去湖旁邊。',
    '不转山的朋友可以单独走，我们会安排司机带他们逛湖。',
    '可以分開行動。',
])
def test_unpublished_plan_requires_repair_only_in_ali_context(text):
    x = partial_kora()
    d = runtime.Decision(messages=[{'text': text}]).model_dump()
    assert '替代活動' in c.validation_error(d, x)
    x['route_variant'] = WINTER
    x['route_understanding'].update(discussed_routes=[WINTER])
    assert c.validation_error(d, x) is None


@pytest.mark.parametrize('text', [
    '不轉山能否留在塔欽，請顧問確認。',
    '我們不會安排司機帶團員另外活動。',
    '不能保證可以分開行動。',
    '是否可以留在塔欽一帶要看具體安排。',
    '您問的是兩位可以留在塔欽嗎？',
    '文布南村就在當惹雍措旁。兩位不轉山的安排需要請顧問核實。',
    '抵達拉薩當天會安排司機接機。',
])
def test_questions_caveats_and_standard_service_survive(text):
    assert not c.validation_error(runtime.Decision(messages=[{'text': text}]).model_dump(), partial_kora())


def test_unpublished_claim_reenters_existing_repair_once(monkeypatch):
    x = partial_kora()
    monkeypatch.setattr(settings, 'reception_route_understanding_enabled', False)
    bad, corrected = '不想轉山的兩位可以留在塔欽一帶。', '我可以請顧問核實兩位不轉山的安排。'
    sent = []

    def invoke(payload, timeout):
        sent.append(deepcopy(payload['messages']))
        value = {'action': 'reply', 'messages': [{'text': bad if len(sent) == 1 else corrected}]}
        return httpx.Response(200, request=httpx.Request('POST', 'https://test.invalid'),
                              json={'choices': [{'message': {'content': json.dumps(value)}}],
                                    'usage': {'prompt_tokens': 10, 'completion_tokens': 5}})

    monkeypatch.setattr(runtime, '_post_with_deadline', invoke)
    d, _, _ = runtime.run_agent(x)
    assert len(sent) == 2
    assert '替代活動與接送未核准' in sent[1][-1]['content']
    assert [m['text'] for m in d['messages']] == [corrected]
