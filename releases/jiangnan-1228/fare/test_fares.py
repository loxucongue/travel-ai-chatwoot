"""Isolated price tests. JIANGNAN_BACKEND may point at the assembled worker."""
from pathlib import Path
import json
import os
import shutil
import sys
import tempfile
from types import ModuleType, SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
BASE = HERE.parents[2] / 'tmp/guard-1226/candidate/backend'
BACKEND = Path(os.environ.get('JIANGNAN_BACKEND', BASE))
PRODUCT = HERE.parent / 'product/route-package.json'
os.environ.update(APP_PROFILE='evaluation', DATABASE_URL='sqlite://', OUTBOUND_MODE='disabled',
                  CHATWOOT_WRITE_ENABLED='false', LIVE_SOP_ENABLED='false',
                  RELAY_BASE_URL='', RELAY_API_TOKEN='', DEEPSEEK_API_KEY='', GEMINI_API_KEY='')
sys.path[:0] = [str(HERE), str(BACKEND)]
from overlay import ROUTE, apply, add_prices
from app import route_packages
from app.reception_v3 import consultation, service
from app.reception_v3.runtime import Decision
from app.reception_v3.message_references import validate_references


def module(path):
    result = ModuleType(path.stem)
    result.__file__ = str(path)
    exec(compile(path.read_bytes(), str(path), 'exec'), result.__dict__)
    return result


@pytest.fixture(scope='module')
def built():
    if 'JIANGNAN_BACKEND' in os.environ:
        core = BACKEND / 'app/reception_v3'
        pkg = json.loads(PRODUCT.read_bytes())
        add_prices(pkg)
        assert (core / 'jiangnan_fares.py').read_bytes() == (HERE / 'jiangnan_fares.py').read_bytes()
        assert b'offer_error(context, decision)' in (core / 'runtime.py').read_bytes()
        return module(core / 'runtime.py'), module(core / 'jiangnan_fares.py'), pkg
    with tempfile.TemporaryDirectory(dir=HERE) as work:
        core = Path(work) / 'app/reception_v3'
        core.mkdir(parents=True)
        shutil.copyfile(BASE / 'app/reception_v3/runtime.py', core / 'runtime.py')
        path = Path(work) / 'data/route-packages' / ROUTE / 'route-package.json'
        path.parent.mkdir(parents=True)
        shutil.copyfile(PRODUCT, path)
        apply(Path(work))
        return module(core / 'runtime.py'), module(core / 'jiangnan_fares.py'), json.loads(path.read_bytes())


@pytest.fixture()
def case(built, monkeypatch):
    runtime, guard, pkg = built
    monkeypatch.setitem(sys.modules, 'app.reception_v3.jiangnan_fares', guard)
    from copy import deepcopy
    pkg = route_packages._validate(deepcopy(pkg), PRODUCT)
    spec = dict(
        name=pkg['name'], version=pkg['package_version'], aliases=pkg['selection_aliases'], guidance=pkg['ai_guidance'],
        facts=pkg['knowledge_facts'], scripts=pkg['fixed_answers'], introduction_sequence=[],
        groups={k: dict(text=g['approved_text'], assets=g['asset_keys']) for k, g in pkg['content_groups'].items()},
        followup_policy=pkg['followup_policy'], interval_seconds=2,
    )
    skills = dict(routes={ROUTE: spec}, common_scripts=[], material_rules=[], service_knowledge={},
                  lead_capture={}, silence={}, routing={}, handoff={}, reply={}, intake={}, interaction_followup={})
    context = dict(skills=skills, event='customer_message', now='2026-12-28T08:20:16+00:00', state={},
                   route_variant=ROUTE, profile={'party_size': 2},
                   messages=[dict(id='question', content='上海蘇杭5天費用多少？', direction='incoming')])
    return SimpleNamespace(runtime=runtime, guard=guard, pkg=pkg, spec=spec, skills=skills, context=context)


def offer(*keys, **changes):
    batch = [{'script_id': k} for k in keys]
    return Decision(**{'route_variant': ROUTE, 'messages': batch, **changes}).model_dump()


