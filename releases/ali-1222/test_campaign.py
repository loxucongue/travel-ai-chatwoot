"""Offline P1 tests. Point ALI_TEST_BACKEND to the assembled candidate for CI."""
import os
import sys
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
BACKEND = Path(os.environ.get('ALI_TEST_BACKEND', HERE.parents[1] / 'tmp/ali-prod-1222/backend'))
sys.path[:0] = [str(HERE), str(BACKEND)]
os.environ.update(APP_PROFILE='evaluation', DATABASE_URL='sqlite://', OUTBOUND_MODE='disabled',
                  LIVE_SOP_ENABLED='false', CHATWOOT_WRITE_ENABLED='false', RELAY_BASE_URL='', RELAY_API_TOKEN='')

import campaign as c
from app.reception_config import default_reception_configuration
from app.reception_v3.material_rules import eligible_rules, rule_digest
from app.reception_v3.runtime import Decision
from app.reception_v3.route_understanding import DecisionContractError


def candidate(name, patch):
    path = BACKEND / 'app/reception_v3' / (name + '.py')
    module = ModuleType('candidate_' + name)
    module.__file__ = str(path)
    source = path.read_text('utf8')
    if 'def _configure_ali_campaign(' not in source and 'def _ali_daily_choice(' not in source:
        source = patch(source)
    exec(compile(source, str(path), 'exec'), module.__dict__)
    return module


skills = candidate('skills', c.patch_skills)
service = candidate('service', c.patch_service)


@pytest.fixture
def case(monkeypatch):
    route = skills.ROUTES[c.ALI]
    cfg = default_reception_configuration()
    cfg['silence'].update(material_selection='configured_rules', daily_at='20:00',
                          max_proactive_messages_per_day=1)
    cfg['material_rules'] = [
        dict(id=c.ALI + '_' + key, name=key, enabled=True, purpose='followup', any_labels=[],
             route_variants=[c.ALI], approved_text=route['groups'][key]['text'],
             asset_keys=route['groups'][key]['assets'], scenario='順序' + str(i))
        for i, key in enumerate(route['followup_policy']['daily_sequence'], 1)]
    monkeypatch.setattr(skills, 'get_reception_configuration', lambda db: cfg)
    bundle = skills.compile_skills(None)
    row = c._test_session(1222)
    assets = {}
    photos = {k: sha256((HERE / name).read_bytes()).hexdigest()
              for k, name in zip(c.PICTURES, ['kora-map.jpg', 'north-wall.png'])}
    keys = list(dict.fromkeys([*photos, *(k for r in cfg['material_rules'] for k in r['asset_keys'])]))
    for index, key in enumerate(keys, 1):
        assets[key] = dict(key=key, content_type='image', routes=[c.ALI],
                           media_hash=photos.get(key, f'hash-{index}'), media_id=index)

    def resolve(db, selected, route, tenant_id):
        assert tenant_id == 1
        assert len(selected) == 1
        key, = selected
        source = assets[key]
        assert route in source['routes']
        return [dict(asset_key=key, content_type=source['content_type'], route_variant=route,
                     media_id=source['media_id'], media_hash=source['media_hash'])]

    from app import material_library
    catalog = {key: SimpleNamespace(asset_key=key, file_hash=data['media_hash'], available=True,
                                   metadata_json=dict(stored_media_id=data['media_id'], live_approved=True,
                                                      review_state='approved'))
               for key, data in assets.items()}
    monkeypatch.setattr(material_library, 'catalog_assets', lambda db, tenant: list(catalog.values()) if tenant == 1 else [])
    monkeypatch.setattr(service, 'candidate_materials',
                        lambda db, tenant_id: list(assets.values()) if tenant_id == 1 else [])
    monkeypatch.setattr(service, 'tenant_for_session', lambda db, target: int(target.inbox_binding_id == 1222))
    monkeypatch.setattr(service, 'resolve_materials', resolve)
    return SimpleNamespace(row=row, cfg=cfg, bundle=bundle, assets=assets, catalog=catalog)


