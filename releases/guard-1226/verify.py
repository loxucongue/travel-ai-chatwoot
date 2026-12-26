"""Replay advisor changes, monthly highlights, quotes, planning and prior 1.0 incidents with a read-only connection and isolated sessions. No real sends."""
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
import httpx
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
ADVISOR = ROOT/'releases/advisor26-d680c17f/releases/advisor-1226'
sys.path.insert(1,str(ADVISOR))
from verify_advisor import cases

assert Path(sys.modules[cases.__module__].__file__).resolve() == ADVISOR/'verify_advisor.py'
prior = ROOT/'releases/recovery-29071346/releases/recovery-1223'
last = ROOT/'releases/ali24-00707cac/releases/ali-1224'
current = ROOT/'releases/ali25-9c1958a8/releases/ali-1225'
budget = ROOT/'releases/budget25-3cbe2bdc/releases/budget-1225'
stage = ROOT/'releases/stage25-f3b5af97/releases/stage-1225'
quote = ROOT/'releases/quote26-9e2cbb0f/releases/quote-1226'
month = ROOT/'releases/month26-fd6285ae/releases/month-1226'
# Older releases reuse filenames. Keep each in its own
# namespace so imports cannot select one of the suites twice.
ali_cases = runpy.run_path(str(current/'verify_cases.py'), run_name='ali25_verify_cases')['cases']
budget_cases = runpy.run_path(str(budget/'verify_cases.py'), run_name='budget25_verify_cases')['cases']
stage_cases = runpy.run_path(str(stage/'verify_stage.py'), run_name='stage25_verify_cases')['cases']
month_cases = runpy.run_path(str(month/'verify_month.py'), run_name='month26_verify_cases')['cases']
# Keep older extras such as model_transport even if this worker only changes
# reply composition. Newer files override earlier layers in their original order.
artifacts = {}
for layer in (prior, last, current, budget, stage, quote, month, ADVISOR, HERE):
    for name, digest in json.loads((layer/'manifest.json').read_bytes()).items():
        artifacts[name] = (layer/'built'/name, digest)
for name, (path, digest) in artifacts.items():
    assert sha256(path.read_bytes()).hexdigest() == digest
    assert (Path.cwd()/'app'/name).read_bytes() == path.read_bytes()
    build.CHANGES[name] = str(path)


