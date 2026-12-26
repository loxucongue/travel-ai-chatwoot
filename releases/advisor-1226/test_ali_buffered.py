"""Offline contract tests on the assembled worker, with a minimal dated fare catalog."""
from copy import deepcopy

import pytest

from app.reception_v3 import consultation, runtime
from app.reception_v3.seasonal_quotes import departure_quote


ALI = 'tibet_ali_15d'
OVERVIEW = 'tibet_overview_10d'
TITLE = '6~9月「阿里轉山+北中線15日」'
MINIMUM = '目前只有我和一位夥伴有意參加，能否確認最小團數是多少才能啟動此項服務？'


def context(*questions, event='introduction_completed'):
    rows, scripts = [], []
    for month in range(5, 11):
        amount = 24800 if month < 7 else 26800
        key = f'price_{month:02d}'
        rows.append(dict(date=f'2027-{month:02d}-10', price_cny=amount, script_id=key,
                         minimum_party_size=4 if month == 5 else 1, single_supplement_cny=5100,
                         advisory='可能下雪封山，先確認客人仍選這個日期再報價。' if month == 10 else ''))
        scripts.append(dict(id=key, status='active', answer_text=(
            f'【阿里15天】\n出發日：2027/{month}/10\n4–6人精緻小團：人民幣¥{amount:,}/人（2人一間；轉山當晚為多人房）'
            '\n包含：入藏相關文件、9座制氧車、司機、導遊、保險、住宿、門票、轉山接駁車、酒店早餐'
            '\n不含：機票、午晚餐、小費、轉山馬匹與背夫、單人房差及個人花費')))
    product = dict(name='阿里15天', scripts=scripts, seasonal_pricing=dict(
        schedule_mode='fixed_dates', departures=rows, years=[2027], minimum_notice_days=30))
    incoming = [dict(id=str(i), direction='incoming', content=q)
                for i, q in enumerate((TITLE, *questions))]
    return consultation.verified_date_context(dict(
        event=event, now='2026-12-26T14:57:00+08:00', route_variant=ALI,
        profile={'party_size': 2}, state={'completed_introductions': [ALI]},
        skills={'routes': {ALI: product, OVERVIEW: {'name': '全覽10天'}}},
        messages=incoming, buffered_questions=incoming[1:]))


def lookup(x, first, last=None):
    start = f'2027-{first:02d}-01'
    end = f'2027-{last or first:02d}-28'
    size = x['profile']['party_size']
    result = departure_quote(x['skills'], ALI, start, end, x['now'], party_size=size, group_type='shared')
    return dict(route=ALI, start=start, end=end, result=result, party_size=size, group_type='shared')


def resolve(x, *messages, checks=()):
    decision = runtime.Decision(messages=list(messages)).model_dump()
    checked = {}
    for check in checks:
        runtime._ali_collect(checked, check)
    runtime._ali_resolve_quotes(decision, x, checked)
    return decision


@pytest.mark.parametrize('event', ['introduction_completed', 'customer_message'])
def test_2454_two_questions_after_ad(event):
    x = context(MINIMUM, '團費', event=event)
    before = deepcopy(x)
    check = lookup(x, 6, 9)
    assert check['result']['status'] == 'ask_date'
    assert x['product_title_message_ids'] == ['0']
    assert 'price_ali_from' in runtime._ali_pricing_hint(x, {})
    answer = '您們兩位可以和其他旅客一起拼團，滿4位就成團，不必等到6位，最多6位～'
    decision = resolve(x, dict(text=answer), dict(script_id='price_ali_from'), checks=[check])
    first, second = decision['messages']
    assert first['text'] == answer and not first['is_trip_quote']
    assert second['route'] == ALI and second['is_trip_quote']
    assert not second['script_id'] and not second['quote_options']
    text = second['text']
    assert '6～9月，每月10號' in text and '24,800起／人' in text
    assert all(t not in text for t in ('5/10', '7/10', '10/10', '26,800'))
    assert text.count('包含：') == text.count('不含：') == 1
    assert all(t in text for t in ('2人一間', '轉山當晚為多人房', '保險', '轉山兩段接駁車',
                                   '機票', '轉山馬匹與背夫', '單人房差', '個人花費'))
    assert not consultation.fare_contract(x, decision, {ALI: check}, {})
    assert not consultation.validation_error(decision, x)
    assert x == before


