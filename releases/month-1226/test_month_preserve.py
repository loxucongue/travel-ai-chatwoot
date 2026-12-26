"""Monthly post-quote regression with the actual 1.0 catalog and a disconnected transport."""
from copy import deepcopy
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SOURCE = ROOT / 'tmp/quote-1226/candidate/backend/app'
BACKEND = Path(os.environ.get('ALI_TEST_BACKEND', ROOT/'tmp/month-1226/candidate/backend')).resolve()
sys.path.insert(0, str(BACKEND))
os.environ.update(ALI_TEST_BACKEND=str(BACKEND), APP_PROFILE='evaluation', DATABASE_URL='sqlite://', OUTBOUND_MODE='disabled',
                  CHATWOOT_WRITE_ENABLED='false', LIVE_SOP_ENABLED='false', RELAY_BASE_URL='', RELAY_API_TOKEN='')

spec = importlib.util.spec_from_file_location('quote_preserved_for_month', HERE.parent/'quote-1226/test_preserve.py')
q = importlib.util.module_from_spec(spec)
spec.loader.exec_module(q)

from app.reception_v3 import material_rules, route_understanding, runtime, service

ESSENCE, LINZHI, OVERVIEW = q.ESSENCE, q.LINZHI, q.OVERVIEW
SUMMER = [(ESSENCE, 'price_summer', 9480), (LINZHI, 'price_summer', 9580),
          (OVERVIEW, 'price_group_12280_shared_2', 12280)]


@pytest.fixture(scope='module')
def catalog():
    return json.loads((ROOT / 'tmp/dialogue-1223/skills-only.json').read_bytes())


@pytest.fixture(scope='module')
def old():
    assert Path(runtime.__file__).resolve().parents[1] == BACKEND/'app'
    assert Path(service.__file__).resolve().parents[1] == BACKEND/'app'
    for path, digest in json.loads((HERE.parent/'quote-1226/manifest.json').read_bytes()).items():
        assert sha256((SOURCE/path).read_bytes()).hexdigest() == digest
    return q.baseline.load_baseline(SOURCE)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail('Network access in offline quote test')
    monkeypatch.setattr(socket.socket, 'connect', deny)
    monkeypatch.setattr(httpx.Client, 'send', deny)
    monkeypatch.setattr(httpx.AsyncClient, 'send', deny)


def unchanged(old, x, answer, query=None):
    original = q.simulate(old, x, answer, query)
    candidate = q.simulate(runtime, x, answer, query)
    assert original[0] == candidate[0], 'prompt, tool or history changed'
    assert original[1] == candidate[1], 'quote evidence changed'
    assert original[2] == candidate[2], 'sent content, timing, receipt or handoff changed'
    return candidate[1:]


@pytest.mark.parametrize('route,day,size,group,script,amount', q.SEASONAL)
@pytest.mark.parametrize('calendar_only', [False, True])
def test_calendar_and_exact_day_quotes_unchanged(old, catalog, route, day, size, group, script, amount, calendar_only):
    customer = f'{day}有團嗎？' if calendar_only else f'我們{size}位，{day}每人多少錢？'
    x = q.scenario(catalog, route, customer, 'departure' if calendar_only else 'price',
                   size, group, (day,day))
    query = dict(route=route, start=day, end=day, party_size=size, group_type=group)
    offer = q.one(text=f'{day}有公布出發日，名額另確認喔。') if calendar_only else q.one(script_id=script)
    result, sent = unchanged(old, x, offer, query)
    assert result['status'] == 'quoted' and result['price_cny'] == amount
    assert sent['advisor'] == (group == 'private') and not sent['handoff']
    assert (f'{amount:,}' in '\n'.join(sent['contents'])) == (not calendar_only)
    assert any(sent['timers']) == (not calendar_only)


