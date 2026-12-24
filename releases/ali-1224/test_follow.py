"""Ali outbound checks against the assembled worker. Synthetic messages and transport only."""
from copy import deepcopy
import json

import httpx
import pytest

from app.reception_v3 import consultation as c, interaction_followup as i, post_quote, runtime


ALI = 'tibet_ali_15d'
OTHER = 'tibet_winter_8d'
BUTTON = '6~9月【阿里大環線+轉山15日】'
BAD_DATES = '您提到的6～9月，這條阿里15天在2027年6/10、7/10、8/10、9/10都有公布出發團期～您想安排在哪個月呢？'
VALUE = '轉山的兩段接駁已包含在團費裡，能把體力留給看神山最美的路段。您是第一次去西藏嗎？'


def scene(quoted=False):
    routes = {key: dict(name=key, aliases=[], version='test', interval_seconds=2, scripts=[],
                         groups={'map': {'text': '介紹', 'assets': []}}, introduction_sequence=['map'],
                         facts=[]) for key in (ALI, OTHER)}
    msgs = [dict(direction='incoming', content=BUTTON, id='ad'),
            dict(direction='outgoing', content='想朝聖還是想近看神山呢？', status='read', id='intro')]
    if quoted:
        msgs.extend([dict(direction='incoming', content='費用多少呢', id='q'),
                     dict(direction='outgoing', content='阿里拼團人民幣¥24,800起／人', status='submitted',
                          id='quote', plan_id='p', post_quote_minutes=5),
                     dict(direction='outgoing', content='方便留下 LINE 嗎？', status='submitted',
                          id='invite', contact_invitation=True, post_quote_contact_invitation=True)])
    return dict(event='interaction_due' if quoted else 'silence_due', now='2026-12-23T12:06:10+00:00',
                route_variant=ALI, profile={}, state={'completed_introductions': [ALI]}, messages=msgs,
                skills=dict(routes=routes, routing={'enabled_route_variants': list(routes)}, common_scripts=[],
                            lead_capture={}, reply={}, material_rules=[], silence={}, handoff={}),
                buffered_questions=[], available_materials=[], material_rules=[], website_facts=[],
                website_version='test')


def reply(text, **extra):
    return runtime.Decision(messages=[dict(text=text, **extra)]).model_dump()


@pytest.mark.parametrize('title', [BUTTON, '6~9月「阿里轉山+北中線15日」'])
@pytest.mark.parametrize('event', ['silence_due', 'interaction_due'])
def test_2339_title_never_becomes_a_date_on_outreach(title, event):
    x = scene()
    x['event'] = event
    x['messages'][0]['content'] = title
    x['profile'] = {'_route_dialogue': {'travel_time': {'start': '2027-06', 'end': '2027-09',
                    'evidence': [{'message_id': 'ad'}]}}}
    before = deepcopy(x)
    view = c.verified_date_context(x)
    assert view['profile']['_route_dialogue']['travel_time']['start'] == ''
    assert view['ali_button_touch']
    assert c.validation_error(reply(BAD_DATES), view)
    assert not c.validation_error(reply('文布南村的湖邊適合慢慢看風景，您對哪一段最感興趣呢？'), view)
    assert not c.validation_error(runtime.Decision(action='wait').model_dump(), view)
    assert x == before


@pytest.mark.parametrize('msg', [
    reply('您選的是６～９月，想幾月走？'), reply('您說六月到九月，想再了解嗎？'),
    reply('6/10開團'), reply('固定每個月10號出發'), reply('團費參考', is_trip_quote=True),
    reply('', script_id='price_06'),
])
def test_button_timed_date_and_quote_repair(msg):
    assert c.validation_error(msg, c.verified_date_context(scene()))


@pytest.mark.parametrize('msg', [
    reply('轉山只走兩天，您對住宿還是體力比較在意呢？'),
    reply('您想安排在哪個月份呢？'), reply('接駁車約需10分鐘。'), reply('', material_rule_id='ali-kora'),
])
def test_button_can_use_highlights_month_question_or_material(msg):
    assert not c.validation_error(msg, c.verified_date_context(scene()))


@pytest.mark.parametrize('change', [
    {'event': 'customer_message'}, {'event': 'introduction_completed'}, {'event': 'intake_due'},
    {'route_variant': OTHER}, {'profile': {'discussion_route': OTHER}}, {'state': {'human_followup': True}},
    {'state': {'post_quote_pending': {'plan_id': 'p'}}}, {'state': {'lead_assist': True}},
    {'buffered_questions': [{'content': '何時出發？'}]},
])
def test_ali_button_advice_is_narrow(change):
    x = scene()
    x.update(change)
    assert not c.verified_date_context(x).get('ali_button_touch')


