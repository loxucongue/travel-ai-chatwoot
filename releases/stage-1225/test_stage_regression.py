"""Only unchanged 1.0 behavior. Real catalog, isolated model/transport, no customer data."""
from copy import deepcopy
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
from unittest.mock import patch

import httpx
import pytest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SOURCE = ROOT / 'tmp/budget-1225/candidate/backend/app'
BACKEND = Path(os.environ.get('ALI_TEST_BACKEND', ROOT / 'tmp/stage-1225/candidate/backend')).resolve()
sys.path.insert(0, str(BACKEND))
os.environ.update(APP_PROFILE='evaluation', DATABASE_URL='sqlite://', OUTBOUND_MODE='disabled',
                  CHATWOOT_WRITE_ENABLED='false', LIVE_SOP_ENABLED='false', RELAY_BASE_URL='', RELAY_API_TOKEN='')
spec = importlib.util.spec_from_file_location('stage_baseline', HERE / 'check_baseline.py')
baseline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(baseline)

from app.reception_v3 import consultation, interaction_followup, route_understanding, runtime


OVERVIEW, ESSENCE, ALI, LINZHI = 'tibet_overview_10d', 'tibet_essence_8d', 'tibet_ali_15d', 'tibet_linzhi_8d'
JUNE = ('2027-06-01','2027-06-30')
YEAR = ('2027-01-01','2027-12-31')


@pytest.fixture(scope='module')
def catalog():
    return json.loads((ROOT / 'tmp/dialogue-1223/skills-only.json').read_bytes())


@pytest.fixture(scope='module')
def original():
    assert Path(runtime.__file__).resolve().parents[1] == BACKEND / 'app'
    assert sha256((SOURCE / baseline.RUNTIME).read_bytes()).hexdigest() == baseline.BASE_HASH
    return baseline.load_baseline(SOURCE)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail('Outbound request in offline test')
    monkeypatch.setattr(socket.socket, 'connect', deny)
    monkeypatch.setattr(httpx.Client, 'send', deny)


def scenario(bundle, route, text, topics=(), prior=(), travel=None, profile=None, select=None):
    messages = [dict(id=f'old-{i}', direction='outgoing' if i%2 else 'incoming', content=t,
                     **({'status':'sent', 'question_topic':topic} if i%2 else {}))
                for i,(t,topic) in enumerate(prior)]
    question = dict(id='customer', direction='incoming', content=text)
    messages.append(question)
    evidence = [dict(message_id=question['id'], quote=text)]
    details = {'task':'none'}
    if travel:
        details.update(task='check_departures', start=travel[0], end=travel[1],
                       date_scope='departure_window', evidence=evidence)
    x = dict(event='customer_message', now=baseline.NOW, route_variant=route, skills=bundle,
             profile=profile or {}, state={'completed_introductions':[route]}, messages=messages,
             buffered_questions=[question], available_materials=[], material_rules=[], website_facts=[],
             website_version='test')
    x['route_understanding'] = route_understanding.validate(dict(
        intent='select' if select else 'inquire' if topics else 'other', selected_route=select or '',
        discussed_routes=[select or route], evidence=evidence, has_question=bool(topics),
        travel_time=details, answer_topics=list(topics)), route_understanding.task(x))
    return x


@pytest.mark.parametrize('prior,text,expected', [
    ('想看全覽', '兩人', 'party'), ('想看全覽', '至少九月', 'departure'),
    ('想看全覽', '10月中', 'departure'), ('想看全覽', '未定', 'departure'),
    ('想看全覽', '九月可以出發嗎？', ''), ('想看全覽', '兩位要多少錢？', ''),
    ('請報價', '兩人', ''), ('請報價', '九月', ''), ('六月哪一天出團？', '兩人', ''),
    ('想看全覽', '兩人，不去珠峰', ''), ('想看全覽', '9月15日', ''),
    ('想看全覽', '九月後換成阿里', ''), ('想看全覽', '兩人？', '')])
