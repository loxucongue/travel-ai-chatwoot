"""Quote and non-quote delivery boundaries. Offline, real product data, synthetic messages."""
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
SOURCE = ROOT / 'tmp/stage-1225/candidate/backend/app'
BACKEND = Path(os.environ.get('ALI_TEST_BACKEND', ROOT / 'tmp/quote-1226/candidate/backend')).resolve()
sys.path.insert(0, str(BACKEND))
os.environ.update(APP_PROFILE='evaluation', DATABASE_URL='sqlite://', OUTBOUND_MODE='disabled',
                  CHATWOOT_WRITE_ENABLED='false', LIVE_SOP_ENABLED='false', RELAY_BASE_URL='', RELAY_API_TOKEN='')


def load_test(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


baseline = load_test('quote_baseline', HERE / 'check_baseline.py')
ti = load_test('quote_delivery', HERE.parent / 'ali-1222/test_intro.py')
from app.reception_v3 import large_party, material_rules, runtime, service
from app import material_library

OVERVIEW = 'tibet_overview_10d'
ESSENCE = 'tibet_essence_8d'
LINZHI = 'tibet_linzhi_8d'
WINTER = 'tibet_winter_8d'
ALI = 'tibet_ali_15d'
HARBIN = 'harbin_tw_9d'
BEIJING = 'beijing_micro_5d'
YUNNAN = 'yunnan_tw_8d'


@pytest.fixture(scope='module')
def catalog():
    return json.loads((ROOT / 'tmp/dialogue-1223/skills-only.json').read_bytes())


@pytest.fixture(scope='module')
def old():
    assert Path(runtime.__file__).resolve().parents[1] == BACKEND / 'app'
    assert Path(service.__file__).resolve().parents[1] == BACKEND / 'app'
    assert sha256((SOURCE / baseline.RUNTIME).read_bytes()).hexdigest() == baseline.PIN
    return baseline.load_baseline(SOURCE)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail('Network access in offline quote test')
    monkeypatch.setattr(socket.socket, 'connect', deny)
    monkeypatch.setattr(httpx.Client, 'send', deny)
    monkeypatch.setattr(httpx.AsyncClient, 'send', deny)


def scenario(bundle, route, text, topic='price', size=2, group='shared', period=None):
    incoming = dict(id='ask', direction='incoming', content=text)
    evidence = [dict(message_id='ask', quote=text)]
    when = dict(task='none')
    if period:
        when.update(task='check_departures', date_scope='departure_window', start=period[0],
                    end=period[1], group_type=group, evidence=evidence)
    u = dict(has_question=True, intent='inquire', answer_topics=[topic], selected_route='',
             discussed_routes=[route], evidence=evidence, travel_time=when)
    profile = dict(party_size=size, group_type=group) if size else {}
    return dict(now=baseline.NOW, event='customer_message', route_variant=route,
                profile=profile, state=dict(completed_introductions=[route], buffered_questions=['ask'],
                                            opening_started=True, pending_event='customer_message'),
                messages=[incoming], buffered_questions=[incoming], route_understanding=u,
                skills=bundle, available_materials=[], material_rules=[], website_version='test', website_facts=[])


def deliver(worker, x, decision, logs, history=None):
    """Run actual session application, chunking, the delivery clock and confirmed-only quote timers."""
    row = ti._row(x, None)
    site = SimpleNamespace(get=lambda *_: SimpleNamespace(chatwoot_inbox_id=151638))
    materials = x['available_materials']

    def resolve(db, keys, route, tenant):
        assert tenant == 1
        media = []
        for key in keys:
            item, = [m for m in materials if m['key'] == key and route in m['routes']]
            media.append(dict(asset_key=key, content_type='image', media_hash=item['media_hash'],
                              media_id=item['media_id']))
        return media

    with patch.object(worker, 'candidate_materials', return_value=materials), \
            patch.object(worker, 'tenant_for_session', return_value=1), \
            patch.object(worker, 'resolve_materials', resolve), \
            patch.object(material_library, 'tenant_for_session', return_value=1), \
            patch.object(material_library, 'resolve_materials', resolve), \
            patch.object(material_rules, 'conversation_labels', return_value=[]):
        ti._run(worker, row, x['skills'], decision, db=site, snapshot=x, trace={'logs':logs})
        ti._deliver(worker, row)
        if worker.state(row).get('pending_event') == 'handoff_after_delivery':
            with patch.object(worker, 'compile_skills', return_value=x['skills']):
                assert large_party.finish(site, row)
    sent = row.messages[len(x['messages']):]
    assert all(m['status'] == 'simulated_delivered' for m in sent)
    if history is not None:
        history.extend(deepcopy(row.messages))
    assert row.controls['route_variant'] == x['route_variant']
    state = worker.state(row)
    marked = [m for m in sent if m.get('post_quote_minutes')]
    pending = state.get('post_quote_pending')
    advisor = bool(state.get('group_advisor_pending'))
    if advisor:
        assert not pending and state['route_checkpoint'] == 'advisor_wait'
        assert state['next_check_minutes'] == 720
        assert state['next_check_at'] == worker.later(row.virtual_now, 720 * 60)
    elif marked:
        assert pending and pending['quote_ids'] == [m['id'] for m in marked]
        assert pending['due_at'] == worker.later(marked[-1]['confirmed_at'], marked[-1]['post_quote_minutes'] * 60)
    else:
        assert not pending
    return dict(contents=[m['content'] for m in sent], timers=[m.get('post_quote_minutes') for m in sent],
                handoff=bool(state.get('handoff')), advisor=advisor, due=state.get('next_check_at'),
                assets=[m.get('asset_key') for m in sent if m.get('asset_key')],
                pending_fare=state.get('pending_fare'))


def simulate(module, x, answer, query=None, *, history=None, repair=None):
    """Only transport responses are stubbed. Capture the raw tool result shown to the model."""
    calls = []
    tool_result = None
    expected_calls = 1 + int(bool(query)) + int(repair is not None)

    def post(payload, timeout):
        nonlocal tool_result
        calls.append(deepcopy(payload))
        assert len(calls) <= expected_calls, 'Normal answer unexpectedly needs a repair'
        if query and len(calls) == 1:
            call = dict(id='quote', type='function', function=dict(name='get_departure_quote',
                                                                   arguments=json.dumps(query)))
            message = dict(content=None, tool_calls=[call])
        else:
            if query:
                tool, = [m for m in payload['messages'] if m['role'] == 'tool']
                assert tool['tool_call_id'] == 'quote'
                tool_result = json.loads(tool['content'])
                assert 'error' not in tool_result
            reply = repair if repair is not None and len(calls) == expected_calls else answer
            message = dict(content=json.dumps(reply, ensure_ascii=False))
        return httpx.Response(200, request=httpx.Request('POST', 'https://offline.invalid'),
                              json={'choices':[dict(message=message)],'usage':dict(prompt_tokens=7, completion_tokens=5)})

    with baseline.imports(module), patch.object(module.settings, 'reception_route_understanding_enabled', False), \
            patch.object(module, '_post_with_deadline', post):
        decision, logs, _ = module.run_agent(deepcopy(x))
        worker = service if module is runtime else module.service
        receipt = deliver(worker, deepcopy(x), decision, logs, history)
    assert len(calls) == expected_calls
    return calls, tool_result, receipt


def equivalent(old, x, answer, query=None, *, expects_pending=False):
    previous = simulate(old, x, answer, query)
    candidate = simulate(runtime, x, answer, query)
    assert previous[0] == candidate[0], 'Prompt, tool definition, or history changed on a normal turn'
    assert previous[1] == candidate[1], 'Unexpected change to tool evidence'
    assert previous[2].pop('pending_fare') is None
    expected = {'route': x['route_variant'], 'request_id':'ask'} if expects_pending else None
    assert candidate[2].pop('pending_fare') == expected
    assert previous[2] == candidate[2], 'Rendered text, quote timer, or handoff changed'
    return candidate[1], candidate[2]


def one(**kwargs):
    return dict(messages=[dict(include_itinerary=False, **kwargs)])


SEASONAL = [
    (ESSENCE, '2027-06-10', 2, 'shared', 'price_summer', 9480),
    (ESSENCE, '2027-09-09', 2, 'shared', 'price_peak', 9980),
    (LINZHI, '2027-06-08', 2, 'shared', 'price_summer', 9580),
    (LINZHI, '2027-09-07', 2, 'shared', 'price_peak', 9980),
    (WINTER, '2027-01-28', 2, 'shared', 'price_winter', 9280),
    (OVERVIEW, '2027-09-07', 2, 'shared', 'price_group_12880_shared_2', 12880),
    (OVERVIEW, '2027-09-07', 4, 'shared', 'price_group_12880_shared_4', 12680),
    (OVERVIEW, '2027-09-07', 4, 'private', 'price_group_12880_private_4', 13080),
    (OVERVIEW, '2027-09-07', 6, 'private', 'price_group_12880_private_6', 12480),
    (OVERVIEW, '2027-10-15', 6, 'private', 'price_group_10480_private_6', 10080),
    (ALI, '2027-06-10', 2, 'shared', 'price_06', 24800),
    (ALI, '2027-09-10', 2, 'shared', 'price_09', 26800),
]


@pytest.mark.parametrize('route,day,size,group,script,amount', SEASONAL)
def test_legitimate_quote_reaches_last_bubble(old, catalog, route, day, size, group, script, amount):
    label = '獨團' if group == 'private' else '拼團'
    x = scenario(catalog, route, f'我們{size}位，想問{day}{label}每人多少錢？',
                 size=size, group=group, period=(day, day))
    query = dict(route=route, start=day, end=day, party_size=size, group_type=group)
    priced, receipt = equivalent(old, x, one(script_id=script), query)
    assert priced['status'] == 'quoted' and priced['price_cny'] == amount
    assert (priced.get('quote_script_id') or priced.get('script_id')) == script
    assert not receipt['handoff'] and receipt['contents']
    assert receipt['advisor'] == (group == 'private')
    assert f'{amount:,}' in '\n'.join(receipt['contents'])
    assert any(receipt['timers'])


@pytest.mark.parametrize('route,day,size,group,script,amount', SEASONAL)
def test_calendar_only_stays_calendar_only_even_when_tool_has_price(old, catalog, route, day, size, group, script, amount):
    x = scenario(catalog, route, f'{day}這天有團嗎？', 'departure', size, group, (day, day))
    query = dict(route=route, start=day, end=day, party_size=size, group_type=group)
    text = f'{day}有公布出發日期，名額還要再確認喔。'
    priced, receipt = equivalent(old, x, one(text=text), query)
    assert priced['status'] == 'quoted' and priced['price_cny'] == amount
    assert not any(receipt['timers']) and not receipt['handoff']
    if group == 'private':
        assert receipt['advisor'] and len(receipt['contents']) == 3
        assert receipt['contents'][0] == text and f'{amount:,}' not in ''.join(receipt['contents'])
    else:
        assert not receipt['advisor'] and receipt['contents'] == [text]


@pytest.mark.parametrize('route,script,amount,user', [
    ('peach_11d_2027','price_shared_2',12780,'我們兩人想看桃花上珠峰，多少錢？'),
    ('peach_9d_2027','price_shared_2',10780,'看桃花不上珠峰，兩人拼團每人多少錢？'),
    (BEIJING,'price_low_2_3',5780,'北京五月下旬兩人參加每位多少？'),
    (BEIJING,'price_high_2_3',6280,'北京八月份兩人參加每位多少？'),
])
def test_nonseasonal_price_templates(old, catalog, route, script, amount, user):
    x = scenario(catalog, route, user)
    _, receipt = equivalent(old, x, one(script_id=script))
    assert f'{amount:,}' in '\n'.join(receipt['contents'])
    assert not receipt['handoff'] and any(receipt['timers'])


def test_yunnan_approved_free_text_reference(old, catalog):
    x = scenario(catalog, YUNNAN, '雲南8天六月的參考價？')
    reply = '六月目前參考團費人民幣7,580元／人，兩人一間，實際費用按出發日期確認。'
    _, receipt = equivalent(old, x, one(text=reply, is_trip_quote=True))
    assert receipt['contents'] == [reply] and any(receipt['timers'])


@pytest.mark.parametrize('size', [1, 2, 15])
def test_harbin_never_auto_quotes(old, catalog, size):
    x = scenario(catalog, HARBIN, f'哈爾濱{size}個人，費用多少？', size=size)
    _, receipt = equivalent(old, x, one(text='團費為人民幣9,880元／人', is_trip_quote=True))
    assert not receipt['contents'] and not any(receipt['timers']) and receipt['handoff']


def test_side_by_side_verified_group_types(old, catalog):
    day = '2027-09-07'
    x = scenario(catalog, OVERVIEW, '2027年9月7日四人拼團和包團各多少？',
                 size=4, group='undecided', period=(day, day))
    query = dict(route=OVERVIEW, start=day, end=day, party_size=4, group_type='undecided')
    refs = ['price_group_12880_shared_4', 'price_group_12880_private_4']
    result, receipt = equivalent(old, x, one(quote_options=refs), query)
    assert {m['quote_script_id'] for m in result['options']} == set(refs)
    assert not receipt['handoff'] and any(receipt['timers'])
    text = '\n'.join(receipt['contents'])
    assert '4位拼團' in text and '12,680' in text and '4位獨立包團' in text and '13,080' in text


@pytest.mark.parametrize('route,customer,answer,topic', [
    (ESSENCE, '可以先介紹給我嗎？', '這條行程會到拉薩和珠峰，您比較想了解哪一段呢？', 'itinerary'),
    (OVERVIEW, '你們的車有供氧嗎？', '有的，這條線用車有供氧設備。', 'transport'),
    (OVERVIEW, '現在日期沒定，可以等我嗎？', '沒問題，您們慢慢考慮。', 'departure'),
    (ALI, '請問包含哪一些服務？', '團費包含車、導遊、住宿、門票和轉山接駁。', 'price'),
    (BEIJING, '單房差是多少？', '7～8月單人房差人民幣1,950元。', 'price'),
    (LINZHI, '小費算在裡面嗎？', '小費不包含在團費裡。', 'price'),
    (WINTER, '機票和火車票都含在團費嗎？', '往返西藏交通費要另外計算。', 'price'),
    (YUNNAN, '單房差是多少？', '淡季單人房差是人民幣1,350元。', 'price'),
    (ALI, '團費包含住宿嗎？', '有含住宿喔，您想了解哪一晚的安排呢？', 'price'),
    (LINZHI, '團費有包含早餐嗎？', '有包含酒店早餐，您是希望也包含午餐嗎？', 'meals'),
])
def test_non_quote_and_clarification_boundaries(old, catalog, route, customer, answer, topic):
    x = scenario(catalog, route, customer, topic, size=None)
    _, receipt = equivalent(old, x, one(text=answer))
    assert receipt['contents'] == [answer] and not any(receipt['timers'])


def test_open_price_question_allows_missing_month_clarification(old, catalog):
    x = scenario(catalog, OVERVIEW, '多少錢？', 'price', size=None)
    reply = '您們預計幾月份出發呢？'
    _, receipt = equivalent(old, x, one(text=reply, question_topic='departure'), expects_pending=True)
    assert receipt['contents'] == [reply] and not any(receipt['timers'])


def test_legacy_confirmed_quote_can_still_be_discussed(old, catalog):
    day = '2027-09-07'
    x = scenario(catalog, OVERVIEW, '我們兩位想問2027年9月7日拼團每人多少錢？', period=(day, day))
    query = dict(route=OVERVIEW, start=day, end=day, party_size=2, group_type='shared')
    history = []
    simulate(old, x, one(script_id='price_group_12880_shared_2'), query, history=history)
    assert history[-1].get('post_quote_minutes') and '12,880' in history[-1]['content']
    assert not history[-1].get('route_variant') and not history[-1].get('fare_route')
    history[0]['id'] = 'previous-ask'
    follow = scenario(catalog, OVERVIEW, '上面這個價格有包含住宿嗎？')
    follow['now'] = service.later(history[-1]['confirmed_at'], 90)
    follow['messages'] = history + follow['messages']
    reply = '上面的團費已包含住宿和酒店早餐。'
    _, receipt = equivalent(old, follow, one(text=reply))
    assert receipt['contents'] == [reply] and not receipt['handoff'] and not any(receipt['timers'])


@pytest.mark.parametrize('route,day,status,reply', [
    (OVERVIEW, '2027-09-28', 'holiday', '那段時間碰上長假，您們的日期有彈性嗎？'),
    (WINTER, '2027-01-14', 'ask_document', '請問您是哪裡的旅客，這次會使用哪種證件入藏呢？'),
    (WINTER, '2027-12-25', 'unavailable', '那個日期目前沒有公布的團期。'),
    (ALI, '2027-06-09', 'unavailable', '這天沒有公布團期，您可以調整到隔天嗎？'),
    (LINZHI, '2027-06-06', 'ask_date', '那天沒有拼團，週二出發方便嗎？'),
])
def test_calendar_exceptions_never_promoted_to_quotes(old, catalog, route, day, status, reply):
    x = scenario(catalog, route, f'{day}有團嗎？', 'departure', period=(day, day))
    query = dict(route=route, start=day, end=day, group_type='shared', party_size=2)
    result, receipt = equivalent(old, x, one(text=reply), query)
    assert result['status'] == status and receipt['contents'] == [reply]
    assert not receipt['handoff'] and not any(receipt['timers'])


@pytest.mark.parametrize('route', [ESSENCE, OVERVIEW, WINTER])
def test_month_prompt_is_not_an_actual_quote(old, catalog, route):
    x = scenario(catalog, route, '請問這個行程費用多少？', size=None)
    reply = one(script_id='price_reference')
    prior, _, before = simulate(old, x, reply)
    candidate, _, after = simulate(runtime, x, reply)
    assert prior == candidate and before['contents'] == after['contents']
    assert before['timers'] == [5] and not any(after['timers'])
    assert len(after['contents']) == 1 and '幾月' in after['contents'][0]
    assert not after['handoff'] and not after['assets']


@pytest.mark.parametrize('route,script', [
    ('peach_9d_2027', 'price_reference'), ('peach_9d_2027', 'price_deferral'),
    ('peach_11d_2027', 'price_reference'), ('peach_11d_2027', 'price_deferral'),
    (YUNNAN, 'price_policy'),
])
def test_internal_policy_never_appears_as_a_price(old, catalog, route, script):
    x = scenario(catalog, route, '請問這個行程費用多少？', size=None)
    docs = service.scripts(catalog, route)[script]['text']
    assert 'quote_options' in docs or '內部折扣' in docs
    ask = '請問您預計幾位一起出發呢？'
    calls, _, receipt = simulate(runtime, x, one(script_id=script),
                                 repair=one(text=ask, question_topic='party'))
    assert len(calls) == 2 and not receipt['handoff']
    assert receipt['contents'] == [ask] and not any(receipt['timers']) and not receipt['assets']


def material(key, routes, group, index):
    """In-memory media handles only. Product IDs and group membership come from the real catalog."""
    return dict(key=key, content_type='image', media_hash=sha256(key.encode()).hexdigest(),
                media_id=index, routes=routes, content_group_key=group, name=key)


@pytest.mark.parametrize('route,script,amount,day', [
    ('peach_9d_2027', 'price_shared_2', 10780, None),
    ('peach_11d_2027', 'price_shared_2', 12780, None),
    (ESSENCE, 'price_summer', 9480, '2027-06-10'),
    (LINZHI, 'price_summer', 9580, '2027-06-08'),
    (OVERVIEW, 'price_group_12880_shared_2', 12880, '2027-09-07'),
    (ALI, 'price_06', 24800, '2027-06-10'),
])
@pytest.mark.parametrize('repeat', [False, True])
def test_quote_map_scoping_and_dedup(old, catalog, route, script, amount, day, repeat):
    x = scenario(catalog, route, f'我們兩人，{day or ""}拼團每人多少？',
                 period=(day, day) if day else None)
    maps = []
    for name, spec in catalog['routes'].items():
        group = service.overview_group(name, spec)
        if group:
            for key in spec['groups'][group]['assets']:
                maps.append(material(key, [name], group, len(maps) + 1))
    selected, = [m for m in maps if route in m['routes']]
    assert len(maps) == 6
    x['available_materials'] = maps
    if repeat:
        x['messages'].insert(0, dict(id='prior-map', direction='outgoing', status='read',
                                     content='', asset_key=selected['key'], media_hash=selected['media_hash']))
    query = dict(route=route, start=day, end=day, group_type='shared', party_size=2) if day else None
    reply = dict(messages=[dict(script_id=script, include_itinerary=True)])
    _, receipt = equivalent(old, x, reply, query)
    assert receipt['assets'] == ([] if repeat else [selected['key']])
    assert not receipt['handoff'] and f'{amount:,}' in '\n'.join(receipt['contents'])
    assert any(receipt['timers'])


@pytest.mark.parametrize('route,rule_id', [
    ('peach_9d_2027', 'vehicle_gallery'), ('peach_11d_2027', 'vehicle_gallery'),
    ('peach_11d_2027', 'rongbuk_bathroom'),
])
def test_non_quote_gallery_is_still_available(old, catalog, route, rule_id):
    customer = '可以看一下衛浴的照片嗎？' if rule_id == 'rongbuk_bathroom' else '可以看一下車內的照片嗎？'
    x = scenario(catalog, route, customer, 'hotel' if rule_id == 'rongbuk_bathroom' else 'transport')
    rule, = [r for r in catalog['material_rules'] if r['id'] == rule_id]
    x['available_materials'] = [material(key, rule['route_variants'], rule_id, i)
                                for i, key in enumerate(rule['asset_keys'], 1)]
    x['material_rules'] = material_rules.eligible_rules(catalog, x['available_materials'], route, [],
                                                        x['event'], x['messages'], x['profile'])
    _, receipt = equivalent(old, x, one(material_rule_id=rule_id))
    assert not any(receipt['timers']) and not receipt['handoff']
    assert len(receipt['assets']) == 1 and receipt['assets'][0] in rule['asset_keys']
    assert rule['approved_text'] in receipt['contents']