@pytest.mark.parametrize('route,question,offer', [
    ('peach_11d_2027','五月或六月比較理想。',q.one(script_id='price_shared_2')),
    ('peach_9d_2027','我想五月看桃花。',q.one(script_id='price_shared_2')),
    (q.BEIJING,'六月我最方便，想看北京5日。',q.one(script_id='price_low_2_3')),
    (q.YUNNAN,'六月想去雲南。',q.one(text='六月目前參考團費人民幣7,580元／人，實際按日期確認。', is_trip_quote=True)),
    (q.HARBIN,'我想六月出發。',q.one(text='團費為人民幣9,880元／人',is_trip_quote=True)),
])
def test_other_routes_never_gain_tibet_scenery(old, catalog, route, question, offer):
    x = q.scenario(catalog, route, question, period=('2027-06','2027-06'))
    _, sent = unchanged(old,x,offer)
    assert sent['handoff'] == (route == q.HARBIN)


@pytest.mark.parametrize('route,day,status,answer', [
    (OVERVIEW,'2027-09-28','holiday','碰上長假，您們的日期有彈性嗎？'),
    (q.WINTER,'2027-01-14','ask_document','這次會使用哪種證件入藏呢？'),
    (q.WINTER,'2027-12-25','unavailable','那個日期目前沒有公布團期。'),
    (q.ALI,'2027-06-09','unavailable','當天沒公布團期，可以調整到隔天嗎？'),
    (LINZHI,'2027-06-06','ask_date','那天沒有拼團，週二出發方便嗎？'),
])
def test_calendar_exceptions(old, catalog, route, day, status, answer):
    x = q.scenario(catalog, route, f'{day}有團嗎？', 'departure', period=(day,day))
    query = dict(route=route,start=day,end=day,party_size=2,group_type='shared')
    result, sent = unchanged(old, x, q.one(text=answer), query)
    assert result['status'] == status and sent['contents'] == [answer]
    assert not any(sent['timers']) and not sent['handoff']


def context(catalog, route, text='六月比較理想。', months=('2027-06','2027-06')):
    x = q.scenario(catalog, route, text, period=months)
    x['route_understanding'].update(has_question=False,answer_topics=[])
    x['route_understanding']['travel_time']['task']='none'
    x['messages'][:0] = [
        dict(id='price',direction='incoming',content='可以提供團費嗎？'),
        dict(id='month',direction='outgoing',status='submitted',content='請問您大概想哪個月出發呢？',
             question_topic='departure')]
    return x


def deliver(module, x, script, window, *, extra=None, invitation=False, trace=True, interrupt=False):
    """Regenerate evidence with the real tool and simulate delivery of a verified price reference."""
    from app.reception_v3 import seasonal_quotes
    worker = service if module is runtime else module.service
    snap = deepcopy(x)
    when = snap.pop('route_understanding')
    if invitation:
        snap['messages'].insert(0,dict(id='invited',direction='outgoing',status='read',
                                       contact_invitation=True,content='可以留聯絡方式嗎？'))
    route = snap['route_variant']
    data = route_understanding.task(snap)
    verified = route_understanding.validate(when, data)
    logs = [dict(node='route_understanding',status='completed',interpretation=verified,
                 customer_message_ids=data['current_message_ids'])] if trace else []
    check = dict(route=route,start=window[0],end=window[1],party_size=2,group_type='shared')
    result = seasonal_quotes.departure_quote(snap['skills'],route,*window,snap['now'],
             party_size=2,group_type='shared',traveler_profile=snap['profile'])
    assert result['status']=='quoted', result['status']
    assert (result.get('quote_script_id') or result['script_id'])==script
    logs.append(dict(node='reception_v3',status='completed',fare_request=dict(route=route,request_id='ask'),
                     fare_offer_route=route))
    messages=[dict(script_id=script,include_itinerary=False)]
    if extra:
        messages.append(extra)
    d = dict(action='reply',route_variant=route,messages=messages,profile={'_departure_check':dict(check,result=result)})
    row = q.ti._row(snap,None)
    site = SimpleNamespace(get=lambda *_: SimpleNamespace(chatwoot_inbox_id=151638))
    with q.baseline.imports(module), patch.object(worker,'candidate_materials',return_value=[]), \
            patch.object(worker,'tenant_for_session',return_value=1), \
            patch.object(material_rules,'conversation_labels',return_value=[]):
        q.ti._run(worker,row,snap['skills'],d,db=site,snapshot=snap,trace={'logs':logs})
        assert worker.state(row)['pending_fare']['request_id']=='ask'
        q.ti._deliver(worker,row,limit=1)
        assert not worker.state(row).get('pending_fare')
        if interrupt:
            worker.add_message(site,row,'等一下，想改別的月份。','changed')
            return row,row.messages[len(snap['messages']):]
        q.ti._deliver(worker,row)
    sent = row.messages[len(snap['messages']):]
    assert all(m['status']=='simulated_delivered' for m in sent)
    assert row.controls['route_variant']==route and not worker.state(row).get('handoff')
    return row,sent


