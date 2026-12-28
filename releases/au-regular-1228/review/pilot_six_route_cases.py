"""Isolated AU six-route release integration tests. Real publishers, gates and fake transports."""
import json

import pytest
from sqlalchemy import select
from app.models import HandoffTask
from app.reception_pilot import service
from test_combined import lane
from test_au_page_flow import NINE, ELEVEN, ready

A, L = 'tibet_overview_10d', 'tibet_linzhi_8d'
B, W = 'tibet_essence_8d', 'tibet_winter_8d'
PRODUCTS = [NINE, ELEVEN, A, L, B, W]


def start(lane, monkeypatch):
    return ready(lane, 'automatic', monkeypatch, PRODUCTS, shared=True, locale='en')


def inspect_call(req):
    return '\n'.join(m['content'] for m in req['messages'] if isinstance(m['content'], str))


def no_tariff(req):
    body = inspect_call(req)
    assert '"fare_routes": []' in body or '"fare_routes":[]' in body
    assert 'per_person_cny_by_party_size' not in body
    assert '10480' not in body and '10,480' not in body
    assert 'get_departure_quote' not in [t['function']['name'] for t in req.get('tools', [])]
    assert req['thinking']['type'] == 'disabled'


@pytest.mark.parametrize('route,query,locale,expect', [
    (A, '其他时间｜西藏全览10日', 'zh-Hans', '林芝住两晚'),
    (L, '林芝进8日', 'zh-Hans', '林芝'),
    (B, '西藏精華8日', 'zh-Hant', '拉薩'),
    (W, '冬游西藏8日', 'zh-Hans', '冰'),
    (A, 'Tibet from Nyingchi to Everest in 10 days', 'en', 'Nyingchi'),
])
def test_new_titles_have_real_answers_and_no_sibling_prices(lane, monkeypatch, route, query, locale, expect):
    batch, client, turn, calls = start(lane, monkeypatch)
    assert batch.approval.shared
    row = turn(101, query, dict(profile=dict(reply_locale=locale), response=dict(kind='overview', route=route)))
    assert len(calls) == 1
    assert expect in str(client.create_text_message.call_args), str(service.state(row).get('last_error'))
    no_tariff(calls[0])
    assert not lane.scalar(select(HandoffTask.id))
    text = {'en': 'The fare still needs to be checked. The tour starts in Nyingchi.',
            'zh-Hans': '这条常规线的团费需要另核，团内用车和早餐已包含。',
            'zh-Hant': '這條常規線的團費需要另核，團內用車和早餐已包含。'}[locale]
    row = turn(102, {'en':'What does it cost?', 'zh-Hans':'费用和包含项目呢？', 'zh-Hant':'費用和包含項目呢？'}[locale],
               dict(response=dict(kind='answer', text=text)))
    assert len(calls) == 2 and client.create_text_message.call_count == 2
    no_tariff(calls[1])
    assert text in str(client.create_text_message.call_args)
    assert not lane.scalar(select(HandoffTask.id))


def test_new_edition_keeps_the_existing_peach_quote(lane, monkeypatch):
    batch, client, turn, calls = start(lane, monkeypatch)
    row = turn(101, '9天桃花团两个人拼团多少钱？',
               dict(profile=dict(reply_locale='zh-Hans'),
                    response=dict(kind='fare', basis='shared', sizes=[2], routes=[NINE])))
    assert len(calls) == client.create_text_message.call_count == 1
    assert '10,780' in str(client.create_text_message.call_args)
    assert 'pending_confirmation' in inspect_call(calls[0])
    assert calls[0]['thinking']['type'] == 'disabled'
    assert not lane.scalar(select(HandoffTask.id))


def test_delivered_question_is_not_requested_again_after_name(lane, monkeypatch):
    _, client, turn, calls = start(lane, monkeypatch)
    first = 'The 9-day tour skips Everest. The 11-day trip includes it.'
    pick = 'Which option suits you better?'
    turn(101, 'I am looking at the two blossom tours.', dict(
        response=dict(kind='answer', text=first, next_question=pick)))
    assert pick in str(client.create_text_message.call_args)
    assert 'next_question' in inspect_call(calls[0])
    hello = 'Nice to meet you, Pat.'
    row = turn(102, 'My name is Pat.', dict(response=dict(kind='answer', text=hello, next_question=pick)))
    received = client.create_text_message.call_args.args[1]
    assert received == hello and len(calls) == client.create_text_message.call_count == 2
    prompt = inspect_call(calls[1])
    assert 'last_delivered_question' in prompt and 'next_question' not in prompt
    assert 'answer_without_optional_question' in prompt and '"missing_topics"' not in prompt
    assert not row.controls.get('route_variant') and not lane.scalar(select(HandoffTask.id))
    third = 'Yes, the 11-day trip includes Everest.'
    turn(103, 'Does the 11-day option include Everest?', dict(response=dict(kind='answer', text=third)))
    assert client.create_text_message.call_args.args[1] == third
    assert len(calls) == 3