def test_own_date_or_another_request_keeps_history_in_scope():
    x = scene()
    x['messages'].append(dict(direction='incoming', content='6～9月哪天可以走？', id='real'))
    x['profile'] = {'_route_dialogue': {'travel_time': {'start': '2027-06', 'end': '2027-09',
                    'evidence': [{'message_id': 'real'}]}}}
    view = c.verified_date_context(x)
    assert not view.get('ali_button_touch')
    assert not c.validation_error(reply(BAD_DATES), view)
    assert view['profile'] == x['profile']


@pytest.mark.parametrize('status', sorted(i.DELIVERED))
def test_2338_interaction_after_quote_and_invitation(status):
    x = scene(True)
    x['messages'][-2]['status'] = status
    x['profile']['_departure_check'] = {'route': ALI, 'result': {'status': 'ask_date'}}
    before = deepcopy(x)
    guidance = i.task(x)['instruction']
    assert '團費' in guidance and '接駁' in guidance and '朝聖' not in guidance
    assert not i.validation_error(reply(VALUE), x)
    assert not i.validation_error({'action': 'wait', 'messages': []}, x)
    assert not c.verified_date_context(x).get('ali_button_touch')
    assert x == before


@pytest.mark.parametrize('change', [
    {'status': 'failed'}, {'status': 'draft'}, {'status': 'cancelled'}, {'private': True},
    {'post_quote_minutes': None}, {'content': '稍後再看價格。'}, {'route_variant': OTHER},
    {'contact_invitation': True}, {'direction': 'incoming'},
])
def test_ask_price_or_unsent_draft_cannot_trigger_value(change):
    x = scene(True)
    x['messages'][-2].update(change)
    x['profile']['inquiry_status'] = 'price_asked'
    assert '朝聖' in i.task(x)['instruction']


def test_new_turn_and_unrelated_routes_do_not_inherit_price():
    x = scene(True)
    for change in ({'route_variant': OTHER}, {'profile': {'discussion_route': OTHER}}):
        assert '本輪剛報過' not in i.task({**x, **change})['instruction']
    x['messages'].append(dict(direction='incoming', content='行程是幾天？', id='next'))
    assert '朝聖' in i.task(x)['instruction']


@pytest.mark.parametrize('text', [
    '團費¥24,800，您想看什麼？', '酒店全程都有供氧，您想去西藏嗎？',
    '入住飯店都會供氧，第一次來嗎？', '旅館不會有蹲廁，您喜歡嗎？',
    '您是第一次去西藏嗎？幾人呢？', '純享小團的好處。', '6/10可出發，您看如何？',
    '您覺得住宿怎樣？' * 16,
])
def test_quoted_interaction_checks(text):
    assert i.validation_error(reply(text), scene(True))


def test_clocks_and_lead_policy_keep_their_order():
    x = scene(True)
    s = x['state']
    s.update(interaction_round='q', interaction_policy={'enabled': True, 'minutes': 15, 'revision': 'rev'})
    quote, invite = x['messages'][-2:]
    msgs = x['messages'][:-1]
    assert post_quote.arm(s, {}, msgs, quote['plan_id'], '2026-12-21T15:15:06+00:00')
    i.arm(s, {}, msgs, '2026-12-21T15:15:06+00:00')
    t = '2026-12-21T15:20:06+00:00'
    job = dict(x, messages=msgs, now=t, event='silence_due')
    assert not i.due(s, t) and post_quote.due(job)
    assert i.task(job) is None and not c.verified_date_context(job).get('ali_button_touch')
    post_quote.consume(s)
    s.pop('next_check_at')
    i.arm(s, {}, msgs+[invite], '2026-12-21T15:20:38+00:00')
    assert not i.due(s, '2026-12-21T15:35:37+00:00') and i.due(s, '2026-12-21T15:35:38+00:00')
    i.consume(s)
    i.arm(s, {}, msgs+[invite], '2026-12-21T15:35:39+00:00')
    assert 'interaction_pending' not in s


@pytest.mark.parametrize(('quoted', 'bad', 'corrected'), [
    (False, BAD_DATES, '阿里的湖光和雪山很值得慢慢看，您對哪段風景感興趣呢？'),
    (True, '旅館保證全程供氧。您有去過西藏嗎？', VALUE),
])
def test_existing_single_repair_with_offline_transport(monkeypatch, quoted, bad, corrected):
    x, calls = scene(quoted), []

    def answer(payload, timeout):
        calls.append(payload['messages'])
        msg = {'action': 'reply', 'messages': [{'text': bad if len(calls) == 1 else corrected}]}
        return httpx.Response(200, request=httpx.Request('POST', 'https://example.invalid'),
                              json={'choices': [{'message': {'content': json.dumps(msg)}}],
                                    'usage': {'prompt_tokens': 2, 'completion_tokens': 3}})

    monkeypatch.setattr(runtime, '_post_with_deadline', answer)
    result, _, _ = runtime.run_agent(x)
    assert len(calls) == 2 and [m['text'] for m in result['messages']] == [corrected]
    hint = '本輪剛報過' if quoted else '客人只點過阿里廣告按鈕'
    assert any(m['role'] == 'system' and hint in m['content'] for m in calls[0])
