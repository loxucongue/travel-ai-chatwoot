"""Offline test of archived failure shapes. No model requests or channel calls."""
from copy import deepcopy
from pathlib import Path
from types import ModuleType, SimpleNamespace
import os
import sys

import pytest

HERE = Path(__file__).resolve().parent
BACKEND = Path(os.environ.get('RECOVERY_TEST_BACKEND', os.environ.get(
    'ALI_TEST_BACKEND', HERE.parents[1] / 'tmp/final-ali/candidate-1222/backend')))
sys.path[:0] = [str(HERE), str(BACKEND)]
os.environ.update(APP_PROFILE='evaluation', OUTBOUND_MODE='disabled', DATABASE_URL='sqlite://',
                  CHATWOOT_WRITE_ENABLED='false', LIVE_SOP_ENABLED='false', RELAY_BASE_URL='', RELAY_API_TOKEN='')
from app import material_library
from app.reception_v3.material_rules import rule_digest, selected_asset
from app.reception_v3.runtime import Decision
from app.reception_v3.route_understanding import DecisionContractError
from rule_repair import patch_service


path = BACKEND / 'app/reception_v3/service.py'
source = path.read_text('utf8')
service = ModuleType('recovery_candidate_service')
service.__file__ = str(path)
exec(compile(source if 'def _recover_followup(' in source else patch_service(source),
             str(path), 'exec'), service.__dict__)

ROUTE = 'tibet_winter_8d'
OTHER = 'tibet_overview_10d'
TRUST = 'followup_20261025_trust'
GARDEN = 'tibet-followup-potala-garden-20261025'
CAPTION = '這是布達拉宮前的花園，換個角度欣賞風景。'


@pytest.fixture
def case(monkeypatch):
    row = SimpleNamespace(id=101, generation=4, environment='playground', inbox_binding_id=6,
                          conversation_state_id=None, memory={}, messages=[], due_at=None,
                          controls={'route_variant': ROUTE, 'v3': {'opening_started': True},
                                    'evaluation_labels': ['ok']}, virtual_now='2026-12-22T12:00:00+00:00')
    groups = dict(followup_read=dict(text='前面阿里的行程看過了嗎？', assets=[]))
    ali = dict(groups=groups, followup_policy=dict(enabled=True, daily_sequence=['followup_read']))
    shared = dict(id=TRUST, enabled=True, purpose='followup', route_variants=[ROUTE, OTHER],
                  asset_keys=[GARDEN], approved_text=CAPTION, any_labels=['ok'])
    second = dict(shared, id='sunset', approved_text='這張是傍晚的景色。', asset_keys=['sky'])
    rules = [shared, second]
    bundle = dict(routes={ROUTE:dict(groups={}), OTHER:dict(groups={}), service.ALI:ali},
                  material_rules=rules, reply=dict(opening_interval_seconds=2),
                  silence=dict(enabled=True, live_enabled=True, material_selection='configured_rules',
                               intervals_minutes=[60], daily_at='20:00', max_proactive_messages_per_day=1))
    materials = {k:dict(key=k, content_type='image', routes=[ROUTE, OTHER], media_id=j,
                        media_hash='digest-'+k) for j,k in enumerate([GARDEN, 'sky','garden-alias'],1)}
    catalog = {k:SimpleNamespace(asset_key=k, available=True, file_hash=m['media_hash'],
                                metadata_json=dict(stored_media_id=m['media_id'], live_approved=True,
                                                   review_state='approved'))
               for k,m in materials.items()}

    def resolve(db, keys, route, tenant_id):
        assert (route, tenant_id) == (ROUTE, 1)
        k, = keys
        return [dict(content_type='image', asset_key=k, media_hash=materials[k]['media_hash'],
                     media_id=materials[k]['media_id'])]

    monkeypatch.setattr(material_library,'catalog_assets',lambda db,tenant:list(catalog.values()))
    monkeypatch.setattr(service,'tenant_for_session',lambda db,row:1)
    monkeypatch.setattr(service,'resolve_materials',resolve)
    monkeypatch.setattr(service,'candidate_materials',lambda db,tenant:list(materials.values()))
    snapshot = dict(event='silence_due', route_variant=ROUTE, now=row.virtual_now, profile={}, messages=[],
                    material_rules=deepcopy(rules), available_materials=deepcopy(list(materials.values())),
                    followup_materials=[], skills=deepcopy(bundle))
    return SimpleNamespace(row=row, bundle=bundle, catalog=catalog, materials=materials, snapshot=snapshot,
                           first=dict(asset_keys=[GARDEN], text=CAPTION),
                           second=dict(asset_keys=['sky'], text=second['approved_text']))


def decide(case, msgs=None, **params):
    return Decision(route_variant=ROUTE, messages=msgs or [case.first], **params).model_dump()


