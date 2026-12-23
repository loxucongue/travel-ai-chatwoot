"""Provider-independent contract tests. No network or customer traffic."""
from copy import deepcopy
import json

import httpx
import pytest

from app import model_transport
from app.config import settings
from app.reception_v3 import runtime, service


LINE = 'peach_9d_2027'
ITEM = 'peach_followup'
PHOTO = 'special-approved-photo'


def case(route=LINE, event='silence_due'):
    routes = {key: {'name': key, 'aliases': [], 'version': 'test', 'interval_seconds': 2,
                    'scripts': [], 'groups': {'map': {'text': '介紹', 'assets': []}},
                    'introduction_sequence': ['map'], 'facts': []}
              for key in (LINE, service.ALI)}
    rule = {'enabled': True, 'purpose': 'followup', 'id': ITEM, 'asset_keys': [PHOTO],
            'route_variants': [LINE], 'approved_text': '與您分享一張春天的照片。', 'any_labels': []}
    return {'event': event, 'route_variant': route, 'messages': [], 'profile': {}, 'state': {},
            'skills': {'routes': routes, 'reply': {}, 'lead_capture': {}, 'common_scripts': [],
                       'silence': {'material_selection': 'configured_rules'}, 'material_rules': [rule],
                       'routing': {'enabled_route_variants': list(routes)}, 'handoff': {}},
            'website_facts': [], 'website_version': 'test', 'available_materials': [],
            'material_rules': [deepcopy(rule)] if route == LINE else []}


def reply(**fields):
    return {'content': json.dumps(fields, ensure_ascii=False)}


@pytest.fixture
def gateway(monkeypatch):
    requests, responses = [], []
    monkeypatch.setattr(settings, 'reception_route_understanding_enabled', False)
    monkeypatch.setattr(settings, 'model_fallback_provider', 'bailian')
    monkeypatch.setattr(settings, 'gemini_model', 'qwen-plus')

    def post(payload, timeout):
        secondary = model_transport._gemini_payload(payload)
        assert secondary['model'] == 'qwen-plus'
        for key in ('messages', 'tools', 'tool_choice', 'response_format'):
            assert secondary[key] == payload[key]
        requests.append(deepcopy(payload['messages']))
        return httpx.Response(200, request=httpx.Request('POST', 'https://test.invalid'), json={
            'choices': [{'message': responses.pop(0)}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 5}})

    monkeypatch.setattr(runtime, '_post_with_deadline', post)
    return requests, responses


@pytest.mark.parametrize('recommend', [False, True])
def test_2378_repair_without_guessing_party_or_selecting_route(gateway, recommend):
    requests, responses = gateway
    ctx = case('', 'customer_message')
    ctx['messages'] = [{'direction': 'incoming', 'content': text}
                       for text in ('6~9月「阿里轉山+北中線15日」', '4人以上~想了解西藏包團行程')]
    text = '您想了解阿里這條線的包團嗎？' if not recommend else '您可以先看看阿里15日。'
    responses.extend([reply(route_choice='recommend', messages=[{'text': text}]),
                      reply(route_choice='recommend' if recommend else 'unchanged',
                            profile={'discussion_route': service.ALI} if recommend else {},
                            messages=[{'text': text}])])
    decision, _, _ = runtime.run_agent(ctx)
    assert len(requests) == 2
    assert 'profile.discussion_route' in requests[1][-1]['content']
    assert '人数下限' in requests[1][-1]['content'] and service.ALI in requests[1][-1]['content']
    assert requests[1][-2]['role'] == 'assistant' and requests[1][-1]['role'] == 'user'
    assert 'party_size' not in decision['profile'] and not decision['route_variant']
    assert decision['profile'].get('discussion_route') == (service.ALI if recommend else None)
    assert decision['messages'][0]['text'] == text