@pytest.mark.parametrize('count,rate', [(2, 6680), (3, 6680), (4, 6480), (5, 6480), (6, 6280), (7, 6280)])
def test_matching_adult_quote_and_full_delivery(case, count, rate, monkeypatch):
    profile = case.context['profile'] = {'party_size': count}
    valid = []
    for key in ('price_2_3', 'price_4_5', 'price_6_7'):
        dec = offer(key)
        if not case.guard.offer_error(case.context, dec):
            valid.append(dec)
    dec, = valid
    validate_references(dec, case.skills, ROUTE)
    assert not consultation.fare_contract(case.context, dec, {}, {})
    row = SimpleNamespace(memory=profile, controls={'route_variant': ROUTE, 'v3': {}}, messages=[],
                          virtual_now=case.context['now'], conversation_state_id=None, environment='playground',
                          inbox_binding_id=0)
    monkeypatch.setattr(service, 'tenant_for_session', lambda *args: 1)
    monkeypatch.setattr(service, 'candidate_materials', lambda *args: [])
    route, parts = service.parts_for(None, row, case.skills, dec)
    assert route == ROUTE
    text = '\n'.join(p['content'] for p in parts)
    assert consultation.fare_amounts(text) == {rate}
    assert all(word in text for word in ('非假期參考價', '人民幣', '2人一間', '包含：', '不含：', '春節', '五一', '十一'))
    assert '房差' not in text and parts[0]['fare_route'] == ROUTE


@pytest.mark.parametrize('change', [
    {'party_size': 1}, {'party_size': 8}, {'party_size': 11}, {'party_size': None}, {'party_size': '2'},
    {'party_size_range': '2～5位'}, {'trip_days': 7}, {'child_count': 1}, {'children': [4]},
    {'jiangnan_fare_exception': 'custom'}, {'jiangnan_fare_exception': 'holiday'},
    {'jiangnan_fare_exception': 'children'}, {'departure_window': '五一黃金週'},
    {'departure_date_start': '2027-10-01'}, {'holiday_window': '春節'},
])
def test_restricted_quoting_can_still_answer(case, change):
    dec = offer('price_2_3', profile=change)
    assert case.guard.offer_error(case.context, dec)
    dec['messages'] = [{'text': '這個安排要另外確認費用～'}]
    assert not case.guard.offer_error(case.context, dec)


@pytest.mark.parametrize('question', [
    '2大2小多少錢', '兩大兩小', '還有一個小朋友', '小孩6歲', '過年呢', '春节四人费',
    '五一', '國慶節', '十一長假', '十一出發', '10月1日', '5/1', '2027-05-01',
    '2位5月2日費用多少', '2位10/03費用多少', '四月二十七日', '九月廿七', '10月初', '五月五號',
    '4/27', '5/05', '9/27', '10月7日', '2027-04-29', '2027-10-03', '十月三日',
    '兩人+1小報價', '2位＋一小', '2大人、1小', '兩成人加兩小', '2大和2小',
    '8人', '我們有8人，預算呢？', '一位',
])
def test_visible_exclusions_even_if_misclassified(case, question):
    case.context['messages'][0]['content'] = question
    assert case.guard.offer_error(case.context, offer('price_2_3'))


@pytest.mark.parametrize('question', [
    '五月', '10月', '十一月出發', '3月11日', '5月11日', '避開五一', '沒有小孩',
    '4/26', '5/6', '9/26', '10/08', '5月2人', '10月2位', '5月5天', '兩人1小時',
])
def test_do_not_exclude_whole_month(case, question):
    case.context['messages'][0]['content'] = question
    assert not case.guard.offer_error(case.context, offer('price_2_3'))