def original_fields(batch):
    fields = ('content','content_type','fare_route','post_quote_minutes','asset_key',
              'status','question_topic','contact_invitation','interaction_touch')
    return [{k:m.get(k) for k in fields} for m in batch]


def parity(old,x,script,window,**kwargs):
    old_row, before = deliver(old,x,script,window,**kwargs)
    row, after = deliver(runtime,x,script,window,**kwargs)
    state, prior = service.state(row), old.service.state(old_row)
    normal = [m for m in after if not m.get('month_highlight')]
    assert original_fields(before)==original_fields(normal)
    assert normal[0]['confirmed_at']==before[0]['confirmed_at']
    for key in ('next_check_minutes','route_checkpoint','appointment_pending','pending_fare'):
        assert state.get(key)==prior.get(key), key
    if prior.get('post_quote_pending'):
        # A question may follow the new bubble. In both versions, the five-minute
        # interval starts at the last original message, not at the highlight.
        for snap, batch in ((prior,before),(state,normal)):
            assert snap['post_quote_pending']['due_at']==snap['next_check_at']==service.later(batch[-1]['confirmed_at'],300)
        assert state['post_quote_pending']['quote_ids']==[m['id'] for m in normal if m.get('post_quote_minutes')]
    else:
        assert not state.get('post_quote_pending')
        assert state.get('next_check_at')==prior.get('next_check_at')
    if prior.get('interaction_pending'):
        clock=state['interaction_pending']
        assert clock['anchor_id']==after[-1]['id'] and clock['round_id']=='ask'
        assert clock['due_at']==service.later(after[-1]['confirmed_at'],900)
    else:
        assert not state.get('interaction_pending')
    return row,after


@pytest.mark.parametrize('route,script,amount', SUMMER)
@pytest.mark.parametrize('text,months,window', [
    ('六月比較理想。', ('2027-06','2027-06'), ('2027-06-01','2027-06-30')),
    ('五月或六月比較理想。', ('2027-05','2027-06'), ('2027-05-06','2027-06-30')),
])
def test_verified_preference_and_two_original_clocks(old,catalog,route,script,amount,text,months,window):
    x=context(catalog,route,text,months)
    row,sent=parity(old,x,script,window)
    quote,tip=sent
    assert f'{amount:,}' in quote['content']
    assert tip['month_highlight'] and not tip.get('fare_route') and not tip.get('post_quote_minutes')
    assert tip['month_highlight']['route']==route and tip['month_highlight']['round_id']=='ask'
    assert tip['month_highlight']['months']==([5,6] if '五月' in text else [6])
    assert '拉薩' in tip['content'] and '綠意' in tip['content']
    assert not tip.get('contact_invitation') and not tip.get('interaction_touch')
    assert '？' not in tip['content'] and '?' not in tip['content'] and len(tip['content'])<=100
    assert not any(w in tip['content'] for w in ('含氧量','保證','保证','LINE','WhatsApp','小費','優惠價','¥','人民幣'))
    state=service.state(row)
    assert state['post_quote_pending']['due_at']==service.later(quote['confirmed_at'],300)
    assert service.date(state['interaction_pending']['due_at'])==service.date(service.later(tip['confirmed_at'],900))