def parts(case, msgs=None, followup=True, **params):
    decision = decide(case, msgs, **params)
    before = deepcopy(decision)
    _, out = service.parts_for(None, case.row, case.bundle, decision, followup=followup,
                               followup_context=case.snapshot)
    assert before == decision
    return out


@pytest.mark.parametrize('message',[
    dict(text=CAPTION, asset_keys=[GARDEN]), dict(text=' '+CAPTION, asset_keys=[GARDEN]),
    dict(text=CAPTION, script_id=TRUST, asset_keys=[GARDEN]), dict(script_id=TRUST),
    dict(material_rule_id=TRUST, asset_keys=[GARDEN]),
])
def test_winter_18959(case, message):
    text, photo = parts(case, [message])
    assert text['content'] == CAPTION and photo['asset_key'] == GARDEN
    assert all(m['material_rule_id'] == TRUST and m['recovered_for_route'] == ROUTE and
               m['material_rule_digest'] == rule_digest(case.bundle['material_rules'][0]) for m in [text, photo])


def test_multi_choice_one_plan(case):
    run = SimpleNamespace(id=91, trace={}, input_snapshot=case.snapshot, generation=4)
    service.apply_decision(None, case.row, run, case.bundle, decide(case, [case.second, case.first]))
    drafts = case.row.messages
    assert len(drafts) == 2 and len({m['plan_id'] for m in drafts}) == 1
    assert all(m['run_id'] == 91 and m['material_rule_id']=='sunset' and m['proactive'] for m in drafts)
    assert drafts[1]['asset_key'] == 'sky'
    for draft in drafts:
        assert not service.skip_revoked_contact(None, case.row, draft)
        service.complete_delivery(case.row, draft['id'], 'simulated_delivered')
    assert len({m['run_id'] for m in case.row.messages if m['proactive']}) == 1
    with pytest.raises(DecisionContractError):
        parts(case, [case.second, case.first])


def test_configured_pair_stays_retry_stable(case):
    for rules in (case.bundle['material_rules'],case.snapshot['material_rules']):
        rules[0]['asset_keys'].append('garden-alias')
    expected, = selected_asset(case.bundle['material_rules'][0],case.row.id,case.row.generation)
    assert parts(case)[1]['asset_key'] == parts(case)[1]['asset_key'] == expected


@pytest.mark.parametrize('changes',[
    dict(asset_keys=['another']), dict(asset_keys=[GARDEN,'garden-alias']), dict(asset_keys=[GARDEN,GARDEN]),
    dict(text=''), dict(text=CAPTION+'免費'), dict(route=OTHER), dict(material_rule_id='sunset'),
    dict(script_id='price_group'), dict(script_id='sunset'), dict(script_id='unknown'),
    dict(script_id='sunset',material_rule_id=TRUST),
    dict(purpose='contact_invitation'), dict(is_trip_quote=True), dict(quote_options=['price_group']),
    dict(alternative_offer_route=OTHER),
])
def test_no_mixed_output(case, changes):
    with pytest.raises(DecisionContractError):
        parts(case,[case.first,dict(case.first,**changes)])


@pytest.mark.parametrize('field',[
    'enabled','label','purpose','ambiguous','route','profile','new_label','new_approval',
    'changed_id','changed_digest','opt_out','handoff','human','human_followup',
    'revoked','pending','rebound','replaced','unavailable','intake','provided','declined',
    'waiting','disabled','no_snapshot','wrong_event','changed_route','session_route','old_contact'])
def test_ineligible_stays_blocked(case, field):
    row, snap = case.row, case.snapshot
    rule = case.bundle['material_rules'][0]
    asset = case.catalog[GARDEN]
    if field == 'enabled':rule['enabled']=False
    if field == 'label':row.controls['evaluation_labels']=[]
    if field == 'purpose':rule['purpose']='reply'
    if field == 'ambiguous':
        for rules in (case.bundle['material_rules'],snap['material_rules']):
            rules.append(dict(rule,id='also-garden'))
    if field == 'route':rule['route_variants']=[OTHER]
    if field == 'profile':row.memory['discussion_route']=service.ALI
    if field == 'new_label':snap['material_rules']=[]
    if field == 'new_approval':snap['material_rules'][0]['approved_text']='其他文案'
    if field == 'changed_id':snap['available_materials'][0]['media_id']=20
    if field == 'changed_digest':snap['available_materials'][0]['media_hash']='old'
    if field in ('opt_out','handoff'):row.controls['v3'][field]=True
    if field == 'human':row.controls['human']=True
    if field == 'human_followup':row.controls['human_followup']={'enabled':True}
    if field == 'revoked':asset.metadata_json['live_approved']=False
    if field == 'pending':asset.metadata_json['review_state']='pending'
    if field == 'rebound':asset.metadata_json['stored_media_id']=88
    if field == 'replaced':asset.file_hash='other'
    if field == 'unavailable':asset.available=False
    if field == 'intake':row.controls['v3']['intake_status']='waiting'
    if field in ('provided','declined'):row.memory['contact_status']=field
    if field == 'waiting':row.controls['v3']['post_quote_pending']={'mode':'pending'}
    if field == 'disabled':case.bundle['silence']['enabled']=False
    if field == 'no_snapshot':
        rule['any_labels']=[]
        row.environment='live'
        case.snapshot=None
    if field == 'wrong_event':snap['event']='customer_message'
    if field == 'changed_route':snap['route_variant']=OTHER
    if field == 'session_route':row.controls['route_variant']=OTHER
    if field == 'old_contact':snap['profile']['contact_capture_declined']=True
    with pytest.raises(DecisionContractError):
        parts(case)