def test_timeout_only_accepts_bare_reply(catalog, prior, text, expected):
    topic = 'party' if text.startswith('兩') else 'departure'
    asked = '幾位呢？' if topic == 'party' else '幾月呢？'
    x = scenario(catalog, OVERVIEW, text, prior=[(prior, ''), (asked, topic)])
    x.pop('route_understanding')
    assert not consultation.planning_answer(x)
    x['route_understanding_fallback'] = 'timeout'
    assert consultation.planning_answer(x) == expected
    x['buffered_questions'].insert(0, x['messages'][0])
    assert not consultation.planning_answer(x)


@pytest.mark.parametrize('topic,text,expected', [
    ('departure', '了解～九月以後的時間都可以。', True),
    ('departure', '最快九月出發，您們幾位同行呢？', False),
    ('party', '兩位會安排兩人一房。', True),
    ('party', '每週二出發，您想哪一週呢？', True),
    ('party', '您喜歡雪山還是湖泊呢？', False)])
def test_retry_plain_text_with_separate_invitation(topic, text, expected):
    d = dict(action='reply', messages=[dict(text=text),dict(purpose='contact_invitation',text='要傳資料嗎？')])
    assert consultation.planning_excess(d, topic) == expected
    assert not consultation.planning_excess(d, '')
    d['messages'][0]['script_id'] = 'price_shared_2'
    assert not consultation.planning_excess(d, topic)


def run(module, x, query, *, pricing=False, select=None):
    """Capture every full request, including the message built after a real catalog result."""
    snapshots = []
    def model(payload, timeout):
        assert len(snapshots) < 2, 'Unexpected repair or extra tool round'
        snapshots.append(deepcopy(payload))
        if len(snapshots) == 1:
            tools = {t['function']['name']:t['function'] for t in payload['tools']}
            assert query['route'] in tools['get_departure_quote']['parameters']['properties']['route']['enum']
            call = dict(id='quote', type='function', function=dict(name='get_departure_quote',
                                                                   arguments=json.dumps(query)))
            reply = dict(content=None, tool_calls=[call])
        else:
            tool, = [m for m in payload['messages'] if m['role'] == 'tool']
            assert tool['tool_call_id'] == 'quote'
            checked = json.loads(tool['content'])
            assert 'status' in checked and 'error' not in checked
            if pricing:
                assert checked['status'] == 'quoted'
                part = dict(script_id=checked.get('quote_script_id') or checked['script_id'], route=query['route'])
            elif checked.get('departure_examples'):
                part = dict(text='已公布的出發日期包含' + checked['departure_examples'][0] + '，名額要再確認喔。')
            else:
                part = dict(text='方便先確認您這次入藏會使用哪一種證件嗎？')
            decision = dict(messages=[part])
            if select:
                decision.update(route_variant=select, route_choice='selected')
            reply = {'content':json.dumps(decision, ensure_ascii=False)}
        return httpx.Response(200, request=httpx.Request('POST','https://offline.invalid'),
                              json={'choices':[dict(message=reply)],'usage':{'prompt_tokens':10,'completion_tokens':5}})
    with baseline.baseline_imports(module), patch.object(module.settings, 'reception_route_understanding_enabled', False), \
            patch.object(module, '_post_with_deadline', model):
        decision, _, digest = module.run_agent(deepcopy(x))
    assert len(snapshots) == 2 and decision['action'] == 'reply'
    record = decision['profile']['_departure_check']
    assert all(record[k] == v for k,v in query.items())
    if pricing:
        part, = decision['messages']
        assert part['script_id'] or part['is_trip_quote']
    return snapshots, decision, digest


def equivalent(original, x, period, *, pricing=False, size=2, group='shared', select=None):
    query = dict(route=select or x['route_variant'], start=period[0], end=period[1],
                 party_size=size, group_type=group)
    before = run(original, x, query, pricing=pricing, select=select)
    after = run(runtime, x, query, pricing=pricing, select=select)
    if before[0] != after[0]:
        changed = [i for i,(a,b) in enumerate(zip(before[0],after[0]), 1) if a != b]
        pytest.fail(f'Changed model request(s) {changed} for explicit or pending inquiry on {query["route"]}')
    assert before[1:] == after[1:], 'Decision, tool evidence, or request digest changed'
    return after[1]