def decision(messages=None, **overrides):
    payload = dict(route_variant=c.ALI, followup_checkpoint='daily',
                   messages=[{'material_rule_id': c.RULE}] if messages is None else messages)
    return Decision(**{**payload, **overrides}).model_dump()


def parts(case, messages=None, followup=True, **overrides):
    return service.parts_for(None, case.row, case.bundle, decision(messages, **overrides), followup=followup)[1]


def apply(case, messages=None):
    run = SimpleNamespace(id=82, input_snapshot=dict(event='silence_due', now=case.row.virtual_now), trace={})
    service.apply_decision(None, case.row, run, case.bundle, decision(messages))


@pytest.mark.parametrize('changes', [{'intake_status':'waiting'}, {'intake_status':'sending'},
    {'delivery_kind':'introduction'}, {'delivery_kind':'intake'}, {'delivery_kind':'large_party'}])
def test_no_daily_during_intake_or_intro(case, changes):
    case.row.controls['v3'].update(changes)
    with pytest.raises(DecisionContractError):
        parts(case)


def test_verify_real_path_and_digest(case):
    before = deepcopy(case.row)
    assert c.verify_campaign(service, case.bundle, None, case.row)['proactive_runs'] == 1
    assert case.row == before
    assert [p['content'] for p in parts(case)[::2]] == c.CAPTIONS
    assert sum(t.count('？') for t in c.CAPTIONS) == 1
    assert '有機會' in c.CAPTIONS[-1] and '5,648' in c.CAPTIONS[-1]
    original = case.bundle['material_rules'][0]
    changed = deepcopy(original)
    changed['kora_captions'][2] += '。'
    assert rule_digest(changed) != rule_digest(original)
    assert case.cfg['material_rules'][0]['asset_keys'] == [c.OLD_KEY]


@pytest.mark.parametrize('checkpoint', ['month_wait', 'daily', 'contact_wait'])
@pytest.mark.parametrize('key', [c.OLD_KEY, *c.PICTURES, 'both'])
def test_legacy_and_group_asset_selection(case, key, checkpoint):
    case.row.controls['v3']['route_checkpoint'] = checkpoint
    message = dict(text=c.OLD_TEXT, asset_keys=c.PICTURES if key == 'both' else [key])
    assert parts(case, [message]) == parts(case)
    assert all(p['asset_key'] != c.OLD_KEY for p in parts(case, [message])[1::2])


def test_19113_two_rule_ids_in_script_field(case):
    from app.reception_v3.message_references import validate_references
    batch = [dict(text=r['approved_text'], script_id=r['id'], asset_keys=[], material_rule_id='')
             for r in case.bundle['material_rules'][:2]]
    data = decision(batch)
    validate_references(data, case.bundle, c.ALI)
    expected = parts(case)
    assert parts(case, batch) == expected
    apply(case, batch)
    assert len(case.row.messages) == 5
    assert {m['material_rule_id'] for m in case.row.messages} == {c.RULE}
    assert [m['asset_key'] for m in case.row.messages[1::2]] == c.PICTURES
    assert len({m['plan_id'] for m in case.row.messages}) == 1


@pytest.mark.parametrize('ref', [dict(script_id='followup_kora'), dict(script_id=c.RULE),
    dict(script_id='  '+c.RULE+' ', material_rule_id=' '),
    dict(script_id=c.RULE, material_rule_id=c.RULE), dict(material_rule_id='followup_kora')])
def test_daily_reference_execution_with_blank_text(case, ref):
    assert parts(case, [dict(text='  ', **ref)]) == parts(case)
    case.row.messages = [dict(status='submitted', direction='outgoing', material_rule_id=c.RULE)]
    with pytest.raises(DecisionContractError):
        parts(case, [ref])


