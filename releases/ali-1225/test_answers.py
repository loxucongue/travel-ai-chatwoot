"""Offline consultation checks, including variants of the original ad and human replies."""
from copy import deepcopy

import pytest
from app.reception_v3 import consultation as c, runtime


ALI = 'tibet_ali_15d'
QUESTION = '謝謝你給這麼好的一個文化的詳細解說\n請問你們的天數轉山的天數\n\n還有可團出日期'
AD = '6~9月「阿里轉山+北中線15日」'


def turn(q=QUESTION, ad=AD):
    dates = [{'date': f'2027-{m:02}-10'} for m in range(5, 11)]
    spec = dict(name='阿里15天', aliases=[], ali_supplement=True,
                seasonal_pricing=dict(schedule_mode='fixed_dates', departures=dates))
    m = [dict(id='t', direction='incoming', content=ad),
         dict(id='s', direction='outgoing', content='您提到6到9月', status='read'),
         dict(id='q', direction='incoming', content=q)]
    return dict(event='customer_message', messages=m, now='2026-12-25T04:13:00+00:00', buffered_questions=m[-1:],
                skills={'routes': {ALI: spec}}, route_variant=ALI, state={'completed_introductions':[ALI]},
                profile=dict(candidate_departure_window='6~9月'),
                route_understanding=dict(has_question=True, answer_topics=['departure','itinerary'],
                                         intent='inquire', discussed_routes=[ALI]))


def error(x, text, **changes):
    d = runtime.Decision(messages=[dict(text=text)]).model_dump()
    d.update(changes)
    return c._ali_answer_error(d, c.verified_date_context(x))


@pytest.mark.parametrize('q', [QUESTION, '精華轉山是幾天？',
                               '轉山要幾天？', '請問轉山天數', '转山多少天？', '几天转山', '轉山多久'])
def test_duration(q):
    x = turn(q)
    assert c.ali_kora_detail(q) == 'duration'
    assert '第7、8天' in c.answer_scope(x)
    assert '52公里' not in c.ali_advice(x)
    assert error(x, '第一天13～14公里、4小時。第二天約11公里、5小時。')
    assert not error(x, '全程15天，第7、8天兩天精華轉山。2027年5～10月，每月10號出發。')


@pytest.mark.parametrize('q', ['轉山怎麼走', '轉山圖', '有轉山的圖嗎？', '精華轉山每天走幾公里？',
                               '轉山海拔？', '轉山只走兩天夠嗎？', '轉山兩天怎麼可能走完？', '傳統轉山幾天？',
                               '转山几天，有难度吗？', '轉山兩天幾個小時', '轉山幾天？高山症呢？'])
def test_detail(q):
    x = turn(q)
    assert c.ali_kora_detail(q) == 'route'
    assert '52公里' in c.ali_advice(x)
    assert not error(x, '兩天精華轉山，每天走4～5小時，傳統一圈約52公里。')


@pytest.mark.parametrize('q', [AD, '我想去阿里', '不要轉山', '可以不轉山嗎？', '轉山價格多少', '去西藏幾天', '轉山住宿照片'])
def test_unrelated(q):
    assert not c.ali_kora_detail(q)


@pytest.mark.parametrize('ad', [AD, '6～9月【阿里大環線+轉山15日】', '6-9月【阿里大环线+转山15天】'])
def test_no_ad_memory(ad):
    x = turn(ad=ad)
    x['messages'].insert(1, dict(id='p', private=True, direction='incoming', content='6～9月'))
    before = deepcopy(x)
    view = c.verified_date_context(x)
    assert view['product_title_message_ids'] == ['t']
    assert 'candidate_departure_window' not in view['profile']
    assert x == before
    assert error(x, '您之前提到的6～9月，請問想去幾月？')
    assert error(x, '收到聯絡資訊。阿里15天（6～9月出發）的資料我這邊記下來了。')
    assert error(x, '好', profile={'candidate_departure_window':'06月～09月'})
    assert not error(x, '收到您的LINE。6～9月每月10號出發。')
    assert not error(x, '6～9月每月10號出發。', profile={'departure_window':'7月'})


@pytest.mark.parametrize('q', ['我就是想6～9月去。','我六到九月可以出發','我想6月至9月','06-09月出團有嗎？'])
def test_confirmed_span(q):
    x = c.verified_date_context(turn(q))
    assert x['profile']['candidate_departure_window'] == '6~9月'
    assert not x.get('unconfirmed_ali_months')


def test_preserve_other_confirmed_facts():
    x = turn('我想七月')
    x['profile'].update(candidate_departure_window='7月',departure_date_start='2027-07-01',
                        departure_window='7月', contact_status='received')
    assert c.verified_date_context(x)['profile'] == x['profile']
    x['messages'] = x['messages'][1:]
    assert c.verified_date_context(x) is x


@pytest.mark.parametrize('q', ['請列出每一團日期', '5/10、6/10、7/10 這三團都能去嗎？', '比較團期',
                               '團期分別是哪幾天？', '6月10號出發嗎？', '請給我具體日期', '要看每團價錢'])
def test_date_list_requested(q):
    x = turn(q)
    assert '合併寫成' not in c.answer_scope(x)
    assert not error(x, '5/10、6/10、7/10')


def test_dates_follow_catalog():
    x = turn()
    assert '2027年5～10月，每月10號' in c.answer_scope(x)
    assert error(x, '5/10、6/10、7/10、8/10、9/10、10/10')
    dates = x['skills']['routes'][ALI]['seasonal_pricing']['departures']
    for d in dates:
        d['date'] = d['date'][:-2] + '12'
    assert '每月12號' in c.answer_scope(x)
    assert error(x, '5/12、6/12、7/12、8/12')
    dates.pop(2)
    assert '合併寫成' not in c.answer_scope(x)
    assert not error(x, '5/12、6/12、8/12')
    dates.append({'date':'TBD'})
    assert '合併寫成' not in c.answer_scope(x)


def test_other_product_and_pending_timer():
    x = turn()
    x['route_understanding']['selected_route'] = 'harbin'
    assert not c.answer_scope(x)
    assert not error(x, '5/10、6/10、7/10')
    x['event'] = 'interaction_due'
    assert not c.answer_scope(x)


@pytest.mark.parametrize('status,private,repeat', [('sent', False, True), ('draft', False, False),
                                                    ('failed', False, False), ('read', True, False)])
def test_question_history(status, private, repeat):
    x = turn()
    x['messages'][1].update(content='請問您想幾月出發呢？', status=status, private=private)
    assert bool(error(x, '每月10號出發，您想哪個月出發呢？')) == repeat
    assert not error(x, '全程15天，轉山兩天。2027年5～10月，每月10號出發。')


@pytest.mark.parametrize('question', ['七月幾號出團？', '2028年何時出團？', '6月什麼時候出團？'])
def test_do_not_offer_general_calendar(question):
    assert '合併寫成' not in c.answer_scope(turn(question))