@pytest.mark.parametrize('start,end,review', [
    ('2027-04-27', '2027-04-27', True), ('2027-04-24', '2027-05-06', True),
    ('2027-09-26', '2027-10-08', True), ('2027-10-03', None, True),
    ('2027-05-01', '2027-05-31', False), ('2027-10-01', '2027-10-31', False),
    ('2027-05-06', '2027-05-15', False), ('2027-09-01', '2027-09-26', False),
])
def test_travel_window_with_no_holiday_label(case, start, end, review):
    case.context['route_understanding'] = {'travel_time': {'start': start, 'end': end}}
    assert bool(case.guard.offer_error(case.context, offer('price_2_3'))) is review
    assert not case.guard.offer_error(case.context, offer('price_low_2_3', route_variant='beijing_micro_5d'))


@pytest.mark.parametrize('draft', [
    offer('price_2_3', 'price_4_5'), offer('price_2_3', 'price_2_3'),
    offer('price_low_2_3'), offer('price_2_3', route_variant='beijing_micro_5d'),
    offer(messages=[dict(quote_options=['price_2_3'])]),
    offer(messages=[dict(script_id='price_2_3', text='每人6680元')]),
    offer(messages=[dict(text='整團價格人民幣13,360元。')]),
    offer(messages=[dict(text='每人6,080')]), offer(messages=[dict(text='每人６，６８０元')]),
])
def test_no_unverified_amounts_cross_product_or_duplicate_prices(case, draft):
    assert case.guard.offer_error(case.context, draft)


@pytest.mark.parametrize('event', ['silence_due', 'interaction_due'])
def test_no_scheduled_quote(case, event):
    case.context['event'] = event
    assert case.guard.offer_error(case.context, offer('price_2_3'))
    assert not case.guard.offer_error(case.context, offer(messages=[dict(text='您平時旅遊喜歡逛古鎮嗎？')]))


def test_other_routes_and_incidental_charges(case):
    for key, route in [('price_low_2_3', 'beijing_micro_5d'), ('price_shared_3', 'peach_9d_2027')]:
        assert not case.guard.offer_error(case.context, offer(key, route_variant=route))
    for text in ('單人房差參考人民幣1,100元。', '小費建議每天30元。', '違約賠償人民幣5,000元。'):
        assert not case.guard.offer_error(case.context, offer(messages=[dict(text=text)]))
    assert '6,080' not in json.dumps(case.pkg, ensure_ascii=False)


def test_revision_resets_status(case):
    case.context['profile'].update(party_size=8, jiangnan_fare_exception='custom')
    assert not case.guard.offer_error(case.context, offer('price_4_5', profile={
        'party_size': 5, 'jiangnan_fare_exception': None, 'trip_days': 5}))


@pytest.mark.parametrize('retry', ['correct', 'invalid'])
def test_actual_reception_retry_never_accepts_wrong_band(case, monkeypatch, retry):
    runtime = case.runtime
    wrong = offer('price_6_7')
    right = offer('price_2_3')
    calls = []
    def post(payload, timeout):
        calls.append(payload)
        reply = wrong if retry == 'invalid' or len(calls) == 1 else right
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            'choices': [{'message': {'role': 'assistant', 'content': json.dumps(reply)}}]})
    monkeypatch.setattr(runtime, '_post_with_deadline', post)
    monkeypatch.setattr(runtime.settings, 'reception_route_understanding_enabled', False)
    with tempfile.TemporaryDirectory(dir=HERE) as work:
        root = Path(work)
        for name, path in [('tibet-reception', BACKEND / 'app/reception_v3/skills/tibet-reception/SKILL.md'),
                           ('jiangnan-micro-5d', HERE.parent / 'product/SKILL.md')]:
            (root / name).mkdir()
            shutil.copyfile(path, root / name / 'SKILL.md')
        base = runtime.SkillRegistry
        monkeypatch.setattr(runtime, 'SkillRegistry', lambda *a, **kw: base(*a, root=root, **kw))
        result, logs, _ = runtime.run_agent(case.context)
    assert len(calls) == 2
    first, second = [log for log in logs if log.get('node') == 'reception_v3']
    assert first.get('fare_issue') and 'price_2_3' in first['fare_issue']
    if retry == 'correct':
        assert result['messages'] == right['messages'] and result['action'] == 'reply'
    else:
        assert result['action'] == 'handoff' and result['messages'] == []
