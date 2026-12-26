"""Offline tests against the advisor-1226 assembled calendar fixture (on PYTHONPATH)."""
from copy import deepcopy

import pytest

from app.reception_v3 import runtime
from test_ali_buffered import ALI, OVERVIEW, context, lookup, resolve


@pytest.mark.parametrize('question', [
    '7月團費', '七月費用', '７／１０多少錢', '2027年7月團費', '2027-07-10報價', '7.10出發多少錢？',
    '5月團費', '10月團費', '六月至九月有哪些費用？',
])
def test_floor_never_replaces_a_requested_month_without_any_lookup(question):
    with pytest.raises(ValueError, match='有明確日期'):
        resolve(context(question), dict(script_id='price_ali_from'))


@pytest.mark.parametrize('question', ['4-6人拼團價？', '4～6人小團團費', '13–14公里怎麼走？團費？', '2.5萬預算，團費？'])
def test_capacity_and_distances_do_not_select_a_month(question):
    x = context(question)
    text = resolve(x, dict(script_id='price_ali_from'), checks=[lookup(x, 7)])['messages'][0]['text']
    assert '24,800起／人' in text and '26,800' not in text
    with pytest.raises(ValueError, match='廣告月份'):
        resolve(x, dict(script_id='price_07'), checks=[lookup(x, 7)])


@pytest.mark.parametrize('question', ['春節有團嗎？', '冬季還能去嗎？'])
def test_prior_seasonal_lookup_restriction_is_preserved(question):
    x = context(question)
    assert not runtime._ali_dates(question)
    with pytest.raises(ValueError, match='已有核價結果'):
        resolve(x, dict(script_id='price_ali_from'), checks=[lookup(x, 7)])


@pytest.mark.parametrize('question', ['2028年7月團費', '2027年7月15日團費', '8月團費', '我們兩個，5月團費'])
def test_wrong_checked_departure_is_not_substituted(question):
    x = context(question)
    with pytest.raises(ValueError, match='所問日期'):
        resolve(x, dict(script_id='price_07'), checks=[lookup(x, 7)])


def test_month_from_structured_travel_time():
    x = context('團費', event='customer_message')
    x['route_understanding'] = {'travel_time': {'start': '2027-08-01', 'end': '2027-08-31'}}
    with pytest.raises(ValueError, match='所問日期'):
        resolve(x, dict(script_id='price_07'), checks=[lookup(x, 7)])
    assert '8月' in resolve(x, dict(script_id='price_08'), checks=[lookup(x, 8)])['messages'][0]['text']


@pytest.mark.parametrize('question', ['比較6-8月團費', '六、七、八月各多少？'])
def test_multi_month_comparison_uses_matching_rows_only(question):
    x = context(question)
    checks = [lookup(x, i) for i in range(6, 10)]
    keys = ['price_06', 'price_07', 'price_08']
    card = resolve(x, dict(quote_options=keys), checks=checks)['messages'][0]['text']
    assert '24,800' in card and '26,800' in card and '9月' not in card
    with pytest.raises(ValueError, match='所問日期'):
        resolve(x, dict(quote_options=keys+['price_09']), checks=checks)


@pytest.mark.parametrize('question', ['我們兩個，5月團費', '如果我們4位報名，5月費用？', '4人成團，5月團費？'])
def test_minimum_uses_real_participants_not_the_tool_argument(question):
    x = context(question)
    forged = deepcopy(x)
    forged['profile']['party_size'] = 4
    with pytest.raises(ValueError, match='實際同行人數'):
        resolve(x, dict(script_id='price_05'), checks=[lookup(forged, 5)])


def test_group_limit_from_current_guest_message():
    x = context('我們七位想問團費')
    with pytest.raises(ValueError, match='非本線拼團'):
        resolve(x, dict(script_id='price_ali_from'))


def october(answer, **flags):
    x = context('10月團費？', event='customer_message')
    warning = dict(direction='outgoing', route_variant=ALI, status='delivered', question_topic='departure',
                   content='10月10日可能下雪封山，您還想選這個日期嗎？')
    warning.update(flags)
    current = dict(direction='incoming', id='3', content=answer)
    x['messages'] += [warning, current]
    x['buffered_questions'] = [current]
    return x


@pytest.mark.parametrize('answer,flags', [
    ('好的', {'status': 'failed'}), ('是', {'private': True}), ('可以', {'route_variant': OVERVIEW}),
    ('好', {'content': '9月可能下雪封山，您還想選這個日期嗎？'}),
    ('不想去10月', {}), ('10月會下雪嗎？', {}), ('想了解風險', {}),
    ('10月還是有機會封山嗎？', {}), ('10月有哪些選擇？', {}), ('9月還是10月比較好？', {}),
    ('如果選10月還需要其他費用嗎', {}), ('我選10月嗎？', {}), ('還是想選10月或9月', {}),
    ('好', {'content': '10月可能下雪封山，要不要我介紹別條線？'}),
    ('是的', {'content': '10月可能下雪封山，還想了解其他方案嗎？'}),
    ('可以', {'content': '10月可能下雪封山，您要改選9月嗎？'}),
])
def test_october_requires_real_warning_and_confirmation(answer, flags):
    x = october(answer, **flags)
    with pytest.raises(ValueError, match='說明日期風險'):
        resolve(x, dict(script_id='price_10'), checks=[lookup(x, 10)])


def test_october_short_assent_is_bound_to_the_warning_question():
    x = october('10月還會下雪嗎？')
    x['messages'].extend([dict(direction='outgoing', status='delivered', content='要先看路線圖嗎？'),
                          dict(direction='incoming', id='4', content='好的')])
    x['buffered_questions'] = x['messages'][-1:]
    with pytest.raises(ValueError, match='說明日期風險'):
        resolve(x, dict(script_id='price_10'), checks=[lookup(x, 10)])


@pytest.mark.parametrize('answer', ['好的', '是的', '還是想選十月，請報價', '我們確定選10月10日', '我就選10月，費用多少呢？'])
def test_october_after_confirmation(answer):
    x = october(answer)
    card = resolve(x, dict(script_id='price_10'), checks=[lookup(x, 10)])['messages'][0]['text']
    assert '10月' in card and '26,800' in card
    cancel = dict(direction='incoming', id='4', content='不想去10月了')
    x['messages'].append(cancel)
    x['buffered_questions'] = [cancel]
    with pytest.raises(ValueError, match='說明日期風險'):
        resolve(x, dict(script_id='price_10'), checks=[lookup(x, 10)])


@pytest.mark.parametrize('question', ['想換成全覽10天，兩位成團嗎？', '不看阿里了，想看全覽10天'])
def test_changed_route_has_no_ali_hint_or_price(question):
    x = context(question)
    assert not runtime._ali_pricing_hint(x, {})
    with pytest.raises(ValueError, match='其他產品'):
        resolve(x, dict(script_id='price_ali_from'))
    msg = dict(route=OVERVIEW, text='請問您想了解哪個月份的全覽10天？')
    assert resolve(x, msg) == runtime.Decision(messages=[msg]).model_dump()


def test_calendar_without_pricing_stays_unmodified():
    x = context('10月哪天出發？')
    msg = dict(text='10月10日出發，可能下雪封山。')
    assert resolve(x, msg, checks=[lookup(x, 10)]) == runtime.Decision(messages=[msg]).model_dump()
