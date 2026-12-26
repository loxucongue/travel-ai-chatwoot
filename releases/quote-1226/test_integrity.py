"""Adversarial and interruptible 1.0 price delivery. No live credentials or sends."""
from copy import deepcopy
from types import SimpleNamespace
import pytest

from test_preserve import (OVERVIEW, ESSENCE, catalog, offline, scenario, service, ti,
                           runtime, one, simulate)
from app.reception_v3 import consultation as c
from app.reception_v3.seasonal_quotes import departure_quote

DAY = '2027-09-07'
ASK = '我要先算出價格，才能讓大家報名'
LEAD = '以下是每人優惠價，方便您們算預算：'


def request(catalog, count=None):
    x = scenario(catalog, OVERVIEW, ASK, size=count, group='undecided', period=(DAY, DAY))
    check = dict(start=DAY, end=DAY, route=OVERVIEW, group_type='undecided', party_size=count)
    check['result'] = departure_quote(catalog, OVERVIEW, DAY, DAY, x['now'], party_size=count,
                                      group_type='undecided', traveler_profile=x['profile'])
    assert check['result']['status'] == 'quoted'
    return x, {OVERVIEW: check}


def reply(*messages):
    return runtime.Decision(action='reply', route_variant=OVERVIEW, messages=list(messages)).model_dump()


def test_missing_price_is_recovered_only_from_verified_tiers(catalog):
    x, checks = request(catalog)
    d = reply(dict(text=LEAD))
    log = {}
    assert not c.fare_contract(x, d, checks, log)
    assert log['fare_recovery'] == 'verified_size_options'
    offer = d['messages'][1]
    assert len(offer['quote_options']) == 6 and offer['quote_options'][-1] == 'price_group_12880_private_6'
    assert not d['profile'].get('party_size')
    assert c.fare_contract(x, reply(dict(text=LEAD)), {}, {})
    checks[OVERVIEW]['result']['status'] = 'holiday'
    assert c.fare_contract(x, reply(dict(text=LEAD)), checks, {})


@pytest.mark.parametrize('bad',[
    dict(text='4位拼團12,480元，6位獨團12,680元'),
    dict(text='6位獨立成團每人12,880元'),
    dict(text='6位獨團每人10,080元'),
    dict(script_id='price_group_12880_shared_4'),
    dict(quote_options=['price_group_12880_shared_4','price_group_10480_private_6']),
    dict(quote_options=['price_reference']),
    dict(quote_options=['price_group_12880_private_6'],text='6位拼團優惠價：人民幣¥ 12,880／人'),
    dict(text='六人獨團每人人民幣12,880元'),
    dict(text='好的，這份行程有去珠峰。'),
])
def test_six_person_rates_must_match_current_options(catalog, bad):
    x, checks = request(catalog, 6)
    assert c.fare_contract(x, reply(bad), checks, {})
    assert not c.fare_contract(x, reply(dict(script_id='price_group_12880_private_6')), checks, {})


@pytest.mark.parametrize('status',['cancelled','failed','draft','submitted','read','sent','delivered','simulated_delivered'])
def test_receipt_not_a_draft_or_prior_plan(catalog, status):
    x,_ = request(catalog)
    row=ti._row(x, None)
    req=dict(route=OVERVIEW, request_id='ask')
    parts=[dict(content='我先說明住宿安排。'),dict(content='每人 CNY 12,880', fare_route=OVERVIEW)]
    state=service.state(row)
    run=SimpleNamespace(input_snapshot=x,trace={'logs':[dict(status='completed',fare_request=req)]})
    service._fare_state(state,row,run,reply(),parts)
    service.append_plan(row,state,parts,'reply',2,99)
    service.save(row,state)
    first,amount=row.messages[-2:]
    service.complete_delivery(row,first['id'],'submitted')
    assert service.state(row)['pending_fare']==req
    assert not service.state(row).get('post_quote_pending')
    assert not c.delivered_fare(row.messages,OVERVIEW)
    for field in ('fare_request_id','fare_route'):
        service._fare_receipt(state,row,{**amount,field:'other'},'submitted')
        assert state['pending_fare']==req
    service.complete_delivery(row,amount['id'],status)
    assert bool(service.state(row).get('pending_fare')) == (status not in c.DELIVERED)
    assert c.delivered_fare(row.messages,OVERVIEW) == (status in c.DELIVERED)
    assert not c.delivered_fare(row.messages,ESSENCE)
    service.control(row,'stop')
    assert not service.state(row).get('pending_fare')