@pytest.mark.parametrize('route', [OVERVIEW, ESSENCE, ALI, LINZHI])
@pytest.mark.parametrize('price', [True, False])
@pytest.mark.parametrize('supplement', ['party','departure'])
def test_pending_question_answered_after_clarification(original, catalog, route, price, supplement):
    ask = '拼團每人費用多少？' if price else '哪幾天出發？'
    if supplement == 'party':
        prior = [('明年六月' + ask, ''), ('請問幾位一起去呢？','party')]
        text, profile = '兩人', {'departure_window':'2027年6月'}
    else:
        prior = [('我們兩位，' + ask, ''), ('您想安排幾月出發呢？','departure')]
        text, profile = '六月', {'party_size':2}
    x = scenario(catalog, route, text, prior=prior, profile=profile)
    equivalent(original, x, JUNE, pricing=price)


@pytest.mark.parametrize('pending,price', [
    ('六月哪一天出團？', False), ('六月出发时间？', False), ('六月幾號有團？', False),
    ('六月參加，兩位多少？', True), ('六月的團怎麼收費？', True),
], ids=['day_of_departure', 'departure_time', 'specific_date', 'how_much_for_two', 'group_fees'])
def test_pending_customer_wording_survives_a_short_party_answer(original, catalog, pending, price):
    x = scenario(catalog, OVERVIEW, '兩人', prior=[(pending,''),('請問是幾位同行？','party')],
                 profile={'departure_window':'2027年6月'})
    equivalent(original, x, JUNE, pricing=price)


@pytest.mark.parametrize('route', [OVERVIEW, ESSENCE, LINZHI, ALI])
@pytest.mark.parametrize('text,topic,period', [
    ('還沒確定月份，能先比較全年的費用嗎？', 'price', YEAR),
    ('2027 年整年哪些月份可以出團？', 'departure', YEAR),
    ('6月底至9月，有哪些日期出團？', 'departure', ('2027-06-21','2027-09-30')),
    ('九月下旬到十月中旬有團嗎？', 'departure', ('2027-09-25','2027-10-14')),
    ('至少九月，請問有哪些出發日期？', 'departure', ('2027-09-01','2027-09-30')),
])
def test_explicit_requests_with_open_or_specific_month(original, catalog, route, text, topic, period):
    x = scenario(catalog, route, text, topics=[topic], travel=period if topic=='departure' else None,
                 prior=[('想了解行程。',''),('想幾月去呢？','departure')])
    equivalent(original, x, period)


@pytest.mark.parametrize('size,group', [(2,'shared'),(4,'shared'),(4,'private'),(6,'private')])
def test_customer_changes_party_after_checked_quote(original, catalog, size, group):
    previous = dict(route=OVERVIEW, start=JUNE[0], end=JUNE[1], group_type='shared', party_size=3)
    previous['result'] = runtime.departure_quote(deepcopy(catalog), OVERVIEW, *JUNE, baseline.NOW,
                                                  party_size=3, group_type='shared', traveler_profile={})
    text = f'如果改為{size}人' + ('包團' if group=='private' else '拼團') + '的話，每位多少錢？'
    x = scenario(catalog, OVERVIEW, text, topics=['price'], profile={'_departure_check':previous},
                 prior=[('六月3人拼團價？',''),('上面是按3人拼團核算的。','')])
    decision = equivalent(original, x, JUNE, pricing=True, size=size, group=group)
    assert decision['profile']['_departure_check']['party_size'] == size
    assert previous['party_size'] == 3


@pytest.mark.parametrize('source,target,title', [(OVERVIEW, ESSENCE, '精華8天'),
                                                (ALI, OVERVIEW, '全覽10天'), (LINZHI, ALI, '阿里15天')])
def test_selected_new_route_does_not_use_previous_calendar(original, catalog, source, target, title):
    text = '改看' + title + '，六月有哪些出發日？'
    x = scenario(catalog, source, text, topics=['departure'], travel=JUNE, select=target)
    changed = equivalent(original, x, JUNE, select=target)
    assert changed['route_variant'] == target and changed['profile']['_departure_check']['route'] == target