@pytest.mark.parametrize('other', [
    dict(script_id='price_06'), dict(script_id='tibet_overview_10d_followup_kora'),
    dict(script_id=c.RULE, material_rule_id=c.ALI+'_followup_read'),
    dict(script_id=c.RULE, route='tibet_overview_10d'),
    dict(script_id=c.RULE, asset_keys=['foreign']), dict(script_id=c.RULE, text='其他承諾'),
])
def test_script_wrong_reference_or_mixed_topics_cannot_authorize(case, other):
    with pytest.raises(DecisionContractError):
        parts(case, [dict(script_id=c.RULE, text=c.CAPTIONS[0]), other])


@pytest.mark.parametrize('restriction', ['private', 'declined', 'disabled', 'wrong_label', 'pending', 'other_route'])
def test_script_uses_all_original_permissions(case, restriction):
    if restriction == 'private':
        case.row.memory['group_type'] = 'private'
    elif restriction == 'declined':
        case.row.memory['contact_capture_declined'] = True
    elif restriction == 'disabled':
        case.bundle['material_rules'][0]['enabled'] = False
    elif restriction == 'wrong_label':
        case.bundle['material_rules'][0]['any_labels'] = ['not-granted']
    elif restriction == 'pending':
        case.catalog[c.PICTURES[1]].metadata_json['review_state'] = 'pending'
    elif restriction == 'other_route':
        case.row.controls['route_variant'] = 'tibet_overview_10d'
    with pytest.raises(DecisionContractError):
        parts(case, [dict(script_id=c.RULE, text=c.CAPTIONS[0])],
              route_variant=case.row.controls['route_variant'])


def test_later_script_resolves_to_only_one_existing_theme(case):
    case.row.messages = [dict(status='submitted', direction='outgoing', material_rule_id=c.RULE)]
    later = case.bundle['material_rules'][1:]
    for batch in (later[:1], later):
        result = parts(case, [dict(script_id=r['id'], text=r['approved_text']) for r in batch])
        assert len(result) == 1 and result[0]['material_rule_id'] == later[0]['id']
        assert result[0]['content'] == later[0]['approved_text']


def test_foreign_route_keeps_its_own_same_named_short_script(case):
    other = 'tibet_overview_10d'
    case.row.controls['route_variant'] = other
    case.bundle['routes'][other]['groups']['followup_read'] = dict(text='全覽行程看過了嗎？', assets=[])
    result = parts(case, [dict(script_id='followup_read')], route_variant=other)
    assert len(result) == 1 and result[0]['content'] == '全覽行程看過了嗎？'
    assert 'material_rule_id' not in result[0]


@pytest.mark.parametrize('checkpoint', ['month_wait', 'daily', 'contact_wait'])
def test_multiple_confirmed_daily_groups_one_plan(case, checkpoint):
    case.row.controls['v3']['route_checkpoint'] = checkpoint
    choices = [dict(text=r['approved_text'], asset_keys=r['asset_keys'])
               for r in case.cfg['material_rules']]
    assert parts(case, choices[:2]) == parts(case)
    assert parts(case, choices) == parts(case)
    apply(case, choices[:2])
    history = case.row.messages
    assert len(history) == 5
    assert {m['run_id'] for m in history} == {82} and len({m['plan_id'] for m in history}) == 1
    assert all(m['proactive'] and not m.get('interaction_touch') for m in history)
    for part in history:
        assert not service.skip_quiet_delivery(case.row, part)
        assert not service.skip_undecided_delivery(case.row, part, case.bundle['silence'])
        service.complete_delivery(case.row, part['id'], 'simulated_delivered')
    state = service.state(case.row)
    assert state['daily_last_touch_at'] == case.row.virtual_now
    assert state['route_checkpoint'] == 'daily' and state['silence_step'] == 1
    assert not state.get('delivery_kind')
    after = parts(case, choices[1:])
    assert len(after) == 1 and after[0]['content'] == choices[1]['text']
    assert after[0]['material_rule_id'] == c.ALI + '_followup_read'


