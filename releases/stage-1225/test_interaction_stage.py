"""Synthetic 1.0 scheduled turns. No network, writes or customer deliveries."""
from copy import deepcopy
import json

import httpx
import pytest

from app.config import settings
from app.reception_v3 import consultation, interaction_followup as interaction, route_choice, runtime


SELECTED = 'peach_11d_2027'
DISCUSSED = 'tibet_overview_10d'
ALI = 'tibet_ali_15d'
LIGHT = '沿途可以看雪山和湖泊，您比較想在哪一種風景前多停留一下呢？'


def scene():
    routes = {key: dict(name=key, aliases=[], version='test', interval_seconds=2, scripts=[],
                        groups={'map': {'text': '介紹', 'assets': []}}, introduction_sequence=['map'],
                        facts=[]) for key in (SELECTED, DISCUSSED, ALI)}
    return dict(
        event='interaction_due', now='2026-12-25T09:15:00+08:00', route_variant=SELECTED,
        profile={'discussion_route': DISCUSSED}, state={'completed_introductions': [SELECTED]},
        messages=[dict(id='in', direction='incoming', content='想看沿途的景色'),
                  dict(id='out', direction='outgoing', content='另外也有一條10天的走法。', status='read')],
        skills=dict(routes=routes, routing={'enabled_route_variants': list(routes)}, common_scripts=[],
                    lead_capture={}, reply={}, material_rules=[], silence={}, handoff={}),
        website_facts=[], website_version='test', available_materials=[], material_rules=[], buffered_questions=[])


def answer(text=LIGHT, **extra):
    return runtime.Decision(messages=[dict(text=text)], **extra).model_dump()


def test_original_and_discussion_are_readonly():
    ctx = scene()
    old = deepcopy(ctx)
    for hint in (interaction.task(ctx)['instruction'], interaction.repair_hint(ctx)):
        for item in ('route_variant=' + SELECTED, 'discussion_route=' + DISCUSSED,
                     'route_choice=unchanged', 'action=reply', '100字', 'action=wait', 'messages=[]'):
            assert item in hint
    for d in [answer(), answer(route_variant=SELECTED), runtime.Decision(action='wait').model_dump()]:
        assert not interaction.validation_error(d, ctx)
        assert not route_choice.choice_error(d, ctx)
        assert not consultation.validation_error(d, ctx)
    assert old == ctx


@pytest.mark.parametrize('change', [
    {'route_choice': 'recommend', 'route_variant': DISCUSSED},
    {'route_choice': 'recommend', 'profile': {'discussion_route': DISCUSSED}},
    {'route_choice': 'selected', 'route_variant': SELECTED},
    {'route_variant': DISCUSSED}, {'profile': {'discussion_route': ALI}},
    {'profile': {'everest_preference': 'avoid'}}, {'start_introduction': True},
    {'reference_introduction_route': SELECTED}, {'notify_contact': True},
    {'action': 'wait'}, {'action': 'queue'}, {'action': 'handoff'}, {'opt_out': True},
])
def test_rejects_changes_or_wait_with_text(change):
    assert interaction.validation_error(answer(**change), scene())


@pytest.mark.parametrize('messages', [
    [], [{'text': ''}], [{'text': '  ？'}], [{'text': '謝謝。'}],
    [{'text': '您去過嗎？喜歡哪一段？'}], [{'text': LIGHT}, {'text': LIGHT}],
    [{'text': '景' * 100 + '？'}], [{'text': LIGHT, 'asset_keys': ['a']}],
    [{'text': LIGHT, 'script_id': 'q'}], [{'text': LIGHT, 'quote_options': ['q']}],
    [{'text': LIGHT, 'material_rule_id': 'r'}], [{'text': LIGHT, 'is_trip_quote': True}],
    [{'text': LIGHT, 'purpose': 'contact_invitation'}], [{'text': LIGHT, 'alternative_offer_route': ALI}],
])
def test_one_short_plain_question_only(messages):
    d = runtime.Decision(messages=messages).model_dump()
    assert interaction.validation_error(d, scene())
    assert not interaction.validation_error(answer('景' * 99 + '？'), scene())


@pytest.mark.parametrize('count', ['兩人', '2人', '１ 位！', '两个人'])
def test_latest_party_answer_uses_preference_even_after_an_invitation(count):
    ctx = scene()
    ctx['messages'][0]['content'] = count
    ctx['messages'] += [dict(id='i', direction='outgoing', status='submitted',
                             content='方便留聯絡方式嗎？', contact_invitation=True),
                        dict(id='p', direction='incoming', private=True, content='內部註記')]
    hint = interaction.task(ctx)['instruction']
    assert '剛回覆人數' in hint and '旅行偏好' in hint
    for topic in ('party', 'departure'):
        d = runtime.Decision(messages=[dict(text='想幾月出發呢？', question_topic=topic)]).model_dump()
        assert interaction.validation_error(d, ctx)
    assert not interaction.validation_error(answer(), ctx)


def test_evidence_has_to_belong_to_this_turn():
    ctx = scene()
    ctx['messages'][0]['content'] = '我們夫妻去'
    ctx['profile']['_party_evidence'] = {'message_id': 'in', 'kind': 'actual'}
    assert interaction._recent_party_reply(ctx)
    ctx['messages'].append(dict(id='later', direction='incoming', content='想看湖'))
    assert not interaction._recent_party_reply(ctx)
    ctx['messages'][-1]['content'] = '4-6人的林芝+拉薩+珠峰10日'
    assert not interaction._recent_party_reply(ctx)


def test_unknown_routes_and_untrusted_values_not_interpolated():
    ctx = scene()
    ctx.update(route_variant='', profile={'discussion_route': 'unlisted-route'})
    for hint in (interaction.task(ctx)['instruction'], interaction.repair_hint(ctx)):
        assert 'unlisted-route' not in hint and '未確認' in hint
    assert not interaction.validation_error(answer(), ctx)


