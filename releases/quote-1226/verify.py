"""Replay the quote, planning and prior 1.0 incidents with a read-only connection and isolated sessions. No real sends."""
from pathlib import Path
from copy import deepcopy
from types import SimpleNamespace
from collections import defaultdict
from unittest.mock import patch
from hashlib import sha256
import json
import os
import runpy
import sys
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

HERE = Path(__file__).resolve().parent
ROOT = Path('/opt/china2go-ai')
ACTIVE = ROOT/'releases/ali-8457813e/releases/ali-1222'
assert Path.cwd() == ROOT/'backend' and sys.argv[1] in ('registered','live')
# The live phase replays against the running code, with the same isolation
# as preflight. Only explicit read-only sessions see the production database.
os.environ.update(APP_PROFILE='evaluation', DATABASE_URL='sqlite://', OUTBOUND_MODE='disabled',
                  CHATWOOT_WRITE_ENABLED='false', LIVE_SOP_ENABLED='false')
sys.path[:0] = [os.getcwd(),str(ACTIVE)]
import build
import test_intro as ti
import campaign
from app.reception_v3 import consultation, service, skills, runtime
from app.reception_v3.route_understanding import DecisionContractError
from app.reception_v3.material_rules import rule_digest
from app.reception_v3.message_references import validate_references
from app.reception_v3.route_choice import reply_route

assert runtime.settings.app_profile == 'evaluation' and runtime.settings.database_url == 'sqlite://'
assert runtime.settings.outbound_mode == 'disabled' and not runtime.settings.chatwoot_write_enabled
assert not runtime.settings.live_sop_enabled
from verify_quote import cases

assert Path(sys.modules[cases.__module__].__file__).resolve() == HERE/'verify_quote.py'
prior = ROOT/'releases/recovery-29071346/releases/recovery-1223'
last = ROOT/'releases/ali24-00707cac/releases/ali-1224'
current = ROOT/'releases/ali25-9c1958a8/releases/ali-1225'
budget = ROOT/'releases/budget25-3cbe2bdc/releases/budget-1225'
stage = ROOT/'releases/stage25-f3b5af97/releases/stage-1225'
# Older releases reuse filenames. Keep each in its own
# namespace so imports cannot select one of the suites twice.
ali_cases = runpy.run_path(str(current/'verify_cases.py'), run_name='ali25_verify_cases')['cases']
budget_cases = runpy.run_path(str(budget/'verify_cases.py'), run_name='budget25_verify_cases')['cases']
stage_cases = runpy.run_path(str(stage/'verify_stage.py'), run_name='stage25_verify_cases')['cases']
# Keep older extras such as model_transport even if this worker only changes
# reply composition. Newer files override earlier layers in their original order.
artifacts = {}
for layer in (prior, last, current, budget, stage, HERE):
    for name, digest in json.loads((layer/'manifest.json').read_bytes()).items():
        artifacts[name] = (layer/'built'/name, digest)
for name, (path, digest) in artifacts.items():
    assert sha256(path.read_bytes()).hexdigest() == digest
    assert (Path.cwd()/'app'/name).read_bytes() == path.read_bytes()
    build.CHANGES[name] = str(path)