def test_merged_preference_and_gratitude_preserve_request(catalog):
    x,_=request(catalog)
    owed=dict(route=OVERVIEW,request_id='ask')
    x['state']['pending_fare']=owed
    x['route_understanding'].update(has_question=False,answer_topics=[],intent='other',
                                    discussed_routes=[OVERVIEW, ESSENCE])
    for n,content in enumerate(['要上珠峰','感謝']):
        x['messages'].append(dict(id=str(n),direction='incoming',content=content))
    assert c.outstanding_fare(x)==owed and c.fare_focus(x)
    assert c.fare_contract(x,reply(dict(text='有上珠峰。'),dict(text='請留LINE',purpose='contact_invitation')),{}, {})
    assert c.fare_contract(x,reply(dict(text='跟上面給您的優惠價一樣。')),{}, {})
    log={}
    assert not c.fare_contract(x,reply(dict(text='請問您預計幾位參加呢？',question_topic='party')),{},log)
    assert log['fare_request']==owed
    for key in ('handoff','opt_out','human_followup'):
        muted=deepcopy(x)
        muted['state'][key]=True
        assert not c.fare_focus(muted)
    x['messages'].append(dict(id='3',direction='incoming',content='我先不看價格，想先知道住宿'))
    assert not c.fare_focus(x)
    assert not c.fare_contract(x,reply(dict(text='珠峰當晚住絨布旅館。')),{}, {})
    x['messages'].pop()
    x['route_understanding']['selected_route']=ESSENCE
    assert not c.fare_focus(x)
    assert c.fare_route(x,dict(route_choice='recommend',route_variant=OVERVIEW,profile=dict(discussion_route=ESSENCE)))==ESSENCE


@pytest.mark.parametrize('item',['機票','單房差','小費','背夫','升級'])
def test_extras_do_not_create_or_close_a_group_fare(catalog,item):
    x,checks=request(catalog)
    x['messages'][-1]['content']=item+'多少錢？'
    for msg in ['您想幾月出發？',item+'要另付，請問您預計幾月出發呢？']:
        log={}
        assert not c.fare_contract(x,reply(dict(text=msg)),checks,log)
        assert not log.get('fare_request')


def test_lead_and_price_stay_in_the_same_delivery_unit():
    marker=dict(content=LEAD,fare_lead_route=OVERVIEW)
    pic=dict(content='',asset_key='map')
    price=dict(content='人民幣12,880元／人',fare_route=OVERVIEW,post_quote_minutes=5)
    parts=service._fare_parts([marker,pic,price])
    assert parts[0]==pic and len(parts)==2
    assert LEAD in parts[1]['content'] and c.fare_amounts(parts[1]['content'])=={12880}
    assert parts[1]['post_quote_minutes']==5


def test_unlabelled_price_does_not_stay_pending(catalog):
    x=scenario(catalog,OVERVIEW,'每人多少？',size=None)
    _,_,receipt=simulate(runtime,x,one(text='每人 CNY 12,880'))
    assert not receipt['pending_fare'] and receipt['contents']==['每人 CNY 12,880']


def test_changed_route_and_recommended_route_never_share_a_receipt(catalog):
    x,_=request(catalog)
    row=ti._row(x, None)
    state=dict(pending_fare=dict(route=ESSENCE,request_id='old'))
    log=dict(fare_request=dict(route=OVERVIEW,request_id='ask'),status='completed',fare_offer_route=OVERVIEW)
    parts=[dict(content='人民幣9,480元',_possible_fare_route=ESSENCE),
           dict(content='每人 CNY 12,880',_possible_fare_route=OVERVIEW)]
    run=SimpleNamespace(input_snapshot=x,trace={'logs':[log]})
    service._fare_state(state,row,run,reply(),parts)
    assert not parts[0].get('fare_route') and parts[1]['fare_route']==OVERVIEW
    assert all('_possible_fare_route' not in p for p in parts)
    assert state['pending_fare']==log['fare_request']


def test_recheck_recommendation_without_trusting_old_amount(catalog):
    x,checks=request(catalog)
    prior=checks[OVERVIEW]
    prior['result']['price_cny']=10480
    x['profile']['_offered_departure_check']=prior
    x['route_understanding']['travel_time']={}
    assert c.fare_contract(x,reply(dict(script_id='price_group_10480_private_6')),{}, {})
    assert not c.fare_contract(x,reply(dict(script_id='price_group_12880_private_6')),{}, {})


def test_prepared_multi_date_comparisons_keep_their_scope(catalog):
    x,_=request(catalog)
    keys=['price_group_10480_private_6','price_group_12880_shared_4']
    prepared=dict(route=OVERVIEW,periods=[dict(options=[dict(quote_script_id=k)]) for k in keys])
    d=reply(*(dict(script_id=k) for k in keys))
    assert not c.fare_contract(x,d,{}, {},prepared)
    prepared['periods'].pop()
    assert c.fare_contract(x,d,{}, {},prepared)