@pytest.mark.parametrize('flag', [True, False])
def test_2454_reject_handwritten_date_table_even_if_model_omits_quote_flag(flag):
    x = context(MINIMUM, '團費')
    bad = '2027年5/10、6/10每人人民幣¥24,800；7/10～10/10每人¥26,800，都是兩人一房。'
    with pytest.raises(ValueError, match='不可自行填寫'):
        resolve(x, dict(text=bad, is_trip_quote=flag), checks=[lookup(x, 6, 9)])


def test_price_request_alone_retains_month_question_and_does_not_repeat():
    x = context('我希望先了解價格～謝謝您！')
    card = dict(script_id='price_ali_from')
    assert '哪個月份' in resolve(x, card)['messages'][0]['text']
    x['messages'].append(dict(direction='outgoing', status='sent', question_topic='departure'))
    assert '哪個月份' not in resolve(x, card)['messages'][0]['text']


def test_real_month_and_explicit_days_pass_with_checked_reference():
    x = context('7月團費和幾號出發？')
    check = lookup(x, 7)
    day, card = resolve(x, dict(text='7月10日出發。'), dict(script_id='price_07'),
                        checks=[check])['messages']
    assert day['text'] == '7月10日出發。'
    assert '2027年7月' in card['text'] and '26,800／人' in card['text']
    assert '起／人' not in card['text'] and '10日' not in card['text']
    with pytest.raises(ValueError):
        resolve(x, dict(script_id='price_ali_from'), checks=[check])
    with pytest.raises(ValueError):
        resolve(x, dict(script_id='price_08'), checks=[check])


def test_may_minimum_does_not_authorize_a_substitute_quote():
    x = context('我們兩位想問5月費用')
    check = lookup(x, 5)
    assert check['result']['status'] == 'ask_date' and check['result']['minimum_party_size'] == 4
    for key in ('price_05', 'price_ali_from'):
        with pytest.raises(ValueError):
            resolve(x, dict(script_id=key), checks=[check])
    x['profile']['party_size'] = 4
    assert '5月10日' in resolve(x, dict(script_id='price_05'), checks=[lookup(x, 5)])['messages'][0]['text']


@pytest.mark.parametrize('profile', [{'group_type': 'private'}, {'guest_segment': 'custom'}, {'party_size': 7}])
def test_private_or_nonstandard_cannot_use_shared_reference(profile):
    x = context('團費')
    x['profile'].update(profile)
    with pytest.raises(ValueError):
        resolve(x, dict(script_id='price_ali_from'))


@pytest.mark.parametrize('event', ['silence_due', 'interaction_due', 'introduction_completed'])
def test_no_price_instruction_for_outbound_tasks_or_unprompted_wrap(event):
    x = context(event=event)
    assert not runtime._ali_pricing_hint(x, {})
    x['buffered_questions'] = [dict(private=True, content='團費'), dict(direction='outgoing', content='團費')]
    assert not runtime._ali_pricing_hint(x, {})


def test_other_products_and_ancillary_costs_remain_untouched():
    x = context('單房差多少？')
    ancillary = dict(text='單房差為人民幣6,000元。')
    assert resolve(x, ancillary)['messages'][0]['text'] == ancillary['text']
    x['route_variant'] = OVERVIEW
    assert not runtime._ali_pricing_hint(x, {})
    msg = dict(text='團費人民幣¥12,000／人', route=OVERVIEW, is_trip_quote=True)
    assert resolve(x, msg) == runtime.Decision(messages=[msg]).model_dump()
