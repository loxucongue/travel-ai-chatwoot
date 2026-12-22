"""Read-only 1.0 regression using the exact deployed 1220 modules and real snapshots."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.reception_v3 import (consultation, interaction_followup, large_party, post_quote,
                              route_followup, runtime, skills)
from app.reception_v3.route_understanding import DecisionContractError, contract_failure
from app.reception_v3.seasonal_quotes import departure_quote


ALI = 'tibet_ali_15d'
RULE = ALI + '_followup_kora'
BASE = Path('/opt/china2go-ai/releases/kora-e440809a/releases/kora-1220')
PIN = {
    'skills': 'b846829e03ee8b96c73fedc7a837d2a7fc4b88f931f825bd6ebeb93b3444f92c',
    'consultation': '8e5c90e1e8376ba0727561d9562fc62a5216dd469c36fdaac80a141936614b71',
}


def _prior(name):
    content = (BASE / (name + '.new')).read_bytes()
    if hashlib.sha256(content).hexdigest() != PIN[name]:
        raise ValueError('unexpected live baseline: ' + name)
    namespace = {'__file__': str(Path(skills.__file__).with_name(name + '.py')),
                 '__name__': 'baseline_' + name}
    exec(compile(content, name, 'exec'), namespace)
    return SimpleNamespace(**namespace)


def _compare(before, after):
    """Only approved facts, routing, supplement, P1 text and P1 assets may differ."""
    before, after = deepcopy(before), deepcopy(after)
    assert before.pop('digest') != after.pop('digest')
    assert len(after['routes']) == 10
    assert ALI in after['routes']
    old = before['routes'][ALI]
    new = after['routes'][ALI]
    assert old['groups']['kora']['text'].find('5,630') >= 0
    assert '約5,648米' in new['groups']['kora']['text']
    assert new.pop('ali_supplement')['revision'] == '20261222-1'
    assert new.pop('routing_guidance').startswith(old.pop('routing_guidance'))
    assert len(old['facts']) == len(new['facts'])
    expected = {'itinerary_overview', 'holy_lakes', 'kora', 'fitness', 'daily_itinerary',
                'party_intake', 'followup_kora'}
    changed = set()
    for a, b in zip(old['facts'], new['facts'], strict=True):
        assert a['id'] == b['id']
        if a == b:
            continue
        key = a['id'].removeprefix(ALI + '.')
        assert key in expected
        changed.add(key)
        if key in old['groups']:
            assert old['groups'][key].pop('text') == a['text']
            assert new['groups'][key].pop('text') == b['text']
        assert a.pop('text') != b.pop('text')
        assert a.pop('source_ref', '') != b.pop('source_ref', '')
    assert changed == expected
    for config in before, after:
        rules = [r for r in config['material_rules'] if r['id'] == RULE]
        assert len(rules) == 1
        rule = rules[0]
        p1 = config['routes'][ALI]['groups']['followup_kora']
        assert rule.pop('asset_keys') == p1.pop('assets')
        rule.pop('scenario', None)
        rule.pop('approved_text')
        if config is after:
            assert len(rule.pop('kora_captions')) == 3
    assert before == after, 'unapproved product, pricing, policy, media, script, rule or configuration drift'


def _guide(bundle):
    for compact in (False, True):
        text = skills.SkillRegistry(bundle).load('tibet-ali-15d', compact=compact)['instructions']
        for phrase in ('普通拼團的介紹完成', '深入諮詢', '開場選單', '13～14公里', '8～11公里',
                       '約5,648米', '不動地釘', '確認是否仍選這天再報價', 'ali_intro_paused'):
            assert phrase in text, phrase
        for phrase in ('介紹完成事件要先接續', '尚未問體能及65歲', '1–3人問「', '體能年齡依介紹完成流程了解',
                       '再介紹及體能/月分', '5,630', '不動地丁', '13+11公里'):
            assert phrase not in text, phrase
    route = bundle['routes'][ALI]
    caption = route['groups']['trekkers']['text']
    assert '全程陪走' in caption and '急救' in caption and '馬匹' not in caption and '背夫' not in caption
    assert 'trekkers' in route['introduction_sequence']
    assert any('費用另計' in f['text'] and '不能保證全段' in f['text'] for f in route['facts'])
    assert any('背夫' in s['answer_text'] for s in route['scripts'])
    assert '導遊會照顧團員的行進狀況' not in str(route)


def _prices(bundle):
    def quote(day, party, group='shared'):
        return departure_quote(bundle, ALI, day, day, '2026-12-22T12:00:00+08:00',
                               party_size=party, group_type=group)
    for month in range(5, 11):
        result = quote(f'2027-{month:02}-10', 4)
        assert result['status'] == 'quoted' and result['script_id'] == f'price_{month:02}'
        assert result['price_cny'] == (24800 if month < 7 else 26800)
        assert result['single_supplement_cny'] == (5100 if month < 7 else 6000)
        if month == 10:
            assert '封山' in result['advisory'] and '先確認' in result['advisory']
    may = quote('2027-05-10', 3)
    assert may['status'] == 'ask_date' and may['minimum_party_size'] == 4
    assert quote('2027-06-10', 1)['status'] == 'quoted'
    assert quote('2027-06-10', 4, 'private')['status'] == 'advisor'
    assert quote('2027-06-10', 7)['status'] == 'advisor'
    assert quote('2027-10-11', 4)['status'] == 'unavailable'


def _replay(x, bad, valid, prompt_fragment):
    calls = []

    def respond(payload, *args, **kwargs):
        calls.append(str(payload['messages']))
        reply = (bad, valid)[len(calls) - 1]
        data = {'choices': [{'message': {'content': json.dumps(reply, ensure_ascii=False)}}], 'usage': {}}
        return SimpleNamespace(json=lambda: data, raise_for_status=lambda: None, extensions={})

    with patch.object(runtime, 'interpret', return_value=(None, [], None)), patch.object(
            runtime, '_post_with_deadline', respond):
        result, logs, _ = runtime.run_agent(deepcopy(x))
    assert len(calls) == 2 and prompt_fragment in calls[0]
    assert any(l.get('status') == 'invalid_json' for l in logs)
    assert [m['text'] for m in result['messages']] == [m['text'] for m in valid['messages']]
    return result


def _party_and_interaction(db, bundle, service, original):
    x, d = original(18515)
    x['skills'] = bundle
    assert x['event'] == 'customer_message' and x['buffered_questions'][-1]['content'] == '兩位'
    assert 'party' not in consultation.task(x)['missing_topics']
    assert consultation.validation_error(deepcopy(d), x)
    clean = deepcopy(d)
    clean['messages'] = clean['messages'][:1]
    result = _replay(x, d, clean, '已答2位')
    assert result['profile']['party_size'] == 2
    assert result['party_evidence']['message_id'] == x['buffered_questions'][-1]['id']
    memory = consultation.memory_updates(result, x['messages'], x['profile'])
    assert memory['_consultation_needs']['party']['status'] == 'known'
    assert memory['_party_evidence']['quote'] == '兩位'

    x, d = original(18520)
    x['skills'] = bundle
    assert x['event'] == 'interaction_due' and x['profile']['discussion_route'] == ALI and x['route_variant'] != ALI
    assert interaction_followup.validation_error(d, x)
    clean = deepcopy(d)
    clean['messages'][0]['text'] = '兩天精華轉山都有導遊陪走，您是想朝聖，還是想近距離看看岡仁波齊呢？'
    result = _replay(x, d, clean, '全程陪走')
    assert not interaction_followup.validation_error(result, x)
    assert not interaction_followup.validation_error({'action': 'wait', 'messages': []}, x)

    x, d = original(17797)
    row = SimpleNamespace(messages=x['messages'], controls={'v3': x['state'], 'route_variant': x['route_variant']},
                          memory=x['profile'], virtual_now=x['now'], inbox_binding_id=6,
                          conversation_state_id=None, environment='live')
    parts = service.parts_for(db, row, bundle, d)[1]
    caption = bundle['routes'][ALI]['groups']['trekkers']['text']
    assert sum(p['content'] == caption for p in parts) == 1
    assert not any('需要背夫或馬匹' in p['content'] or '5,630' in p['content'] for p in parts)


def _wrapups(bundle, original, old):
    for run_id in (18543, 18396, 18383, 18296, 18076):
        x, d = original(run_id)
        x['skills'] = bundle
        assert consultation.ali_intro(x)
        for validation in (old.validation_error, consultation.validation_error):
            try:
                validation(deepcopy(d), x)
            except DecisionContractError as e:
                assert contract_failure(e)
            else:
                raise AssertionError(('old survey, repeated intake or stale fitness timer accepted', run_id))
        fixed = runtime.Decision(action='reply', route_variant=ALI, followup_checkpoint='month_wait',
            messages=[dict(text='轉山這兩天導遊都會陪著走，您是想來朝聖，還是想近距離看看岡仁波齊呢？',
                           question_topic='concern')]).model_dump()
        result = _replay(x, d, fixed, '本輪是阿里普通拼團介紹收尾')
        assert not route_followup.validation_error(result, x)
        state = deepcopy(x['state'])
        assert route_followup.apply(state, result, bundle, ALI, x['profile']) == 1440
        assert state['route_checkpoint'] == 'month_wait'
        assert not result['notify_contact'] and not result['start_introduction']


def _timers(bundle, original, old):
    x, d = original(18095)
    x['skills'] = bundle
    assert not consultation.ali_intro(x)
    assert old.validation_error(deepcopy(d), x) == consultation.validation_error(deepcopy(d), x)
    assert d['followup_checkpoint'] == 'quote_wait'
    assert route_followup.apply({}, d, bundle, ALI, x['profile']) == 180
    for profile in [{'party_size': 6}, {'party_size_min': 7}, {'party_size': 4, 'group_type': 'private'}]:
        assert large_party.policy_for(bundle, ALI, profile)
        assert not consultation.ali_intro(dict(x, profile=profile, state={}))
    for event, checkpoint, minutes in [('customer_message', 'fitness_wait', 5),
                                        ('silence_due', 'fitness_read_check', 30),
                                        ('silence_due', 'fitness_unread_wait', 60),
                                        ('silence_due', 'contact_wait', 720)]:
        case = dict(x, event=event, state={}, profile={})
        decision = runtime.Decision(route_variant=ALI, followup_checkpoint=checkpoint,
                                    messages=[dict(text='您平常有健走習慣嗎？')]).model_dump()
        assert consultation.validation_error(decision, case) is None
        assert route_followup.apply({}, decision, bundle, ALI, {}) == minutes
    x, d = original(18296)
    x['skills'] = bundle
    x['buffered_questions'] = [{'id': 'difficulty', 'direction': 'incoming', 'content': '徒步有多難？我該做什麼準備？'}]
    assert not consultation.ali_intro(x)
    assert not consultation.validation_error(d, x)
    assert route_followup.apply({}, d, bundle, ALI, {}) == 5
    sent = [dict(id='quote', plan_id='quote-plan', direction='outgoing', status='sent', post_quote_minutes=5)]
    value = {}
    assert post_quote.arm(value, {}, sent, 'quote-plan', x['now'])
    assert value['next_check_minutes'] == 5
    assert not post_quote.arm(value, {}, sent, 'quote-plan', x['now'])
    for key in ('handoff', 'opt_out', 'lead_assist', 'human_followup'):
        assert not post_quote.arm({key: True}, {}, sent, 'quote-plan', x['now'])
    assert not post_quote.arm({}, dict(contact_capture_declined=True), sent, 'quote-plan', x['now'])
    for key in bundle['routes']:
        if key == ALI:
            continue
        other = dict(x, route_variant=key, buffered_questions=[], state={'introduction_route': key})
        assert old.task(other) == consultation.task(other)
        assert old.validation_error(deepcopy(d), other) == consultation.validation_error(deepcopy(d), other)
        customer = dict(other, event='customer_message', profile=dict(discussion_route=key),
                        route_understanding={'selected_route': key},
                        buffered_questions=[dict(direction='incoming', content='住宿和車怎麼安排？')])
        assert old.task(customer) == consultation.task(customer)


def verify_preserved(db, bundle, service, original):
    old = _prior('consultation')
    _compare(_prior('skills').compile_skills(db), bundle)
    _guide(bundle)
    _prices(bundle)
    _party_and_interaction(db, bundle, service, original)
    _wrapups(bundle, original, old)
    _timers(bundle, original, old)
    summary = dict(routes=10, unaffected_routes=9, quote_checks=11, view_checks=2,
                   party_interaction_plans=3, completed_introductions=5,
                   quote_and_lead_timers='pass', mode='offline, simulated model, no sends')
    print('Preserved 1.0:', json.dumps(summary, sort_keys=True), flush=True)
    return summary