def verify_current():
    from app.reception_v3 import interaction_followup as interaction
    # Existing drafts must fail both the route-specific and normal enforcement paths.
    x, d = original(19273)
    x['skills'] = bundle
    view = consultation.verified_date_context(x)
    assert view.get('ali_button_touch') and view.get('product_title_message_ids')
    assert consultation._ali_button_error(d, view) and consultation.validation_error(deepcopy(d), view)
    assert not interaction._ali_quote_this_turn(original(18847)[0])
    assert interaction._ali_quote_this_turn(original(18849)[0])
    print('PASS 2339 button-only follow-up and 2338 post-quote routing', flush=True)
    x, d = original(18842)
    x['skills'] = bundle
    view = consultation.verified_date_context(x)
    assert view['product_title_message_ids']
    assert not view['profile']['_route_dialogue']['travel_time']['start']
    assert 'departure' not in view['profile']['_consultation_needs']
    try:
        runtime._ali_resolve_quotes(runtime.Decision.model_validate(d).model_dump(), view, {})
    except ValueError as err:
        assert '不可自行填寫' in str(err)
    else:
        raise AssertionError('unverified price accepted')
    price = runtime.Decision(messages=[dict(script_id='price_ali_from',is_trip_quote=True)],
                             profile={'inquiry_status':'price_asked'},followup_checkpoint='month_wait').model_dump()
    runtime._ali_resolve_quotes(price, view, {})
    part, = price['messages']
    assert part['is_trip_quote'] and '6～9月，每月10號出發' in part['text']
    assert '24,800起／人' in part['text'] and '26,800' not in part['text']
    assert all(t in part['text'] for t in ('包含：','不含：','轉山兩段接駁車','單人房差','酒店早餐','哪個月份'))
    row = ti._row(x, db)
    ti._run(service,row,bundle,price,db,snapshot=x,rid=-18842)
    ti._deliver(service,row)
    drafted, = [m for m in row.messages if m.get('run_id') == -18842]
    assert drafted['content']==part['text'] and drafted['post_quote_minutes']
    assert service.state(row)['post_quote_pending']
    for month in (6,7,8,9):
        day = f'2027-{month:02}-10'
        monthly = {**view, 'route_understanding':{'travel_time':{'start':day[:7]}}}
        verified = {}
        result = runtime.departure_quote(bundle,campaign.ALI,day,day,view['now'],party_size=2,group_type='shared')
        runtime._ali_collect(verified,dict(route=campaign.ALI,start=day,end=day,result=result))
        choice = runtime.Decision(messages=[dict(script_id=result['script_id'])]).model_dump()
        runtime._ali_resolve_quotes(choice, monthly, verified)
        rendered = choice['messages'][0]['text']
        assert '10日' not in rendered and '/10' not in rendered and f'2027年{month}月' in rendered
        assert ('24,800' if month==6 else '26,800') in rendered and '起／人' not in rendered
        assert '包含：' in rendered and '不含：' in rendered
    print('PASS 2338 old price rejected, approved card, timer and 4 monthly prices', flush=True)


def continuity():
    x, d = original(19074)
    assert consultation._short_answer(x)[0] == 'ack'
    assert consultation.validation_error(deepcopy(d), x)
    x, d = original(19089)
    x['skills'] = bundle
    assert consultation._short_answer(x)[0] == 'solo'
    assert 'companions' not in consultation.task(x)['missing_topics']
    assert '獨自' in consultation.validation_error(deepcopy(d), x)
    good = deepcopy(d)
    good.update(party_evidence=None, need_evidence=[], profile={},
                messages=[dict(text='了解，您是一位出發～想先看看單人報名怎麼安排住宿嗎？',question_topic='concern')])
    calls = []
    def respond(payload,*args,**kw):
        calls.append(str(payload['messages']))
        msg = json.dumps([d,good][len(calls)-1], ensure_ascii=False)
        data = {'choices':[{'message':{'content':msg}}],'usage':{}}
        return SimpleNamespace(json=lambda:data,raise_for_status=lambda:None,extensions={})
    with patch.object(runtime,'interpret',return_value=(None,[],None)), patch.object(runtime,'_post_with_deadline',respond):
        result, logs, _ = runtime.run_agent(deepcopy(x))
    assert len(calls)==2 and '本輪已明確單人' in calls[0] and '獨自' in calls[1]
    assert result['profile']['party_size']==1 and result['party_evidence']['quote']=='單人旅遊'
    assert {i['topic']:i['status'] for i in result['need_evidence']} == {'party':'known','companions':'known'}
    assert [m['text'] for m in result['messages']] == [good['messages'][0]['text']]
    row = ti._row(x, db)
    ti._run(service,row,bundle,result,db,snapshot=x,rid=-19089)
    assert row.memory['party_size']==1 and row.memory['_consultation_needs']['companions']['status']=='known'
    assert [m['content'] for m in row.messages if m.get('run_id') == -19089] == [good['messages'][0]['text']]
    print('PASS 2186 old ack/solo replies rejected, one simulated correction, memory and single draft',flush=True)