@pytest.mark.parametrize('bad', [
    [{'asset_keys': [PHOTO]}],
    [{'asset_keys': ['foreign'], 'text': '與您分享一張春天的照片。'}],
    [{'material_rule_id': 'missing'}],
    [{'material_rule_id': ITEM, 'script_id': 'price'}],
    [{'material_rule_id': ITEM}, {'quote_options': ['price-test']}],
    [{'material_rule_id': ITEM, 'is_trip_quote': True}],
    [{'material_rule_id': ITEM, 'route': service.ALI}],
    [{'material_rule_id': ITEM, 'asset_keys': [PHOTO], 'text': '不符的說明'}],
])
def test_repair_once_with_authorized_material_list(gateway, bad):
    requests, responses = gateway
    ctx = case()
    responses.extend([reply(messages=bad), reply(messages=[{'material_rule_id': ITEM}])])
    decision, _, _ = runtime.run_agent(ctx)
    assert len(requests) == 2 and ITEM in requests[1][-1]['content']
    assert 'material_rule_id' in requests[1][-1]['content']
    assert 'available_image_count' in str(requests[0]) and PHOTO not in str(requests[0])
    assert ctx['material_rules'][0]['asset_keys'] == [PHOTO]
    assert not decision['messages'][0]['asset_keys'] and decision['messages'][0]['material_rule_id'] == ITEM


def test_repeated_bad_reference_is_not_released(gateway):
    requests, responses = gateway
    responses.extend([reply(messages=[{'material_rule_id': 'not-available'}])] * 2)
    with pytest.raises(runtime.EvaluationCallError, match='followup_requires_material_rule'):
        runtime.run_agent(case())
    assert len(requests) == 2


@pytest.mark.parametrize('message', [
    {'asset_keys': [PHOTO], 'text': '與您分享一張春天的照片。'},
    {'script_id': ITEM},
    {'material_rule_id': ITEM, 'text': '原創的本輪說明'},
    {'text': '您比較想了解住宿還是交通呢？'},
])
def test_do_not_rewrite_legacy_recoverable_or_text_decisions(gateway, message):
    requests, responses = gateway
    responses.append(reply(messages=[message]))
    decision, _, _ = runtime.run_agent(case())
    assert len(requests) == 1 and decision['messages'] == [runtime.Message(**message).model_dump()]


@pytest.mark.parametrize('alias, checkpoint', [
    (service.RULE, ''), ('followup_kora', ''), ('followup_kora', 'quote_wait')])
def test_ali_daily_alias_keeps_both_original_images_for_service(gateway, alias, checkpoint):
    requests, responses = gateway
    ctx = case(service.ALI)
    ctx['skills']['routes'][service.ALI]['followup_policy'] = {
        'enabled': True, 'checkpoints': {'daily': 1440, 'quote_wait': 180}, 'daily_sequence': ['followup_kora']}
    rule = {'enabled': True, 'purpose': 'followup', 'id': service.RULE, 'asset_keys': list(service.PICTURES),
            'route_variants': [service.ALI], 'approved_text': '轉山特色', 'any_labels': []}
    ctx['skills']['material_rules'] = [{**rule, 'kora_captions': list(service.CAPTIONS)}]
    ctx['material_rules'] = [rule]
    msg = {'script_id': alias, 'asset_keys': list(service.PICTURES), 'text': '轉山特色'}
    initial = msg if alias == service.RULE else {'script_id': alias}
    responses.extend([reply(messages=[initial], followup_checkpoint=checkpoint),
                      reply(messages=[msg], followup_checkpoint='daily')])
    decision, _, _ = runtime.run_agent(ctx)
    assert len(requests) == 2 and 'followup_checkpoint' in requests[1][-1]['content']
    assert decision['messages'] == [runtime.Message(**msg).model_dump()]


def test_cross_route_script_repair(gateway):
    requests, responses = gateway
    ctx = case()
    ctx['skills']['routes'][service.ALI]['groups']['ali_only'] = {'text': '阿里', 'assets': []}
    responses.extend([reply(messages=[{'script_id': 'ali_only'}]), reply(action='wait')])
    decision, _, _ = runtime.run_agent(ctx)
    assert 'followup_cross_route_script' in requests[1][-1]['content'] and decision['action'] == 'wait'


def test_customer_and_reference_preview_inputs_are_unchanged():
    ctx = case(LINE, 'customer_message')
    decision = runtime.Decision(messages=[{'asset_keys': ['map']}]).model_dump()
    assert runtime._followup_reference_view(decision, ctx) is decision
    ctx['event'] = 'silence_due'
    ctx['skills']['routes'][LINE]['followup_policy'] = {
        'enabled': True, 'checkpoints': {'preview': 60}, 'reference_preview_checkpoints': ['preview']}
    ctx['state'] = {'route_checkpoint': 'preview'}
    decision.update(route_choice='recommend', profile={'discussion_route':service.ALI})
    assert runtime._followup_reference_view(decision, ctx) is decision