@pytest.mark.parametrize('prior',[
    dict(status='draft'),dict(status='submitting'),dict(status='submission_unknown'),
    dict(status='unknown'),dict(status='read',content=CAPTION),
    dict(status='submitted',material_rule_id=TRUST),dict(status='delivered',asset_key=GARDEN),
    dict(status='read',media_hash='digest-'+GARDEN),dict(status='sent',media_id=1)])
def test_no_repeat(case,prior):
    case.row.messages.append(dict(direction='outgoing',**prior))
    with pytest.raises(DecisionContractError):
        parts(case)


@pytest.mark.parametrize('source',['offered','current'])
def test_ambiguity_not_resolved_by_removing_rule(case,source):
    rules = (case.snapshot if source=='offered' else case.bundle)['material_rules']
    rules.append(dict(rules[0],id='other-garden'))
    with pytest.raises(DecisionContractError):
        parts(case)


def test_alias_hash_seen_without_rule_id(case):
    case.materials['garden-alias']['media_hash']='digest-'+GARDEN
    case.row.messages.append(dict(direction='outgoing',status='submitted',asset_key='garden-alias'))
    with pytest.raises(DecisionContractError):
        parts(case)


def test_prior_caption_chunk_seen_without_rule_id(case):
    first = '這是布達拉宮的照片。'*12
    caption = first+'也可以從另一邊欣賞夜景，在不同的時間會有不同的感受。'
    for d in (case.bundle, case.snapshot):
        d['material_rules'][0]['approved_text'] = caption
    case.row.messages.append(dict(direction='outgoing',status='submitted',content=first))
    with pytest.raises(DecisionContractError):
        parts(case,[dict(case.first,text=caption)])


def test_live_requires_actual_offer(case):
    case.row.environment='live'
    for d in (case.bundle, case.snapshot):
        d['material_rules'][0]['any_labels']=[]
    assert len(parts(case))==2
    case.snapshot['available_materials']=[]
    with pytest.raises(DecisionContractError):
        parts(case)


@pytest.mark.parametrize('change',['asset','review','route','declined','owner'])
def test_revocation_between_parts(case,change):
    row = case.row
    value = service.state(row)
    service.append_plan(row,value,parts(case),'reply',2,run_id=1)
    service.save(row,value)
    first,second = row.messages
    service.complete_delivery(row,first['id'],'simulated_delivered')
    if change=='asset':case.catalog[GARDEN].metadata_json['stored_media_id']=555
    if change=='review':case.catalog[GARDEN].metadata_json['review_state']='pending'
    if change=='route':row.controls['route_variant']=OTHER
    if change=='declined':row.memory['contact_status']='declined'
    if change=='owner':row.controls['human']=True
    assert service.skip_revoked_contact(None,row,second)
    assert [m['status'] for m in row.messages] == ['simulated_delivered','cancelled']


def test_implicit_cross_route_blocked_but_real_local_script_kept(case):
    with pytest.raises(DecisionContractError,match='cross_route'):
        parts(case,[dict(script_id='followup_read')])
    with pytest.raises(DecisionContractError,match='cross_route'):
        parts(case,[dict(script_id='followup_read',text='前面阿里的行程看過了嗎？')])
    case.bundle['routes'][ROUTE]['groups']['followup_read'] = dict(text='冬遊行程還想了解哪裡？',assets=[])
    p, = parts(case,[dict(script_id='followup_read')])
    assert p['content']=='冬遊行程還想了解哪裡？'


def test_customer_and_explicit_rule_unchanged(case):
    assert all('recovered_for_route' not in p for p in parts(case, followup=False))
    text, _ = parts(case,[dict(material_rule_id=TRUST,text='原有客製文案')])
    assert text['content']=='原有客製文案' and 'recovered_for_route' not in text