@pytest.mark.parametrize('route,text', [('beijing_micro_5d','故宮怎麼安排？'), ('harbin_tw_9d','會住雪鄉嗎？'),
                                        ('yunnan_tw_8d','想知道大理行程。'), (OVERVIEW,'有供氧嗎？')])
def test_other_customer_enquiries_do_not_gain_quote_guidance(original, catalog, route, text):
    x = scenario(catalog, route, text, topics=['itinerary'])
    assert baseline.request(original,x) == baseline.request(runtime,x)


@pytest.mark.parametrize('profile,state', [({},{}), ({'contact_value':'mock'},{}), ({},{'handoff':True}),
                                           ({},{'opt_out':True}), ({},{'human_followup':True})])
def test_interaction_permission_and_timing_unchanged(original, profile, state):
    messages = [dict(id='in', direction='incoming', content='了解'),
                dict(id='out', direction='outgoing', status='sent', content='這裡是行程。')]
    value = dict(state, interaction_round='in', interaction_policy={'enabled':True,'minutes':15,
                                                                   'revision':'test','inbox_ids':[1]})
    previous = deepcopy(value)
    original.interaction_followup.arm(previous, profile, messages, baseline.NOW)
    interaction_followup.arm(value, profile, messages, baseline.NOW)
    assert value == previous
    assert original.interaction_followup.eligible(state, profile) == interaction_followup.eligible(state, profile)


def light_answer(x, topic, draft, revised):
    requests = []
    def model(payload, timeout):
        requests.append(deepcopy(payload))
        assert len(requests) <= 2
        task = next(json.loads(m['content']) for m in payload['messages'] if m['role']=='user'
                    and isinstance(m['content'],str) and m['content'].startswith('{')
                    and '"consultation"' in m['content'])
        assert not task['pricing_evidence'] and not task.get('starting_price_evidence')
        decision = dict(messages=[dict(text=draft)]) if len(requests)==1 else revised
        return httpx.Response(200, request=httpx.Request('POST','https://offline.invalid'),
                             json={'choices':[{'message':dict(content=json.dumps(decision, ensure_ascii=False))}],
                                   'usage':{'prompt_tokens':10,'completion_tokens':5}})
    with patch.object(runtime.settings, 'reception_route_understanding_enabled', False), \
            patch.object(runtime, '_post_with_deadline', model):
        decision, logs, _ = runtime.run_agent(deepcopy(x))
    budgets = [l for l in logs if l.get('node')=='context_budget']
    assert len(requests)==len(budgets)==2
    assert all(l['planning_answer']==topic for l in budgets)
    assert decision['action']=='reply' and len(decision['messages'])==1
    assert decision['messages'][0]['text']==revised['messages'][0]['text']
    return decision


@pytest.mark.parametrize('month', ['至少九月', '九月', '我還沒定下具體時間。'])
def test_two_planning_answers_then_real_price_request(original, catalog, month):
    history = [('先看全覽十天。',''), ('想安排幾月出發呢？','departure')]
    first = scenario(catalog, OVERVIEW, month, prior=history)
    if '九月' in month:
        first['route_understanding']['travel_time'].update(start='2027-09', end='2027-09')
    a = light_answer(first, 'departure', '9/25～10/14 長假期間價格要另核，10/15恢復。',
                     dict(messages=[dict(text='時間可以慢慢安排～這次幾位同行呢？', question_topic='party')]))
    m = a['messages'][0]
    history += [(month,''), (m['text'],m['question_topic'])]
    second = scenario(catalog, OVERVIEW, '兩人', prior=history, profile=a['profile'])
    b = light_answer(second, 'party', '兩人可以拼團，每週二出發。請問想安排哪一週？',
                     dict(messages=[dict(text='兩位同行～您們是第一次去西藏嗎？')],
                          profile={'party_size':2}, party_evidence=dict(kind='actual',message_id='customer',quote='兩人')))
    assert b['profile']['party_size']==2
    history += [('兩人',''), (b['messages'][0]['text'],'')]
    specific = ('2027-09-07',)*2
    third = scenario(catalog, OVERVIEW, '那2027年9月7日兩人拼團每人費用呢？',
                     topics=['price'], prior=history, travel=specific, profile=b['profile'])
    equivalent(original, third, specific, pricing=True)