@pytest.mark.parametrize('index', range(5))
def test_interruption_stops_remaining_and_no_partial_replay(case, index):
    apply(case)
    for m in case.row.messages[:index]:
        service.complete_delivery(case.row, m['id'], 'submitted')
    service.add_message(None, case.row, '如果下雪呢？', 'customer-1')
    assert [m['status'] for m in case.row.messages[:-1]] == ['submitted'] * index + ['cancelled'] * (5-index)
    value = service.state(case.row)
    assert value['pending_event'] == 'customer_message' and not value['delivery_kind']
    if index:
        assert value['followup_return']['reply_message_id'] == 'customer-1'
        with pytest.raises(DecisionContractError):
            parts(case)


@pytest.mark.parametrize('entry', [
    dict(asset_key=c.OLD_KEY), dict(content=c.OLD_TEXT), dict(asset_key=c.PICTURES[0]),
    dict(asset_key=c.PICTURES[1]), dict(asset_key='ali15_followup_stars'),
    dict(material_rule_id=c.ALI + '_followup_read'), dict(media_id=2),
    dict(content=c.CAPTIONS[2]), dict(asset_key='alias', media_id=1), dict(media_id=3),
    dict(asset_key='legacy_alias', media_hash='hash-3'),
])
def test_legacy_and_alias_dedup(case, entry):
    case.row.messages = [dict(direction='outgoing', status='read', **entry)]
    with pytest.raises(DecisionContractError):
        parts(case)


@pytest.mark.parametrize('state,profile', [
    ({'human_followup': True}, {}), ({'handoff': True}, {}), ({'opt_out': True}, {}),
    ({'lead_assist': True}, {}), ({'ali_intro_paused': True}, {}),
    ({'route_checkpoint': 'fitness_wait'}, {}), ({'route_checkpoint': 'quote_wait'}, {}),
    ({}, {'contact_status': 'provided'}), ({}, {'contact_value': 'known'}),
    ({}, {'group_type': 'private'}), ({}, {'contact_capture_declined': True}),
    ({}, {'discussion_route': 'tibet_overview_10d'}), ({}, {'reception_status': 'abusive'}),
])
def test_pre_and_mid_plan_revocation(case, state, profile):
    apply(case)
    service.complete_delivery(case.row, case.row.messages[0]['id'], 'submitted')
    case.row.controls['v3'].update(state)
    case.row.memory.update(profile)
    assert service.skip_undecided_delivery(case.row, case.row.messages[1], case.bundle['silence'])
    assert all(m['status'] == 'cancelled' for m in case.row.messages[1:])
    case.row.messages = []
    with pytest.raises(DecisionContractError):
        parts(case)


@pytest.mark.parametrize('bad', [
    dict(asset_keys=['not_registered']), dict(asset_keys=['ali15_followup_stars'], text='自由文字'),
    dict(text='其他自由內容'), dict(text='留電話', purpose='contact_invitation'),
    dict(material_rule_id='unknown'), dict(asset_keys=c.PICTURES, is_trip_quote=True),
    dict(asset_keys=[c.OLD_KEY], route='tibet_overview_10d'), dict(asset_keys=['ali15_followup_stars', c.OLD_KEY]),
])
def test_mixed_unapproved_selection_fails_closed(case, bad):
    with pytest.raises(DecisionContractError):
        parts(case, [dict(material_rule_id=c.RULE), bad])


@pytest.mark.parametrize('mode', ['missing', 'wrong_scope', 'same_hash', 'deactivated', 'wrong_tenant',
                                  'label', 'purpose', 'wrong_event', 'large_party', 'agent', 'duplicate_id'])