def historical():
    records = db.execute(text("""select a.id, s.inbox_binding_id, a.session_id, a.generation
        from automation_runs a not indexed join automation_sessions s on s.id=a.session_id
        join inbox_bindings b on s.inbox_binding_id=b.id where b.tenant_id=1 and a.id between 18929 and 19134
        and a.error_code='followup_requires_material_rule' order by a.id""")).all()
    assert len(records)==89
    outcomes = defaultdict(list)
    for n,binding,sid,generation in records:
        x,d=original(n)
        x['skills']=bundle
        row=ti._row(x,db)
        row.id, row.generation, row.inbox_binding_id = sid, generation, binding
        decision=runtime.Decision.model_validate(d).model_dump()
        assert x['event']=='silence_due'
        try:
            ref=runtime._followup_reference_view(decision,x)
            validate_references(ref,bundle,reply_route(
                decision,x['profile'],decision['route_variant'] or x['route_variant']))
        except (ValueError,DecisionContractError):
            outcomes['needs_correction'].append(n)
            continue
        try:
            ti._run(service,row,bundle,decision,db,snapshot=x,rid=-n)
        except DecisionContractError as exc:
            assert not any(m.get('run_id')==-n for m in row.messages)
            outcomes['blocked_'+str(exc)[:52]].append(n)
            continue
        batch=[m for m in row.messages if m.get('run_id')==-n]
        if not batch:
            outcomes['no_draft'].append(n)
            continue
        assert len({p['plan_id'] for p in batch})==1 and len({p['material_rule_id'] for p in batch})==1
        rid=batch[0]['material_rule_id']
        rule=next(r for r in bundle['material_rules'] if r['id']==rid)
        assert x['route_variant'] in rule['route_variants']
        for p in batch:
            assert p['status']=='draft' and p['proactive'] and not p.get('contact_invitation')
            assert p['material_rule_digest']==rule_digest(rule)
            assert not p.get('is_trip_quote') and not p.get('interaction_touch')
        ali=x['route_variant']==campaign.ALI
        if not ali:
            assert all(p.get('recovered_for_route')==x['route_variant'] for p in batch)
            assert [p['asset_key'] for p in batch if p.get('asset_key')] and all(
                p['asset_key'] in rule['asset_keys'] for p in batch if p.get('asset_key'))
        if any(service.skip_revoked_contact(db,row,p) or
               service.skip_undecided_delivery(row,p,bundle['silence']) for p in batch):
            outcomes['revoked'].append(n)
            continue
        for p in batch:
            service.complete_delivery(row,p['id'],'simulated_delivered')
        assert all(m['status']=='simulated_delivered' for m in row.messages if m.get('run_id')==-n)
        outcomes['ali' if ali else 'recovered'].append(n)
    print('HISTORICAL',json.dumps(dict(outcomes)),flush=True)
    print('COUNTS',json.dumps({k:len(v) for k,v in outcomes.items()}),flush=True)
    accepted=outcomes['recovered']+outcomes['ali']
    assert 18999 in outcomes['recovered'], '2147 material recovery regression'
    assert 18961 in outcomes['recovered'] and 18939 in outcomes['ali'] and len(outcomes['recovered'])>=50
    assert 18940 not in accepted and 18963 not in accepted
    assert sum(map(len,outcomes.values()))==89

with Session(create_engine('sqlite:///file:/opt/china2go-ai/backend/data/app.db?mode=ro&uri=true')) as db:
    db.execute(text('pragma query_only=1'))
    assert db.execute(text('pragma query_only')).scalar_one() == 1
    def original(n):
        return tuple(map(json.loads,db.execute(text(
            'select input_snapshot,decision from automation_runs where id=:n'),{'n':n}).one()))
    bundle=skills.compile_skills(db)
    verify_current()
    historical()
    continuity()
    ali_cases(db, original, bundle, ti, service, runtime, consultation)
    budget_cases(db, original, bundle, ti, service, runtime, consultation)
    stage_cases(db, original, bundle, ti, service, runtime, consultation)
    cases(db, original, bundle, ti, service, runtime, consultation)
    assert db.execute(text('pragma query_only')).scalar_one()==1
runpy.run_path(str(ACTIVE/'replay.py'),run_name='__main__')
print('PASS verified quote26',flush=True)
