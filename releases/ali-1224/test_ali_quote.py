"""Offline tests of the assembled worker. Prices are isolated fixture values."""
from copy import deepcopy
import pytest

from app.reception_v3 import runtime as r, consultation
from app.reception_v3.seasonal_quotes import departure_quote

ALI = 'tibet_ali_15d'
OTHER = 'tibet_overview_10d'
BUTTON = '6~9月「阿里轉山+北中線15日」'


def fixture():
    dates, scripts = [], []
    for month in range(5, 11):
        key = f'price_{month:02}'
        price = 24800 if month < 7 else 26800
        dates.append(dict(script_id=key, date=f'2027-{month:02}-10', price_cny=price,
                          minimum_party_size=4 if month == 5 else 1, single_supplement_cny=5100))
        scripts.append(dict(id=key, status='active', answer_text=(
            f'【阿里15天】\n出發日：2027/{month}/10\n4–6人精緻小團：人民幣¥{price:,}/人（轉山當晚為多人房）'
            '\n包含：導遊、轉山接駁車、酒店早餐\n不含：機票、午晚餐、小費、轉山馬匹與背夫、單人房差及個人花費')))
    product = dict(name='阿里15天', scripts=scripts, seasonal_pricing=dict(
        departures=dates, schedule_mode='fixed_dates', years=[2027], minimum_notice_days=30))
    return dict(event='customer_message', route_variant=ALI, skills={'routes': {ALI:product,OTHER:{}}},
                now='2026-12-21T23:14:55+08:00', profile={}, messages=[],
                route_understanding={'answer_topics':['price']})


def quote(x, ids, begin=None, end=None, **opts):
    decision = r.Decision(messages=[dict(script_id=ids) if isinstance(ids, str) else dict(quote_options=ids)]).model_dump()
    checked = {} if begin is None else check(x,begin,end or begin,**opts)
    r._ali_resolve_quotes(decision, x, checked)
    part, = decision['messages']
    assert part['is_trip_quote'] and part['route'] == ALI and not part['quote_options'] and not part['script_id']
    text = part['text']
    assert text.count('包含：') == text.count('不含：') == 1
    assert '轉山兩段接駁車' in text and '單人房差' in text
    return text


def check(x, start, end, group_type='shared', count=2):
    checked = {}
    for m in range(start,end+1):
        date = f'2027-{m:02}-10'
        result = departure_quote(x['skills'], ALI, date, date, x['now'], party_size=count, group_type=group_type)
        r._ali_collect(checked, dict(route=ALI, start=date, end=date, result=result, group_type=group_type))
    return checked


def test_2338_no_month_after_ad():
    x = fixture()
    x['messages'] = [dict(id='a',direction='incoming',content=BUTTON),dict(id='b',direction='incoming',content='費用多少呢')]
    x['profile'] = {'_route_dialogue':{'travel_time':{'start':'2027-06','end':'2027-09','evidence':[{'message_id':'a'}]}},
                    '_consultation_needs':{'departure':{'message_id':'a','status':'known'}}}
    y = consultation.verified_date_context(x)
    original = deepcopy(y)
    assert not y['profile']['_route_dialogue']['travel_time']['start']
    assert 'departure' not in y['profile']['_consultation_needs']
    text = quote(y,'price_ali_from')
    assert '6～9月，每月10號' in text and '24,800起／人' in text and '26,800' not in text
    with pytest.raises(ValueError):
        quote(y,'price_06',6)
    assert '起／人' in quote(y,'price_ali_from',6) and original == y
    # A price inquiry can be the evidence of an open travel-time task with no actual month.
    y['route_understanding']['travel_time']={'start':'','end':'','evidence':[{'message_id':'b','quote':'費用多少呢'}]}
    with pytest.raises(ValueError):
        quote(y,'price_06',6)
    assert '起／人' in quote(y,'price_ali_from',6)
    y['messages'].append(dict(id='c',direction='incoming',content='7月'))
    assert '26,800' in quote(y,'price_07',7)


@pytest.mark.parametrize('month', [6,7,8,9])
def test_monthly(month):
    text = quote(fixture(),f'price_{month:02}',month)
    assert f'{month}月' in text and '/10' not in text and '10日' not in text and '起／人' not in text
    assert ('24,800' if month==6 else '26,800') in text


def test_same_amount_is_not_the_same_month():
    with pytest.raises(ValueError):
        quote(fixture(),'price_08',7)


def test_comparison():
    text = quote(fixture(),['price_09','price_06','price_07','price_08'],6,9)
    assert text.count('24,800') == 1 and text.count('26,800') == 3
    assert text.index('6月') < text.index('7月') and '10日' not in text


@pytest.mark.parametrize('ids',['price_07',['price_06','price_07']])
def test_cross_route_requires_real_checks(ids):
    x = fixture()
    x['route_variant'] = OTHER
    with pytest.raises(ValueError):
        quote(x,ids)
    assert '26,800' in quote(x,ids,6,7)