@pytest.mark.parametrize('text', [
    '我還沒決定月份。',
    '費用多少？',
    '只要報價，不用介紹。',
    '六月比較理想，請只給價格。',
    '六月可以嗎？不用推薦景點。',
    '六月不方便。',
    '六月沒辦法。',
    '六月沒空。',
    '六月不行。',
    '先不要再聯絡。',
    '6月【上珠峰「4-6人的西藏拉薩+珠峰8日」】',
])
def test_tool_dates_do_not_create_a_preference(old,catalog,text):
    x=context(catalog,ESSENCE,text)
    _,sent=parity(old,x,'price_summer',('2027-06-01','2027-06-30'))
    assert len(sent)==1 and not sent[0].get('month_highlight')


@pytest.mark.parametrize('case',['absent','no_evidence','prior_turn','different_period','date','advertisement'])
def test_no_new_month_evidence(old,catalog,case):
    x=context(catalog,ESSENCE)
    travel=x['route_understanding']['travel_time']
    if case=='no_evidence':
        travel['evidence']=[]
    elif case=='prior_turn':
        x['messages'].insert(0,dict(id='stale',direction='incoming',content='六月比較理想。'))
        travel['evidence']=[dict(message_id='stale',quote='六月比較理想。')]
        x['messages'][-1]['content']='好，兩人。'
        x['route_understanding']['evidence']=[dict(message_id='ask',quote='好，兩人。')]
    elif case=='different_period':
        travel.update(start='2027-09',end='2027-09')
    elif case=='date':
        x=context(catalog,ESSENCE,'我只想看6月10日的價格。',('2027-06-10','2027-06-10'))
    elif case=='advertisement':
        x=context(catalog,ESSENCE,'6月 上珠峰「4-6人的西藏拉薩+珠峰8日」')
        x['product_title_message_ids']=['ask']
    _,sent=parity(old,x,'price_summer',('2027-06-01','2027-06-30'),trace=case!='absent')
    assert len(sent)==1 and not sent[0].get('month_highlight')


@pytest.mark.parametrize('text,topic',[
    ('六月多少錢？','price'),
    ('請問六月的團費？','price'),
    ('六月有哪幾個團期？','departure'),
    ('六月哪幾天出發？','departure'),
])
def test_price_or_departure_lookup_does_not_imply_preference(old,catalog,text,topic):
    x=context(catalog,ESSENCE,text)
    x['route_understanding'].update(has_question=True,answer_topics=[topic])
    x['route_understanding']['travel_time']['task']='check_departures'
    _,sent=parity(old,x,'price_summer',('2027-06-01','2027-06-30'))
    assert len(sent)==1 and not sent[0].get('month_highlight')


@pytest.mark.parametrize('text,expected',[
    ('五月或六月比較理想。',True),
    ('七、八月比較理想。',False),
    ('目前還沒想好。',False),
])
def test_missing_normalized_date_needs_matching_customer_words_and_tool(old,catalog,text,expected):
    x=context(catalog,ESSENCE,text)
    x['route_understanding']['travel_time'].update(start='',end='')
    _,sent=parity(old,x,'price_summer',('2027-05-06','2027-06-30'))
    assert len(sent)==1+int(expected) and bool(sent[-1].get('month_highlight'))==expected


@pytest.mark.parametrize('extra',[
    dict(text='請問您們這次有幾位一起出發呢？',question_topic='party'),
    dict(text='方便提供您的 LINE 嗎？',purpose='contact_invitation'),
])
def test_original_question_or_invitation_remains_last(old,catalog,extra):
    x=context(catalog,ESSENCE)
    _,sent=parity(old,x,'price_summer',('2027-06-01','2027-06-30'),extra=extra)
    assert sent[-1]['content']==extra['text']
    assert all(not m.get('month_highlight') for m in (sent[0],sent[-1]))
    assert len(sent)==3 and sent[1]['month_highlight']


