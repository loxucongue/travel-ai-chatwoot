"""Run against ALI_TEST_BACKEND. Campaign fixtures use approved local sample bytes, no sends."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ali-1222'))
import test_campaign as campaign


s = campaign.service
ALI, MAP = s.ALI, s.PICTURES[0]
CUSTOMER = '謝謝你給這麼好的一個文化的詳細解說\n請問你們的天數轉山的天數\n還有可團出日期'
ANSWER = '全程15天，第7、8天安排兩天精華轉山。2027年5～10月，每月10號出發。'


@pytest.fixture
def case(monkeypatch):
    q = campaign.case.__wrapped__(monkeypatch)
    monkeypatch.setattr(s, 'compile_skills', lambda db: q.bundle)
    q.question = dict(id='2398-a', content=CUSTOMER, direction='incoming', content_type='text')
    q.row.messages.append(q.question)
    q.original = deepcopy(q.bundle)
    q.dialogue = dict(intent='inquire', has_question=True, selected_route='', discussed_routes=[ALI],
                      answer_topics=['departure', 'itinerary'], travel_time=dict(task='check_departures'),
                      evidence=[dict(message_id=q.question['id'], quote=CUSTOMER)])
    q.context = dict(event='customer_message', now=q.row.virtual_now, route_variant=ALI, skills=q.bundle,
                     profile={}, state=s.state(q.row), messages=q.row.messages, buffered_questions=[q.question],
                     route_understanding=q.dialogue, available_materials=deepcopy(list(q.assets.values())))
    q.decision = campaign.decision([dict(text=ANSWER)], followup_checkpoint='')
    return q


def render(q):
    return s.parts_for(None, q.row, q.bundle, q.decision, followup_context=q.context)[1]


def plan(q, stale=False):
    log = dict(node='route_understanding', status='completed', interpretation=q.dialogue,
               customer_message_ids=['old' if stale else q.question['id']])
    snapshot = {k:v for k,v in q.context.items() if k != 'route_understanding'}
    run = SimpleNamespace(id=2398, trace={'logs':[log]}, input_snapshot=snapshot)
    s.apply_decision(None, q.row, run, q.bundle, q.decision)
    return [p for p in q.row.messages if p.get('status') == 'draft']


def only_answer(parts):
    assert parts == [{'content':ANSWER, 'content_type':'text'}]


def test_2398_plan_then_daily(case):
    text, picture = plan(case)
    assert text['content'] == ANSWER and picture['kora_answer_map']
    assert picture['asset_key'] == MAP and picture['media_hash'] == s.PICTURE_HASHES[MAP]
    assert not picture.get('material_rule_id') and not picture.get('proactive')
    for part in (text, picture):
        assert not s.skip_revoked_contact(None, case.row, part)
        s.complete_delivery(case.row, part['id'], 'simulated_delivered')
    assert not s.state(case.row).get('daily_last_touch_at')
    only_answer(render(case))
    available = list(case.assets.values())
    context = dict(route_variant=ALI, skills=deepcopy(case.bundle), messages=case.row.messages,
                   available_materials=available, material_rules=campaign.eligible_rules(
                       case.bundle, available, ALI, [], 'silence_due', case.row.messages))
    s._ali_skip_used_map(context)
    policy = context['skills']['routes'][ALI]['followup_policy']
    assert policy['daily_sequence'][0] == 'followup_read'
    assert s.RULE not in {r['id'] for r in context['material_rules']}
    assert case.bundle == case.original
    with pytest.raises(campaign.DecisionContractError):
        campaign.parts(case)
    next_rule = ALI + '_followup_read'
    next_parts = campaign.parts(case, [dict(material_rule_id=next_rule)])
    assert next_parts and all(p['material_rule_id'] == next_rule for p in next_parts)
    assert all(p.get('asset_key') != MAP for p in next_parts)
    case.row.messages.extend(dict(**p, status='sent', direction='outgoing') for p in next_parts)
    with pytest.raises(campaign.DecisionContractError):
        campaign.parts(case, [dict(material_rule_id=next_rule)])


@pytest.mark.parametrize('question', ['轉山走幾天？', '轉山路線圖可以看看嗎？', '轉山接駁怎麼走？',
                                      '轉山每天走幾公里？', '转山走法和天数呢？'])
def test_single_map_even_with_model_asset_copy(case, question):
    case.question['content'] = question
    case.assets['copy'] = {**case.assets[MAP], 'key':'copy'}
    case.decision['messages'][0]['asset_keys'] = ['copy', MAP]
    text, picture = render(case)
    assert text['content'] == ANSWER and picture['asset_key'] == MAP and picture['kora_answer_map']


@pytest.mark.parametrize('question', ['轉山要幾天？不用給我圖片', '請問轉山幾天，只要文字',
                                      '转山几天？不用发图', '轉山要多久？文字說明即可', '轉山幾天？圖就不用了'])
def test_explicit_text_only_preference(case, question):
    case.question['content'] = question
    case.decision['messages'][0]['asset_keys'] = [MAP]
    only_answer(render(case))


@pytest.mark.parametrize('question', ['6~9月【阿里大環線+轉山15日】', '不想轉山，能看看路線嗎？',
                                      '轉山費用多少？', '幾號出發？', '羊年轉湖有什麼意義？', '轉山有氧氣嗎？'])
def test_not_every_ali_question(case, question):
    case.question['content'] = question
    only_answer(render(case))


def test_no_stale_inference(case):
    case.row.memory['_route_dialogue'] = dict(case.dialogue, generation=case.row.generation, run_id=19)
    assert [p.get('content') for p in plan(case, stale=True)] == [ANSWER]


@pytest.mark.parametrize('mode', ['foreign', 'handoff', 'opt_out', 'human', 'human_followup', 'ambiguous',
                                  'unsupported', 'private', 'event', 'lead', 'rejected', 'comparison'])
def test_scope(case, mode):
    if mode == 'foreign':
        route = 'tibet_overview_10d'
        case.decision['route_variant'] = case.row.controls['route_variant'] = route
    elif mode == 'handoff':
        case.decision['action'] = 'handoff'
    elif mode == 'opt_out':
        case.decision['opt_out'] = True
    elif mode == 'human':
        case.row.controls['human'] = True
    elif mode == 'human_followup':
        case.row.controls['human_followup'] = {'enabled':True}
    elif mode == 'ambiguous':
        case.dialogue['intent'] = 'ambiguous'
    elif mode == 'unsupported':
        case.context.pop('route_understanding')
    elif mode == 'private':
        case.question['private'] = True
    elif mode == 'event':
        case.context['event'] = 'interaction_due'
    elif mode == 'lead':
        case.decision['notify_contact'] = True
    elif mode == 'rejected':
        case.dialogue['intent'] = 'decline'
    elif mode == 'comparison':
        case.dialogue['discussed_routes'].append('tibet_overview_10d')
    only_answer(render(case))


@pytest.mark.parametrize('status', ['read', 'submitted', 'sent', 'delivered', 'simulated_delivered',
                                    'draft', 'submission_unknown', 'unknown', 'submitting'])
@pytest.mark.parametrize('identity', ['asset_key', 'media_id', 'media_hash'])
def test_existing_delivery_or_uncertain(case, status, identity):
    case.row.messages.append(dict(status=status, direction='outgoing',
                                  **{identity:MAP if identity == 'asset_key' else case.assets[MAP][identity]}))
    case.decision['messages'][0]['asset_keys'] = [MAP]
    only_answer(render(case))


@pytest.mark.parametrize('status', ['draft', 'submitting', 'submission_unknown', 'unknown', 'sent'])
def test_alias_prevents_first_campaign_and_immediate_reuse(case, status):
    case.assets['legacy'] = {**case.assets[MAP], 'key': 'legacy'}
    case.row.messages.append(dict(status=status, direction='outgoing', asset_key='legacy'))
    only_answer(render(case))
    with pytest.raises(campaign.DecisionContractError):
        campaign.parts(case)


def test_original_context_and_unrelated_plans_survive(case):
    plan_messages = [dict(text='轉山分兩天喔～'), dict(text='出發日是每月10日。')]
    case.decision = campaign.decision(plan_messages, followup_checkpoint='')
    text, picture, calendar = plan(case)
    s.complete_delivery(case.row, text['id'], 'simulated_delivered')
    case.catalog[MAP].metadata_json['review_state'] = 'pending'
    assert s.skip_revoked_contact(None, case.row, picture)
    assert case.row.messages[-1]['id'] == calendar['id'] and case.row.messages[-1]['status'] == 'draft'
    s.complete_delivery(case.row, calendar['id'], 'simulated_delivered')
    assert case.row.messages[-1]['status'] == 'simulated_delivered'
    assert case.bundle == case.original


def test_failed_or_cancelled_map_does_not_use_up_asset(case):
    case.row.messages.extend(dict(status=status, direction='outgoing', asset_key=MAP)
                             for status in ('failed','cancelled'))
    assert render(case)[1]['asset_key'] == MAP
    assert len(campaign.parts(case)) == 5


def test_may_not_run_campaign_as_direct_answer(case):
    case.decision = campaign.decision([dict(material_rule_id=s.RULE)])
    with pytest.raises(campaign.DecisionContractError, match='material_rule_not_eligible'):
        render(case)


@pytest.mark.parametrize('mode', ['missing', 'pending', 'disabled', 'unapproved', 'moved', 'hash', 'bound',
                                  'labels', 'wrong_tenant', 'withdrawn', 'unreadable', 'other_route'])
@pytest.mark.parametrize('in_queue', [False, True])
def test_revoked_before_render_and_again_before_send(case, monkeypatch, mode, in_queue):
    if in_queue:
        text, picture = plan(case)
        s.complete_delivery(case.row, text['id'], 'simulated_delivered')
    asset = case.catalog[MAP]
    rule = next(r for r in case.bundle['material_rules'] if r['id'] == s.RULE)
    if mode == 'missing':
        del case.assets[MAP]
    elif mode == 'pending':
        asset.metadata_json['review_state'] = 'pending'
    elif mode == 'disabled':
        rule['enabled'] = False
    elif mode == 'unapproved':
        asset.metadata_json['live_approved'] = False
    elif mode == 'moved':
        asset.metadata_json['stored_media_id'] += 10
    elif mode == 'hash':
        asset.file_hash = 'changed'
    elif mode == 'bound':
        case.assets[MAP]['media_hash'] = 'changed'
    elif mode == 'labels':
        rule['any_labels'] = ['not-granted']
    elif mode == 'wrong_tenant':
        case.row.inbox_binding_id += 1
    elif mode == 'withdrawn':
        asset.available = False
    elif mode == 'unreadable':
        def missing(*args):
            raise OSError('file moved')
        monkeypatch.setattr(s, 'resolve_materials', missing)
    elif mode == 'other_route':
        case.assets[MAP]['routes'] = ['tibet_overview_10d']
    if in_queue:
        assert s.skip_revoked_contact(None, case.row, picture)
        assert case.row.messages[-1]['status'] == 'cancelled'
        assert not case.row.messages[-1].get('confirmed_at')
        assert case.row.messages[-2]['status'] == 'simulated_delivered'
        assert not s.state(case.row)['delivery_due_at']
    else:
        case.decision['messages'][0]['asset_keys'] = [MAP]
        only_answer(render(case))


def test_human_interruption_after_text_stops_map_and_reminders(case):
    text, picture = plan(case)
    s.complete_delivery(case.row, text['id'], 'simulated_delivered')
    case.row.controls['human'] = True
    s.control(case.row, 'stop')
    assert case.row.messages[-1]['status'] == 'cancelled' and not s.state(case.row).get('next_check_at')
    assert not s._ali_daily_allowed(case.row, case.bundle['silence'])


def test_outgoing_daily_then_incoming_question(case):
    sequence = campaign.parts(case)
    assert [p.get('asset_key') for p in sequence] == [None, MAP, None, s.PICTURES[1], None]
    case.row.messages.extend(dict(**p, status='read', direction='outgoing') for p in sequence)
    only_answer(render(case))