def test_required_assets_and_permissions(case, mode):
    rule = case.bundle['material_rules'][0]
    if mode == 'missing':
        del case.assets[c.PICTURES[1]]
    if mode == 'wrong_scope':
        case.assets[c.PICTURES[0]]['routes'] = ['tibet_overview_10d']
    if mode == 'same_hash':
        case.assets[c.PICTURES[0]]['media_hash'] = case.assets[c.PICTURES[1]]['media_hash']
    if mode == 'duplicate_id':
        case.assets[c.PICTURES[0]]['media_id'] = 2
    if mode == 'deactivated':
        rule['enabled'] = False
    if mode == 'wrong_tenant':
        case.row.inbox_binding_id = 2
    if mode == 'label':
        rule['any_labels'] = ['admin-only']
    if mode == 'purpose':
        rule['purpose'] = 'reply'
    if mode == 'large_party':
        case.row.memory.update(party_size=9)
    if mode == 'agent':
        case.row.controls['human'] = True
    with pytest.raises(DecisionContractError):
        parts(case, followup=mode != 'wrong_event')
    assert not case.row.messages


def test_other_images_and_other_routes_preserve_guards(case):
    with pytest.raises(DecisionContractError):
        parts(case, [dict(asset_keys=['ali15_followup_stars', 'ali15_followup_murals'])])
    target = 'tibet_overview_10d'
    case.row.controls['route_variant'] = target
    with pytest.raises(DecisionContractError):
        parts(case, [dict(asset_keys=[c.OLD_KEY])], route_variant=target)
    with pytest.raises(DecisionContractError):
        parts(case, [dict(material_rule_id=c.RULE)], route_variant=target)
    for ref in [dict(script_id='followup_kora'), dict(text=c.CAPTIONS[0]), dict(text=c.OLD_TEXT)]:
        with pytest.raises(DecisionContractError):
            parts(case, [ref], route_variant=target, followup_checkpoint='')
    assert parts(case, [dict(text='您好')], route_variant=target, followup_checkpoint='')[0]['content'] == '您好'


def test_disabled_override_no_change(case):
    for operator in [dict(enabled=False), dict(approved_text='新版'), dict(asset_keys=[])]:
        changed = deepcopy(case.cfg['material_rules'][0])
        changed.update(operator)
        case.bundle['material_rules'][0] = changed
        case.bundle['routes'][c.ALI]['groups']['followup_kora'] = deepcopy(
            skills.ROUTES[c.ALI]['groups']['followup_kora'])
        before = deepcopy(case.bundle)
        skills._configure_ali_campaign(case.bundle)
        assert case.bundle == before


def test_interaction_remains_text_only(case):
    from app.reception_v3.interaction_followup import validation_error
    context = dict(event='interaction_due', route_variant=c.ALI, skills=case.bundle, profile={},
                   messages=[], state={}, now=case.row.virtual_now)
    assert validation_error(decision([dict(asset_keys=c.PICTURES)]), context)
    assert not eligible_rules(case.bundle, list(case.assets.values()), c.ALI, [], 'interaction_due', [])
    run = SimpleNamespace(id=83, input_snapshot=context, trace={})
    service.apply_decision(None, case.row, run, case.bundle, decision([dict(text='您是第一次到西藏嗎？')]))
    assert len(case.row.messages) == 1 and case.row.messages[0]['interaction_touch']
    service.complete_delivery(case.row, case.row.messages[0]['id'], 'submitted')
    assert not service.state(case.row).get('daily_last_touch_at')


def test_replay_adapter_on_synthetic_fixtures(case, monkeypatch):
    from check_campaign import verify_old_daily
    from sqlalchemy import create_engine, text

    def sample(rid):
        state = deepcopy(case.row.controls['v3'])
        state.update(route_checkpoint='daily' if rid in (18940, 18942) else 'month_wait')
        rules = case.cfg['material_rules']
        selected = rules[1:] if rid == 18942 else rules[:2 if rid == 19075 else 1]
        choices = [dict(text=r['approved_text'], asset_keys=r['asset_keys']) for r in selected]
        sent = [dict(direction='outgoing', status='read', material_rule_id=c.RULE)] if rid == 18942 else []
        profile = dict(group_type='private') if rid == 18940 else {}
        return dict(state=state, messages=sent, profile=profile, event='silence_due',
                    route_variant=c.ALI, now=case.row.virtual_now), decision(choices)

    monkeypatch.setattr(service, 'tenant_for_session', lambda db, row: int(row.inbox_binding_id == 6))
    with create_engine('sqlite://').connect() as conn:
        conn.execute(text('create table inbox_bindings(id integer, tenant_id integer)'))
        conn.execute(text('insert into inbox_bindings values (6,1)'))
        conn.execute(text('pragma query_only=on'))
        result = verify_old_daily(conn, case.bundle, service, sample)
    assert {key: item['output_parts'] for key, item in result['historical'].items()} == {
        '18939': 5, '18940': 0, '18942': 1, '19075': 5, '19087': 5}