@pytest.mark.parametrize('route,month,start,end,script,feature', [
    (ESSENCE,3,11,31,'price_spring','八廓街'),
    (ESSENCE,4,1,15,'price_spring','八廓街'),
    (ESSENCE,7,1,31,'price_peak','大昭寺'),
    (ESSENCE,9,1,24,'price_peak','珠峰'),
    (LINZHI,8,1,31,'price_peak','巴松措'),
    (LINZHI,11,1,30,'price_low','下午茶'),
    (OVERVIEW,7,1,31,'price_group_12880_shared_2','魯朗'),
    (OVERVIEW,10,15,31,'price_group_10480_shared_2','珠峰'),
    (OVERVIEW,3,1,9,'price_group_10480_shared_2',None),
    (LINZHI,3,1,9,'price_low',None),
])
def test_route_features_and_approved_seasons(old,catalog,route,month,start,end,script,feature):
    ym=f'2027-{month:02}'
    x=context(catalog,route,f'{month}月比較理想。',(ym,ym))
    _,sent=parity(old,x,script,(f'{ym}-{start:02}',f'{ym}-{end:02}'))
    if feature:
        assert len(sent)==2 and feature in sent[-1]['content']
        assert sent[-1]['month_highlight']['months']==[month]
        if route==LINZHI:
            assert '珠峰' not in sent[-1]['content']
    else:
        assert len(sent)==1 and not sent[0].get('month_highlight')


def test_customer_interrupts_after_price(catalog):
    x=context(catalog,ESSENCE)
    row,sent=deliver(runtime,x,'price_summer',('2027-06-01','2027-06-30'),interrupt=True)
    quote,tip,reply=sent
    assert quote['status']=='simulated_delivered' and '9,480' in quote['content']
    assert tip['status']=='cancelled' and tip['month_highlight'] and reply['direction']=='incoming'
    assert q.ti._deliver(service,row)==0
    state=service.state(row)
    assert state['pending_event']=='customer_message'
    assert not any(state.get(k) for k in ('pending_fare','post_quote_pending','interaction_pending','delivery_due_at'))


@pytest.mark.parametrize('status,should_send',[('submitted',False),('read',False),('cancelled',True)])
def test_same_season_only_once_if_delivered(old,catalog,status,should_send):
    x=context(catalog,ESSENCE)
    x['messages'].insert(0,dict(id='previous',direction='outgoing',status=status,
        content='五月也推薦您逛逛拉薩的八廓街。',
        month_highlight=dict(route=ESSENCE,story='green',months=[5],round_id='previous_round')))
    _,sent=parity(old,x,'price_summer',('2027-06-01','2027-06-30'))
    assert len(sent)==1+int(should_send) and bool(sent[-1].get('month_highlight'))==should_send


def test_2440_no_second_invitation_and_one_new_topic_after_15_minutes(old,catalog):
    from app.reception_v3 import interaction_followup as followup
    x=context(catalog,ESSENCE,'五月或六月比較理想。',('2027-05','2027-06'))
    row,sent=parity(old,x,'price_summer',('2027-05-06','2027-06-30'),invitation=True)
    assert len(sent)==2 and sent[-1]['month_highlight'] and not service.state(row).get('post_quote_pending')
    q.ti._step(service,row,899)
    assert not service.state(row).get('pending_event')
    q.ti._step(service,row,1)
    assert service.state(row)['pending_event']=='interaction_due'
    ctx=dict(x,event='interaction_due',now=row.virtual_now,profile=row.memory,state=service.state(row),
             messages=row.messages,buffered_questions=[])
    for text in ('您想看六月的拉薩綠意嗎？','您大概想幾月出發呢？','您喜歡逛八廓街嗎？'):
        assert followup.validation_error(dict(action='reply',messages=[dict(text=text)]),ctx)
    new_topic=dict(action='reply',messages=[dict(text='您旅行時比較喜歡人文，還是看湖泊呢？')])
    assert not followup.validation_error(new_topic,ctx)
    assert not followup.validation_error(dict(action='wait',messages=[]),ctx)
    db=SimpleNamespace(get=lambda *_:SimpleNamespace(chatwoot_inbox_id=151638))
    q.ti._run(service,row,catalog,new_topic,db=db,snapshot=ctx,rid=-2)
    assert q.ti._deliver(service,row)==1
    assert row.messages[-1]['interaction_touch'] and row.messages[-1]['content']==new_topic['messages'][0]['text']
    q.ti._step(service,row,901)
    assert not service.state(row).get('interaction_pending')
    assert len([m for m in row.messages if m.get('interaction_touch')])==1
    assert len([m for m in row.messages if m.get('month_highlight')])==1