@pytest.mark.parametrize('event', ['silence_due', 'customer_message', 'introduction_completed'])
def test_does_not_intercept_other_events(event):
    ctx = dict(scene(), event=event)
    assert not interaction.task(ctx) and not interaction.repair_hint(ctx)
    assert not interaction.validation_error(answer('收到。', route_choice='recommend'), ctx)


def test_prior_ali_rules_and_delivered_question_deduplication_still_apply():
    ctx = scene()
    ctx['profile']['discussion_route'] = ALI
    assert '導遊全程陪走' in interaction.task(ctx)['instruction']
    assert interaction.validation_error(answer('您平常有健走的習慣嗎？'), ctx)
    ctx['messages'][-1]['content'] = LIGHT
    assert consultation.validation_error(answer(), ctx)
    ctx['messages'][-1]['status'] = 'failed'
    assert not consultation.validation_error(answer(), ctx)


@pytest.mark.parametrize('profile,state', [
    ({'contact_value': 'synthetic'}, {}), ({'contact_status': 'provided'}, {}),
    ({'contact_status': 'attachment_pending_verification'}, {}), ({}, {'opt_out': True}),
    ({}, {'human_followup': True}), ({}, {'interaction_appointment': True}),
    ({}, {'handoff': True}), ({}, {'lead_assist': True}),
])
def test_closed_interaction_cannot_be_reopened_by_a_valid_question(profile, state):
    ctx = dict(scene(), profile=profile, state=state)
    assert interaction.validation_error(answer(), ctx)
    assert not interaction.validation_error(runtime.Decision(action='wait').model_dump(), ctx)


@pytest.mark.parametrize('text', [
    '方便留下LINE嗎？', '請問您的微信是？', '有 WhatsApp 嗎？', '您有其他聯絡方式嗎？',
    '方便發一下 QR code 嗎？', '您可否給我二維碼？', '團費人民幣12,880元，您想幾月去？',
])
def test_unlabeled_invitation_or_price_is_not_a_preference_question(text):
    ctx = scene()
    ctx['profile']['contact_capture_declined'] = True
    assert interaction.eligible(ctx['state'], ctx['profile'])
    assert interaction.validation_error(answer(text), ctx)
    assert not interaction.validation_error(answer(), ctx)


def run_drafts(monkeypatch, ctx, first, corrected):
    seen = []
    monkeypatch.setattr(settings, 'reception_route_understanding_enabled', False)
    responses = iter([first, corrected])

    def respond(payload, timeout):
        seen.append(deepcopy(payload['messages']))
        return httpx.Response(200, request=httpx.Request('POST', 'https://test.invalid'),
                              json={'choices': [{'message': {'content': json.dumps(next(responses))}}],
                                    'usage': {'prompt_tokens': 10, 'completion_tokens': 5}})

    monkeypatch.setattr(runtime, '_post_with_deadline', respond)
    decision, logs, _ = runtime.run_agent(ctx)
    assert len(seen) == 2
    assert interaction.repair_hint(ctx) in seen[1][-1]['content']
    return decision, logs


@pytest.mark.parametrize('invalid', [
    dict(action='reply', messages=[dict(text=LIGHT), dict(text=LIGHT)]),
    dict(action='reply', messages=[dict(text='景' * 100 + '？')]),
    dict(action='reply', messages=[dict(text='方便留 LINE 嗎？')]),
    dict(action='reply', messages=[dict(text=LIGHT, purpose='contact_invitation')]),
    dict(action='wait', messages=[dict(text=LIGHT)]),
    dict(action='reply', opt_out=True, messages=[dict(text=LIGHT)]),
    dict(action='reply', messages=[dict(text=LIGHT, asset_keys=['unapproved'])]),
])
def test_two_invalid_drafts_end_in_auditable_wait(monkeypatch, invalid):
    ctx = scene()
    ctx['profile']['contact_capture_declined'] = True
    first = dict(route_choice='recommend', route_variant=DISCUSSED, messages=[dict(text=LIGHT)])
    decision, logs = run_drafts(monkeypatch, ctx, first, invalid)
    assert logs[-1]['status'] == 'invalid_interaction' and logs[-1]['skipped']
    assert logs[-1]['error_code']
    assert decision['action'] == 'wait' and not decision['messages']
    assert decision['reason'] == 'interaction_rejected_after_repair'
    assert decision['route_choice'] == 'unchanged' and not decision['profile']
    assert ctx['profile']['contact_capture_declined']


@pytest.mark.parametrize('first,corrected', [
    (dict(route_choice='recommend', route_variant=DISCUSSED, messages=[dict(text=LIGHT)]),
     dict(action='reply', messages=[dict(text=LIGHT)])),
    (dict(route_choice='recommend', profile={'discussion_route': DISCUSSED}, messages=[dict(text=LIGHT)]),
     dict(action='wait', messages=[])),
    (dict(action='reply', messages=[dict(text='景' * 100 + '？')]), dict(action='wait', messages=[])),
])
def test_runtime_repair_is_event_specific(monkeypatch, first, corrected):
    ctx = scene()
    decision, _ = run_drafts(monkeypatch, ctx, first, corrected)
    assert decision['action'] == corrected['action'] and decision['route_choice'] == 'unchanged'
    assert decision['route_variant'] in ('', SELECTED)
    assert [m['text'] for m in decision['messages']] == [m['text'] for m in corrected['messages']]
    assert not interaction.validation_error(decision, ctx)
    assert not route_choice.choice_error(decision, ctx)
    assert ctx['route_variant'] == SELECTED and ctx['profile']['discussion_route'] == DISCUSSED