# The original quote26 suite expects one bubble for 19758. Keep its full replay
# and receipt assertions, extending that case to require a separate second bubble.
def verify_previous_quotes(db, original, bundle, ti, service, runtime, consultation):
    assert db.execute(text('pragma query_only')).scalar_one() == 1
    assert not runtime.settings.outbound_enabled and not runtime.settings.chatwoot_write_enabled
    ten = 'tibet_overview_10d'

    def replay(n, *, repair=None, checks=0):
        x, old = original(n)
        x['skills'] = bundle
        history = json.loads(db.execute(text('select trace from automation_runs where id=:n'),
                                        {'n': n}).scalar_one())['logs']
        interpretation = next(l for l in history if l.get('interpretation'))
        if n == 19758:
            # Reuse the persisted inference as-is. A missing or stale ID would
            # make from_run ignore it even if the model field contains a month.
            incoming = x['messages'][-1]
            assert incoming['direction'] == 'incoming' and not incoming.get('private')
            assert interpretation.get('customer_message_ids') == [incoming['id']], '19758 stored round mismatch'
            observed = service.route_understanding_from_run(SimpleNamespace(
                input_snapshot=x, trace={'logs': history}))
            assert observed and consultation._month_window(observed['travel_time'], incoming, {}) == (
                [5, 6], '2027-05', '2027-06'), '19758 missing original month evidence'
        # Re-run the historical tool arguments, never feed a stored tool result to the checker.
        calls = [c for l in history for c in l.get('tool_calls', []) if c['name'] == 'get_departure_quote']
        assert len(calls) == checks, n
        responses = [dict(content=None, tool_calls=[dict(id=f'quote{i}', type='function',
                      function=dict(name=c['name'], arguments=c['arguments']))]) for i, c in enumerate(calls)]
        drafts = [old] if repair is None else [old, repair(deepcopy(old))]
        responses.extend(dict(content=json.dumps(d, ensure_ascii=False)) for d in drafts)

        def offline(payload, timeout):
            assert responses, n
            return httpx.Response(200, request=httpx.Request('POST', 'https://offline.invalid'),
                json=dict(choices=[dict(message=responses.pop(0))], usage=dict(prompt_tokens=12, completion_tokens=2)))

        saved = (deepcopy(interpretation['interpretation']), [deepcopy(interpretation)], 'offline')
        row = ti._row(x, db)
        assert row.environment == 'evaluation' and row.conversation_state_id is None
        assert not any(m.get('status') == 'draft' for m in row.messages)
        start = len(row.messages)
        with patch.object(runtime.settings, 'reception_route_understanding_enabled', True), \
                patch.object(runtime, 'interpret', return_value=saved), \
                patch.object(runtime, '_post_with_deadline', offline), \
                patch.object(httpx.Client, 'send', side_effect=AssertionError('external request')), \
                patch.object(httpx.AsyncClient, 'send', side_effect=AssertionError('external request')):
            d, logs, _ = runtime.run_agent(deepcopy(x))
            assert not responses, n
            if n == 19758:
                replayed = service.route_understanding_from_run(SimpleNamespace(
                    input_snapshot=x, trace={'logs': logs}))
                assert replayed == observed, '19758 replay lost month evidence'
            ti._run(service, row, bundle, d, db=db, trace={'logs': logs}, snapshot=x, rid=-n)
            if n == 19758:
                dialogue = row.memory['_route_dialogue']
                assert dialogue['run_id'] == -n and dialogue['travel_time'] == observed['travel_time']
            batch = row.messages[start:]
            assert all(m['status'] == 'draft' and m['run_id'] == -n for m in batch)
            if d['action'] == 'reply':
                index, = [i for i, m in enumerate(batch) if m.get('fare_route')]
                part = batch[index]
                request = service.state(row)['pending_fare']
                assert part['fare_request_id'] == request['request_id'] == x['messages'][-1]['id']
                assert part['fare_route'] == request['route']
                # Text or images ahead of the actual price cannot settle the request.
                if index:
                    ti._deliver(service, row, limit=index)
                    assert service.state(row).get('pending_fare') == request
                ti._deliver(service, row, limit=1)
                assert row.messages[start + index]['status'] == 'simulated_delivered'
                assert not service.state(row).get('pending_fare')
                ti._deliver(service, row)
                assert all(m['status'] == 'simulated_delivered' for m in row.messages[start:])
            else:
                assert d['action'] == 'handoff' and not batch and service.state(row).get('handoff')
        return old, d, logs, row.messages[start:]

    def verified_tiers(sent):
        price, = [m['content'] for m in sent if m.get('fare_route') == ten]
        assert consultation.fare_amounts(price) == {12880, 12680, 12480}
        for label, amount in [('1位／2位／3位拼團', '12,880'), ('4位／5位拼團', '12,680'), ('6位獨立包團', '12,480')]:
            assert any(label in line and amount in line for line in price.splitlines())
        assert all('6位拼團' not in m['content'] for m in sent)
        return price

    old, d, logs, sent = replay(19770, checks=1)
    lead = old['messages'][-1]['text']
    assert consultation.fare_lead(lead) and not consultation.fare_amounts(lead)
    assert any(l.get('fare_recovery') == 'verified_size_options' for l in logs)
    assert lead in verified_tiers(sent) and not any(m['content'] == lead for m in sent)
    assert d['profile']['_offered_departure_check']['result']['price_cny'] == 12880
    print('PASS 2441/19770 verified Sep tiers in one bubble, pending until simulated price receipt', flush=True)

    def corrected(draft):
        # Historical generation was superseded. This is a *simulated* retry on a detached copy.
        quote, = [m for m in draft['messages'] if m.get('quote_options')]
        assert '6位拼團' in quote['text'] and 'price_group_12880_private_6' in quote['quote_options']
        quote['text'] = ''
        return draft

    _, d, logs, sent = replay(19771, repair=corrected)
    assert d['action'] == 'reply' and sum(bool(l.get('fare_issue')) for l in logs) == 1
    verified_tiers(sent)
    print('PASS 2441/19771 superseded draft rejected, simulated retry renders 6 private at 12480', flush=True)

    old, d, logs, sent = replay(19773, repair=lambda draft: draft)
    assert '上面給您的優惠價' in old['messages'][0]['text']
    assert sum(bool(l.get('fare_issue')) for l in logs) == 2
    assert d['action'] == 'handoff' and not sent
    print('PASS 2441/19773 repeated false price reference blocked, no customer draft', flush=True)

    old, _, _, sent = replay(19758, checks=2)
    quote, highlight = sent
    assert quote['plan_id'] == highlight['plan_id'] and quote['confirmed_at'] < highlight['confirmed_at']
    assert not quote.get('month_highlight') and isinstance(highlight.get('month_highlight'), dict)
    meta = highlight['month_highlight']
    assert meta['round_id'] == quote['fare_request_id'] and meta['route'] == quote['fare_route']
    assert meta['months'] == [5, 6] and meta['story'] == 'green'
    assert not any(highlight.get(k) for k in ('fare_route','fare_request_id','post_quote_minutes',
                                             'interaction_touch','contact_invitation','asset_key'))
    assert highlight['content'].strip() and not consultation.fare_amounts(highlight['content'])
    assert quote['fare_route'] == 'tibet_essence_8d' and quote['content'] == old['messages'][0]['text']
    assert consultation.fare_amounts(quote['content']) == {9480}
    assert all(t in quote['content'] for t in ('5/6', '6/30', '包含', '不含'))
    print('PASS 2440/19758 preserved round IDs, unchanged 8d May-Jun fare 9480 and terms followed by one highlight', flush=True)

    old, _, _, sent = replay(19729)
    lead = old['messages'][0]['text']
    assert old['messages'][1]['script_id'] == 'price_shared_1' and consultation.fare_lead(lead)
    price, = [m['content'] for m in sent if m.get('fare_route') == 'peach_11d_2027']
    assert lead in price and consultation.fare_amounts(price) == {12780}
    assert not any(m['content'] == lead for m in sent)
    print('PASS 2297/19729 peach 11d lead and actual 12780 fare in the same bubble', flush=True)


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
    # Only permit blank lines between intact rows, including one before
    # the month question. Names, conditions, prices and punctuation stay exact.
    card = drafted['content']
    assert card.replace('\n\n','\n') == part['text'].replace('\n\n','\n')
    assert '\n\n\n' not in card and '\n\n包含：' in card
    assert '\n\n' + part['text'].splitlines()[-1] in card
    assert drafted['post_quote_minutes']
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
    verify_previous_quotes(db, original, bundle, ti, service, runtime, consultation)
    month_cases(db, original, bundle, ti, service, runtime, consultation)
    cases(db, original, bundle, ti, service, runtime, consultation)
    from app.engagement_labels import remote_title
    labels = {v for v, in db.execute(text("select distinct label from conversation_label_additions "
                                         "where label like '%・%'"))}
    assert '高價值・整團' in labels and '敏感・轉真人' in labels
    known = {v for v in labels if remote_title(v) != v}
    assert len(known) >= 7 and all(remote_title(v) == v.replace('・','-') for v in known)
    assert remote_title('已開口') == '已開口'
    assert db.execute(text("select count(distinct c.id) from conversation_states c join inbox_bindings i "
        "on c.inbox_binding_id=i.id where c.chatwoot_conversation_id in (26,261) and i.status='inactive' "
        "and c.tenant_id=1")).scalar_one() == 2
    print('PASS historic labels and retired inbox isolation prerequisites',flush=True)
    for rid in (11557,12950):
        x,d=original(rid)
        assert service._sensitive_update(x,d).get('reception_status') == 'sensitive'
        assert not service._sensitive_update({**x,'buffered_questions':[]},d)
        row=ti._row(x,db)
        service.apply_decision(db,row,SimpleNamespace(input_snapshot=x, trace={}),bundle,d)
        assert row.controls['human'] and service.state(row)['handoff_type']=='sensitive'
        assert not any(m.get('status')=='draft' for m in row.messages)
        assert not row.due_at
    print('PASS sensitive handoff 1463/1644 silent and only on fresh classification',flush=True)
    assert db.execute(text('pragma query_only')).scalar_one()==1
runpy.run_path(str(ACTIVE/'replay.py'),run_name='__main__')
print('PASS verified guard26',flush=True)
