"""Examples from isolated multi-turn replies plus interruption and timing edges."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from test_month_preserve import ESSENCE, catalog, context, q, service
from app.reception_v3 import consultation, interaction_followup, seasonal_quotes


@pytest.mark.parametrize('text', [
    '2028年6月', '六月不一定', '6月不適合', '6月24出發', '六月便宜嗎', '六月多少錢',
    '6月幾錢', '六月不行', '6月有團嗎', '六月只是想問問價格', '六月不想去', '六月沒空',
    '六月不會去', '六月無法請假', '六月先別推薦', '六月排不開',
])
def test_no_month_selling(text):
    scope = dict(start='2027-06',end='2027-06',evidence=[dict(message_id='a',quote=text)])
    assert consultation._month_window(scope,dict(id='a',content=text),{}) is None


@pytest.mark.parametrize('story,repeat',[
    ('green','您也喜歡慢慢看拉薩老城的街景嗎？'),
    ('forest','巴松措的湖光山色很值得期待，您喜歡這種山林風景嗎？'),
    ('city','走走八廓街，感受拉薩的日常，您平常喜歡這類人文行程嗎？'),
    ('spring','到了布達拉宮，您最想拍照嗎？'),
    ('lake','您會喜歡到湖心島嗎？'),
    ('ridge','您喜歡看日照金山嗎？'),
    ('tea','您會期待看布達拉宮嗎？')])
def test_secondary_topic_not_repeated_after_invite(story,repeat):
    ctx = dict(event='interaction_due', messages=[
        dict(direction='incoming',id='a',content='這個月比較理想'),
        dict(direction='outgoing',status='submitted',month_highlight=dict(story=story)),
        dict(direction='outgoing',status='sent',contact_invitation=True,proactive=True)])
    assert interaction_followup._month_repeat_error(ctx,dict(text=repeat))
    assert not interaction_followup._month_repeat_error(ctx,dict(text='這趟希望節奏悠閒些嗎？'))
    ctx['messages'].append(dict(direction='incoming',id='b'))
    assert not interaction_followup._month_repeat_error(ctx,dict(text=repeat))


def fixture(catalog, split=False):
    x = context(catalog, ESSENCE, '五月或六月比較理想。',('5月','6月'))
    t = x.pop('route_understanding')
    t['run_id'],t['generation'] = -1,1
    args = dict(route=ESSENCE,start='2027-05-06',end='2027-06-30')
    holiday = dict(route=ESSENCE,start='2027-05-01',end='2027-05-05')
    calls = [dict(name='get_departure_quote',arguments=json.dumps(a)) for a in (args,holiday)]
    logs = [dict(status='completed',tool_calls=calls)]
    check = dict(**holiday,party_size=x['profile'].get('party_size'),group_type=x['profile'].get('group_type','undecided'),
        result=seasonal_quotes.departure_quote(catalog, ESSENCE, holiday['start'], holiday['end'], x['now']))
    assert check['result']['status']=='holiday'
    run = SimpleNamespace(id=-1,input_snapshot=x,trace=dict(logs=logs))
    row = q.ti._row(x,None)
    row.memory = dict(row.memory or {},_route_dialogue=t)
    row.generation = 1
    decision = dict(action='reply',route_variant=ESSENCE,profile=dict(_departure_check=check))
    price = '每人優惠價人民幣9,480元。'
    terms = '5月1日至5月5日碰上長假，費用要另外核對。'
    ask = '您們預計幾位一起出發呢？'
    parts = [dict(content=price,content_type='text',fare_route=ESSENCE,fare_request_id='ask')]
    if split:
        parts.append(dict(content=terms+ask,content_type='text'))
    else:
        parts[0]['content'] += terms+ask
    parts[-1]['question_topic']='party'
    return row,run,decision,parts,[price,terms,ask]


@pytest.mark.parametrize('split',[True,False])
@pytest.mark.parametrize('tip_sent',[False,True])
def test_holiday_lookup_does_not_replace_price_or_leave_stale_question(catalog,split,tip_sent):
    row,run,d,parts,original=fixture(catalog,split)
    before=deepcopy(d)
    state=service.state(row)
    service._add_month_highlight(row,state,run,catalog,d,parts)
    assert d==before
    assert parts[-2]['month_highlight']['months']==[5,6]
    assert '五一' not in parts[-2]['content']
    assert ''.join(p['content'] for p in parts if not p.get('month_highlight'))==''.join(original)
    assert parts[-1]['question_topic']=='party' and parts[-1]['month_question_round']=='ask'
    assert parts[0]['fare_route']==ESSENCE and not any(p.get('fare_route') for p in parts[1:])
    service.append_plan(row,state,parts,'reply',2,-1)
    service.save(row,state)
    q.ti._deliver(service,row,limit=len(parts)-2+int(tip_sent))
    service.add_message(SimpleNamespace(get=lambda *_:SimpleNamespace(chatwoot_inbox_id=151638)),
                        row,'兩位','answered')
    assert q.ti._deliver(service,row)==0
    assert row.messages[-2]['status']=='cancelled'
    assert row.messages[-3]['status']==('simulated_delivered' if tip_sent else 'cancelled')
    assert not service.state(row).get('delivery_due_at')


@pytest.mark.parametrize('error',['other_party','missing','malformed','mismatch','other_route','question','conditions'])
def test_holiday_alone_or_unrelated_checks_cannot_authorize_a_highlight(catalog,error):
    row,run,d,parts,_=fixture(catalog)
    calls=run.trace['logs'][0]['tool_calls']
    args=json.loads(calls[0]['arguments'])
    if error=='other_party':
        calls[0]['arguments']=json.dumps(dict(args,party_size=8))
    elif error=='missing':
        calls.pop(0)
    elif error=='malformed':
        calls[0]['arguments']='{}'
    elif error=='other_route':
        calls[0]['arguments']=json.dumps(dict(args,route='tibet_linzhi_8d'))
    elif error=='conditions':
        parts[0]['content']='這條團費每人9,480元。五一連假需另核，您幾位出發？'
    elif error=='question':
        row.memory['_route_dialogue']['has_question']=True
    else:
        parts[0]['content']=parts[0]['content'].replace('9,480','9,980')
    before=deepcopy(parts)
    service._add_month_highlight(row,service.state(row),run,catalog,d,parts)
    assert parts==before