def test_queue_timer_and_one_delivery_per_step(case):
    case.row.controls['simulation']['last_wall_at'] = case.row.virtual_now
    apply(case)
    interval = service.state(case.row)['delivery_interval']
    for index in range(5):
        service.advance(case.row, service.later(case.row.virtual_now, interval))
        assert sum(m['status'] == 'simulated_delivered' for m in case.row.messages) == index + 1
    value = service.state(case.row)
    assert value['next_check_at'] == service.later(case.row.virtual_now, 24*60*60)


@pytest.mark.parametrize('message', [
    dict(text=c.CAPTIONS[0]), dict(text=c.CAPTIONS[1]), dict(text=c.CAPTIONS[2]),
    dict(script_id='followup_kora'), dict(text=c.OLD_TEXT),
])
@pytest.mark.parametrize('condition', ['declined', 'private', 'legacy', 'later'])
def test_p1_no_text_or_script_fallback(case, message, condition):
    if condition == 'declined':
        case.row.memory.update(contact_capture_declined=True)
    elif condition == 'private':
        case.row.memory.update(group_type='private')
    elif condition == 'legacy':
        case.row.messages = [dict(direction='outgoing', status='sent', asset_key=c.OLD_KEY)]
    else:
        case.row.messages = [dict(direction='outgoing', status='sent',
                                  material_rule_id=c.ALI + '_followup_stars')]
    with pytest.raises(DecisionContractError):
        parts(case, [message])
    assert parts(case, [dict(text='您想了解哪一段呢？')])[0]['content'] == '您想了解哪一段呢？'


@pytest.mark.parametrize('status', ['submitting', 'submission_unknown', 'unknown', 'draft'])
def test_no_overlap_with_pending_or_uncertain_plan(case, status):
    case.row.messages = [dict(direction='outgoing', status=status, material_rule_id=c.RULE)]
    with pytest.raises(DecisionContractError):
        parts(case)


@pytest.mark.parametrize('condition', ['bytes', 'catalog', 'binding', 'revoked', 'pending', 'resolver'])
@pytest.mark.parametrize('key', c.PICTURES)
def test_only_approved_bound_bytes_at_assembly_and_delivery(case, condition, key, monkeypatch):
    apply(case)
    obj = case.catalog[key]
    pos = 1 if key == c.PICTURES[0] else 3
    for m in case.row.messages[:pos]:
        assert not service.skip_revoked_contact(None, case.row, m)
        service.complete_delivery(case.row, m['id'], 'submitted')
    if condition == 'bytes':
        case.assets[key]['media_hash'] = 'replacement'
    if condition == 'catalog':
        obj.file_hash = 'replacement'
    if condition == 'binding':
        obj.metadata_json['stored_media_id'] = 999
    if condition == 'revoked':
        obj.metadata_json['live_approved'] = False
    if condition == 'pending':
        obj.metadata_json['review_state'] = 'pending'
    if condition == 'resolver':
        original = service.resolve_materials

        def changed(db, selected, route, tenant):
            items = original(db, selected, route, tenant)
            if key in selected:
                items[0]['media_hash'] = 'rebound'
            return items

        monkeypatch.setattr(service, 'resolve_materials', changed)
    assert service.skip_revoked_contact(None, case.row, case.row.messages[pos])
    assert [m['status'] for m in case.row.messages] == ['submitted'] * pos + ['cancelled'] * (5-pos)
    case.row = c._test_session(1222)
    with pytest.raises(DecisionContractError):
        parts(case)