def test_ask_date_not_authorized():
    x=fixture()
    check_result=departure_quote(x['skills'],ALI,'2027-06-01','2027-09-30',x['now'])
    assert check_result['status']=='ask_date'
    d=r.Decision(messages=[dict(quote_options=['price_06','price_07'])]).model_dump()
    with pytest.raises(ValueError):
        r._ali_resolve_quotes(d,x,{'range':{'result':check_result}})


@pytest.mark.parametrize('profile',[{'group_type':'private'},{'party_size':7},{'departure_window':'2027年7月'},
                                   {'departure_date_start':'2027-07-01'}, {'guest_segment':'custom'}])
def test_floor_ineligible(profile):
    x=fixture()
    x['profile']=profile
    with pytest.raises(ValueError):
        quote(x,'price_ali_from')


@pytest.mark.parametrize('extra',[dict(count=3),dict(count=7),dict(group_type='private',count=4)])
def test_may_restrictions(extra):
    with pytest.raises(ValueError):
        quote(fixture(),'price_05',5,**extra)


def test_approved_may_october():
    assert '5月10日' in quote(fixture(),'price_05',5,count=4)
    assert '10月10日' in quote(fixture(),'price_10',10)


@pytest.mark.parametrize('change', ['price','disabled','fee','date'])
def test_no_stale_fees(change):
    x=fixture()
    s=x['skills']['routes'][ALI]['scripts'][1]
    if change=='disabled':
        s['status']='disabled'
    else:
        s['answer_text']=s['answer_text'].replace(dict(price='24,800',fee='不含：',date='2027/6/10')[change], 'XXX')
    with pytest.raises(ValueError):
        quote(x,'price_ali_from')


def test_cutoffs():
    x=fixture()
    x['now']='2027-06-01T00:00:00+08:00'
    text=quote(x,'price_ali_from')
    assert '7～9月' in text and '26,800起' in text
    x['now']='2027-09-25T00:00:00+08:00'
    with pytest.raises(ValueError):
        quote(x,'price_ali_from')


@pytest.mark.parametrize('m',[dict(text='¥24,800/人'),dict(text='24800起'),dict(text='¥25,500 /人'),
                              dict(script_id='price_06',text='自行組合的價格'),dict(text='價錢另計',is_trip_quote=True)])
def test_no_freeform_quote(m):
    with pytest.raises(ValueError):
        r._ali_resolve_quotes(r.Decision(messages=[m]).model_dump(),fixture(),{})


@pytest.mark.parametrize('key',['departure_window','departure_date_start','departure_date_end'])
def test_no_bad_date_shape(key):
    with pytest.raises(ValueError):
        r._ali_resolve_quotes(r.Decision(profile={key:{'start':'2027-07'}}).model_dump(),fixture(),{})


@pytest.mark.parametrize('text',['單房差為人民幣6,000元','有包含接駁車','機票需要另外購買','7月10號可以出發'])
def test_separate_answers(text):
    d=r.Decision(messages=[dict(text=text)]).model_dump()
    initial=deepcopy(d)
    r._ali_resolve_quotes(d,fixture(),{})
    assert d==initial


def test_specific_dates_only_on_request():
    x=fixture()
    d=r.Decision(messages=[dict(text='7/10出發'), dict(script_id='price_07')]).model_dump()
    with pytest.raises(ValueError):
        r._ali_resolve_quotes(deepcopy(d),x,check(x,7,7))
    x['route_understanding']['answer_topics'].append('departure')
    r._ali_resolve_quotes(d,x,check(x,7,7))
    assert '7/10' in d['messages'][0]['text']


def test_non_ali_unaffected():
    x=fixture()
    x['route_variant']=OTHER
    d=r.Decision(messages=[dict(text='¥20,000',is_trip_quote=True)]).model_dump()
    saved=deepcopy(d)
    assert not r._ali_pricing_hint(x,{})
    r._ali_resolve_quotes(d,x,{})
    assert d==saved


@pytest.mark.parametrize('line',['這條是2027年5月到10月，每月10號出發。','5～10月出發','6/10、7/10可選。'])
def test_card_does_not_add_unrelated_dates(line):
    x=fixture()
    d=r.Decision(messages=[dict(script_id='price_ali_from'),dict(text=line)]).model_dump()
    with pytest.raises(ValueError):
        r._ali_resolve_quotes(deepcopy(d),x,{})
    x['route_understanding']['answer_topics'].append('departure')
    r._ali_resolve_quotes(d,x,{})
    assert d['messages'][-1]['text']==line


@pytest.mark.parametrize('customer,asked,ask',[('費用多少呢',False,True),('費用多少呢',True,False),
                                              ('我只想知道費用',False,False),('費用多少？不用問我月份。',False,False)])
def test_floor_prompt(customer,asked,ask):
    x=fixture()
    x['buffered_questions']=[dict(content=customer)]
    if asked:
        x['messages']=[dict(direction='outgoing',status='delivered',question_topic='departure')]
    assert ('哪個月份' in quote(x,'price_ali_from')) == ask
