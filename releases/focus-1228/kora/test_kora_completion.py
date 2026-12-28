"""ALI_TEST_BACKEND must point at the assembled worker. No network or customer writes."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'ali-1222'))
import test_campaign as campaign


s = campaign.service
ALI = s.ALI
# Production #2453 / run 19829. The model returned this text without any IDs or assets.
OPENER = '對了！一定要跟您分享我們轉山最大的特色～\n一團最多6位，導遊能照顧到每一位。\n更特別的是，我們用兩天走完轉山的「精華路段」！'


@pytest.fixture
def case(monkeypatch):
    q = campaign.case.__wrapped__(monkeypatch)
    monkeypatch.setattr(s, 'compile_skills', lambda db: q.bundle)
    q.bundle['silence']['live_enabled'] = True
    q.row.controls['v3'].pop('route_checkpoint')
    q.row.controls['v3'].update(introduction_route=ALI, pending_event='introduction_completed')
    q.row.messages = [dict(id='entry', direction='incoming', content_type='text', content='6~9月 【阿里大環線+轉山15日】',
                           created_at=q.row.virtual_now),
                      dict(id='intro', direction='outgoing', content_type='text', status='sent', v3_kind='introduction',
                           content='我們接待港澳台及海外旅客，純玩無購物，無購物約定及違規賠償人民幣5,000元會寫在合約裡。',
                           created_at=q.row.virtual_now)]
    q.context = dict(event='introduction_completed', now=q.row.virtual_now, route_variant=ALI,
                     buffered_questions=[], messages=deepcopy(q.row.messages), profile={}, state=s.state(q.row),
                     skills=deepcopy(q.bundle), available_materials=deepcopy(list(q.assets.values())))
    q.decision = campaign.decision([dict(text=OPENER)], followup_checkpoint='')
    return q


def render(q):
    return s.parts_for(None, q.row, q.bundle, q.decision, followup_context=q.context)[1]


def apply(q):
    run = SimpleNamespace(id=19829, trace={}, input_snapshot=q.context)
    s.apply_decision(None, q.row, run, q.bundle, q.decision)
    return [m for m in q.row.messages if m.get('status') == 'draft']


def exact_plan(parts):
    assert [p['content_type'] for p in parts] == ['text', 'image', 'text', 'image', 'text']
    assert [p['content'] for p in parts[::2]] == s.CAPTIONS
    assert [p['asset_key'] for p in parts[1::2]] == s.PICTURES
    assert {p['asset_key']: p['media_hash'] for p in parts[1::2]} == s.PICTURE_HASHES
    assert all(p['kora_series'] and p['kora_completion'] and p['material_rule_id'] == s.RULE
               and not p.get('proactive') and not p.get('interaction_touch') for p in parts)
    assert parts[-1]['question_topic'] == 'concern'


@pytest.mark.parametrize('message', [
    dict(text=OPENER), dict(text=s.CAPTIONS[0]),
    dict(text=OPENER.replace('6位', '六人').replace('兩天', '2天').replace('照顧到', '照顧')),
    dict(script_id='followup_kora'), dict(material_rule_id=s.RULE),
    dict(text=OPENER, asset_keys=s.PICTURES)])
def test_verified_completion_reference(case, message):
    case.decision = campaign.decision([message], followup_checkpoint='')
    exact_plan(render(case))


def test_2453_round_then_daily_deduplication(case):
    original = deepcopy(case.decision)
    parts = apply(case)
    exact_plan(parts)
    assert len({p['plan_id'] for p in parts}) == 1
    assert case.decision == original
    for part in parts:
        assert not s.skip_revoked_contact(None, case.row, part)
        s.complete_delivery(case.row, part['id'], 'simulated_delivered')
    value = s.state(case.row)
    assert not value.get('daily_last_touch_at') and not value.get('interaction_pending')
    assert not value.get('delivery_kind') and value.get('silence_step') == 0
    assert not render(case)
    with pytest.raises(campaign.DecisionContractError):
        campaign.parts(case)
    # The following eligible theme is unaffected.
    next_rule = case.bundle['material_rules'][1]
    next_parts = campaign.parts(case, [dict(material_rule_id=next_rule['id'])])
    assert next_parts[0]['content'] == next_rule['approved_text']
    assert not any(p.get('asset_key') in s.PICTURES for p in next_parts)


@pytest.mark.parametrize('after', range(5))
def test_incoming_cancels_remaining_delivery(case, after):
    parts = apply(case)
    exact_plan(parts)
    for part in parts[:after]:
        s.complete_delivery(case.row, part['id'], 'simulated_delivered')
    s.add_message(None, case.row, '六月費用多少呢？', 'interjection')
    assert [m['status'] for m in case.row.messages if m.get('run_id') == 19829] == (
        ['simulated_delivered'] * after + ['cancelled'] * (5 - after))
    value = s.state(case.row)
    assert value['pending_event'] == 'customer_message' and value['buffered_questions'] == ['interjection']
    assert not value.get('delivery_kind') and not value.get('delivery_due_at')


@pytest.mark.parametrize('event', ['customer_message', 'interaction_due'])
def test_never_expand_other_turns(case, event):
    case.context['event'] = event
    assert render(case) == [dict(content=OPENER, content_type='text')]


@pytest.mark.parametrize('message', [
    dict(text=OPENER + '\n六月團費為人民幣¥24,800。'),
    dict(text='轉山兩天，頭尾有接駁車。'), dict(text='您比較想了解轉山還是湖泊呢？'),
    dict(text=OPENER.replace('6位', '8位')), dict(text=OPENER.replace('兩天', '三天')),
    dict(text=OPENER + '您有興趣嗎？'), dict(text=OPENER, question_topic='party')])
def test_preserve_non_campaign_content(case, message):
    case.decision = campaign.decision([message], followup_checkpoint='')
    parts = render(case)
    assert [p['content'] for p in parts] == [message['text']]
    assert not any(p.get('kora_series') for p in parts)


def test_preserve_additional_answer_and_buffered_questions(case):
    case.decision['messages'] += campaign.decision([dict(text='六月出發團費為人民幣¥24,800。')])['messages']
    assert [p['content'] for p in render(case)] == [m['text'] for m in case.decision['messages']]
    case.decision['messages'].pop()
    case.context['buffered_questions'] = [case.row.messages[0]]
    assert [p['content'] for p in render(case)] == [OPENER]


@pytest.mark.parametrize('mode', ['live_off', 'paused', 'operator', 'private', 'capture', 'role', 'rebound',
                                   'disabled', 'missing', 'labels', 'bad_hash', 'other', 'unverified',
                                   'stale_caption', 'opener', 'pending', 'prior_picture', 'north_alias'])
def test_no_orphan_or_revoked_campaign(case, mode):
    q = case
    first = q.bundle['material_rules'][0]
    if mode == 'live_off':
        q.row.environment = 'live'
        q.bundle['silence']['live_enabled'] = False
    elif mode == 'paused':
        q.row.controls['v3']['ali_intro_paused'] = True
    elif mode == 'operator':
        q.row.controls['human'] = True
    elif mode == 'private':
        q.row.memory['group_type'] = 'private'
    elif mode == 'capture':
        q.row.memory['contact_status'] = 'captured'
    elif mode == 'role':
        first['purpose'] = 'reply'
    elif mode == 'rebound':
        q.assets[s.PICTURES[-1]]['media_id'] = 1001
    elif mode == 'disabled':
        first['enabled'] = False
    elif mode == 'missing':
        q.assets.pop(s.PICTURES[0])
    elif mode == 'labels':
        first['any_labels'] = ['other']
        q.context['skills'] = deepcopy(q.bundle)
    elif mode == 'bad_hash':
        q.assets[s.PICTURES[1]]['media_hash'] = 'invalid'
    elif mode == 'other':
        q.row.memory['discussion_route'] = 'tibet_overview_10d'
    elif mode == 'unverified':
        q.assets[s.PICTURES[0]]['review_state'] = 'pending'
    elif mode == 'stale_caption':
        q.context['skills']['material_rules'][0]['kora_captions'][-1] += '。'
    elif mode == 'opener':
        q.row.messages.append(dict(direction='outgoing', status='sent', content=OPENER))
    elif mode == 'pending':
        q.row.messages.append(dict(direction='outgoing', status='submission_unknown', content='...'))
    elif mode == 'prior_picture':
        q.row.messages.append(dict(direction='outgoing', status='sent', asset_key=s.PICTURES[0]))
    elif mode == 'north_alias':
        q.row.messages.append(dict(direction='outgoing', status='sent', media_hash=s.PICTURE_HASHES[s.PICTURES[1]]))
    assert render(q) == []


def test_user_text_only_retains_answer(case):
    case.row.messages.insert(1, dict(direction='incoming', content='不要圖片，請只給我文字。', content_type='text'))
    assert render(case) == [dict(content=OPENER, content_type='text')]


@pytest.mark.parametrize('revoke', [None, 'rule', 'digest', 'live', 'review'])
def test_live_material_gate_before_chatwoot(case, monkeypatch, revoke):
    """Exercise the real live gate up to the outbox lookup. No submission client."""
    from app import conversation_labels, outgoing_identity, pilot_market
    from app.reception_v3 import live, skills
    parts = apply(case)
    exact_plan(parts)
    case.row.environment, case.row.engine_version = 'live', 'v3'
    conversation = SimpleNamespace(id=-2453, inbox=SimpleNamespace(chatwoot_inbox_id=6),
                                   last_customer_message_at=live.utcnow())
    class BeforeSubmit(Exception):
        pass
    def stop_at_outbox(query):
        assert query.column_descriptions[0]['entity'] == live.OutboundMessage
        raise BeforeSubmit()
    db = SimpleNamespace(get=lambda *a: conversation, commit=lambda: None, scalar=stop_at_outbox)
    monkeypatch.setattr(live, 'service', s)
    monkeypatch.setattr(live, 'permitted', lambda *a, **kw: True)
    monkeypatch.setattr(live, 'reconcile_ig_recalls', lambda *a: False)
    monkeypatch.setattr(live, 'client_for', lambda *a: pytest.fail('no external sends'))
    monkeypatch.setattr(conversation_labels, 'sync_ready', lambda *a: True)
    monkeypatch.setattr(outgoing_identity, 'pending', lambda *a: False)
    monkeypatch.setattr(pilot_market, 'stop_incumbent', lambda *a: False)
    monkeypatch.setattr(skills, 'compile_skills', lambda db: case.bundle)
    for index, part in enumerate(parts):
        case.row.virtual_now = s.state(case.row)['delivery_due_at']
        if index == 1 and revoke:
            if revoke == 'rule':
                case.bundle['material_rules'][0]['enabled'] = False
            if revoke == 'digest':
                case.bundle['material_rules'][0]['scenario'] += 'new'
            if revoke == 'live':
                case.bundle['silence']['live_enabled'] = False
            if revoke == 'review':
                case.catalog[s.PICTURES[-1]].metadata_json['live_approved'] = False
            live.deliver_one(db, case.row)
            assert [m['status'] for m in case.row.messages if m.get('run_id') == 19829] == (
                ['simulated_delivered'] + ['cancelled'] * 4)
            return
        with pytest.raises(BeforeSubmit):
            live.deliver_one(db, case.row)
        s.complete_delivery(case.row, part['id'], 'simulated_delivered')