def test_private_cancelled_and_queued_questions_are_not_delivered():
    from app.reception_pilot.inbound_terms import exchange
    messages = [dict(id='cw-1', direction='incoming', content='Hi', status='received')]
    for index, status in enumerate(['draft', 'cancelled', 'queued', 'submission_unknown', 'failed', 'read']):
        messages.append(dict(id=f'm-{index}', direction='outgoing', content='What date?', status=status,
                             private=status == 'read'))
    messages.append(dict(id='cw-2', direction='incoming', status='received', content='I am Pat'))
    context = dict(event='customer_message', buffered_questions=messages[-1:], messages=messages)
    assert exchange(context) == {'allow_optional_question': True}
    messages[1]['status'] = 'delivered'
    assert not exchange(context)['allow_optional_question']


def test_title_correction_and_budget_survive_both_switches(lane, monkeypatch):
    _, client, turn, calls = start(lane, monkeypatch)
    turn(101, '其他时间｜西藏全览10日',
         dict(profile=dict(reply_locale='zh-Hans'), response=dict(kind='overview', route=A)))
    no_tariff(calls[0])
    turn(102, '那看9天的桃花团，我们两位拼团多少钱？',
         dict(response=dict(kind='fare', basis='shared', sizes=[2], routes=[NINE])))
    assert '10,780' in str(client.create_text_message.call_args)
    turn(103, '还是林芝进8日吧，含珠峰吗？',
         dict(response=dict(kind='answer', text='林芝进八日不去珠峰，主要走林芝、拉萨和日喀则。')))
    assert '不去珠峰' in str(client.create_text_message.call_args)
    no_tariff(calls[2])
    assert len(calls) == client.create_text_message.call_count == 3


@pytest.mark.parametrize('route,label,day', [(A, '西藏全览10日', 'D10'), (L, '林芝进8日', 'D8'),
                                              (B, '西藏精华8日', 'D8'), (W, '冬游西藏8日', 'D8')])
def test_real_daily_itinerary_without_map_or_quotation(lane, monkeypatch, route, label, day):
    _, client, turn, calls = start(lane, monkeypatch)
    text = f'麻烦发一下{label}的每日行程。'
    row = turn(101, text, dict(profile=dict(reply_locale='zh-Hans'), requested_material={
        'route': route, 'kind': 'itinerary', 'locale': 'zh-Hans', 'message_id': 'cw-101', 'quote': text}))
    assert len(calls) == 1
    parts = [call.args[1] for call in client.create_text_message.call_args_list]
    assert 1 <= len(parts) <= 2 and len(parts) == len(set(parts))
    answer = '\n'.join(parts)
    from app.reception_pilot import requested_material, markets
    itinerary, _ = requested_material._itinerary(markets.for_market('au_page')['products'][route], 'zh-Hans')
    assert ''.join(answer.split()) == ''.join(itinerary.split())
    assert 'D1' in answer and day in answer and '10,780' not in answer
    if route in (A, B):
        assert '12 月' in answer and '不去大本营' in answer
    if route == L:
        assert '珠峰大本营' not in answer
    assert not lane.scalar(select(HandoffTask.id))


@pytest.mark.parametrize('label', ['西藏全览10日', '林芝進8日', '西藏精华8日', '冬游西藏8日'])
def test_named_unpriced_product_cannot_borrow_a_dated_peach_fare(lane, monkeypatch, label):
    _, client, turn, calls = start(lane, monkeypatch)
    query = f'{label}两位2027年3月28日出发，团费多少？'
    text = '常规线的团费需要按实际团期核实。往返机票另计。'
    wrong = dict(response=dict(kind='fare', routes=[NINE], basis='shared', sizes=[2]))
    row = turn(101, query, wrong, dict(profile=dict(reply_locale='zh-Hans'), response=dict(kind='answer', text=text)))
    assert client.create_text_message.call_count == 1
    assert client.create_text_message.call_args.args[1] == text
    assert len(calls) == 2 and not lane.scalar(select(HandoffTask.id))
    no_tariff(calls[0])
    assert '10,780' not in str(client.create_text_message.call_args_list)


def test_duplicate_button_is_one_focus_and_all_sources_are_preserved(lane, monkeypatch):
    from app.reception_pilot.inbound_terms import current_request
    msgs = [dict(direction='incoming', status='received', content=txt, id='cw-'+str(i))
            for i, txt in enumerate(('西藏全览10日','西藏全览10日','林芝进8日'), 101)]
    context = dict(event='customer_message', messages=msgs, buffered_questions=msgs, skills={'routes': {}})
    task = dict(profile={}, pricing_evidence={})
    current_request(task, context, catalog={'regular_routes':[A, L], 'fare_routes':[]})
    focus = task['conversation_focus']['current_questions']
    assert [m['text'] for m in focus] == ['西藏全览10日','林芝进8日']
    assert focus[0]['also_received'] == ['cw-102'] and len(msgs) == 3
    assert all('also_received' not in m for m in msgs)
