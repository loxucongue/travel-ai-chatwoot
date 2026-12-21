"""Run from replay.py with the same read-only session and no external network."""
from app.reception_v3 import route_followup, post_quote, large_party
from app.reception_v3.route_understanding import DecisionContractError, contract_failure
from build import OLD, OLD_ROOT

# Baseline is the exact installed worker, not the older shared source.
def previous(name):
    source=(OLD_ROOT/(name+'.new')).read_bytes()
    assert hashlib.sha256(source).hexdigest()==OLD[name]
    module={'__file__':str(root/'app/reception_v3'/(name+'.py')), '__name__':'baseline_'+name}
    exec(compile(source,name,'exec'),module)
    return SimpleNamespace(**module)


prev = previous('skills')
old_consult = previous('consultation')
before=prev.compile_skills(db)
after=deepcopy(bundle)
assert before.pop('digest') != after.pop('digest')
old_product=before['routes'][ali]
updated=after['routes'][ali]
assert old_product.pop('guidance')!=updated.pop('guidance')
assert old_product['followup_policy'].pop('guidance')!=updated['followup_policy'].pop('guidance')
for product in [old_product,updated]:
    info=next(item for item in product['facts'] if item['id']==ali+'.fitness')
    old=info.pop('text')
    assert '5,630' in old and '醫師' in old
assert before==after, 'a price, media, interval, other route or unrelated configuration changed'
for compact in (False,True):
    guide=skills.SkillRegistry(bundle).load('tibet-ali-15d', compact=compact)['instructions']
    assert '普通拼團的介紹完成' in guide and '深入諮詢' in guide and '開場選單' in guide
    for stale in ('介紹完成事件要先接續','尚未問體能及65歲','1–3人問「','體能年齡依介紹完成流程了解','再介紹及體能/月分'):
        assert stale not in guide, stale
print('PASS exact old-vs-new bundle, full and compact registry, ten route comparison',flush=True)

for n in (18543,18396,18383,18296,18076):
    x,d=original(n)
    x['skills']=bundle
    assert consultation.ali_intro(x)
    assert old_consult.validation_error(deepcopy(d),x) is None
    try:
        consultation.validation_error(deepcopy(d),x)
    except DecisionContractError as e:
        assert contract_failure(e)
    else:
        raise AssertionError(('expected old survey, repeated intake, or stale fitness timer',n))
    fixed=runtime.Decision(action='reply',route_variant=ali,followup_checkpoint='month_wait',
        messages=[dict(text='轉山這兩天導遊都會陪著走，您是想來朝聖，還是想近距離看看岡仁波齊呢？',question_topic='concern')]).model_dump()
    result=replay(x,d,fixed,'本輪是阿里普通拼團介紹收尾')
    assert not route_followup.validation_error(result,x)
    state=deepcopy(x['state'])
    assert route_followup.apply(state,result,bundle,ali,x['profile'])==1440
    assert state['route_checkpoint']=='month_wait'
    assert not result['notify_contact'] and not result['start_introduction']
    print('PASS intro replay',n,flush=True)

# Existing intent and special timers retain priority.
x,d=original(18095)
x['skills']=bundle
assert not consultation.ali_intro(x)
assert old_consult.validation_error(deepcopy(d),x)==consultation.validation_error(deepcopy(d),x)
assert d['followup_checkpoint']=='quote_wait' and route_followup.apply({},d,bundle,ali,x['profile'])==180
for profile in [{'party_size':6},{'party_size_min':7},{'party_size':4,'group_type':'private'}]:
    assert large_party.policy_for(bundle,ali,profile)
    assert not consultation.ali_intro(dict(x,profile=profile,state={}))
for event,checkpoint,minutes in [('customer_message','fitness_wait',5),('silence_due','fitness_read_check',30),
                                  ('silence_due','fitness_unread_wait',60),('silence_due','contact_wait',720)]:
    case=dict(x,event=event,state={},profile={})
    decision=runtime.Decision(route_variant=ali,followup_checkpoint=checkpoint,
        messages=[dict(text='您平常有健走習慣嗎？')]).model_dump()
    assert consultation.validation_error(decision,case) is None
    assert route_followup.apply({},decision,bundle,ali,{})==minutes
x,d=original(18296)
x['skills']=bundle
x['buffered_questions']=[{'id':'difficulty','direction':'incoming','content':'徒步有多難？我該做什麼準備？'}]
assert not consultation.ali_intro(x)
assert not consultation.validation_error(d,x)
assert route_followup.apply({},d,bundle,ali,{})==5
now=x['now']
sent=[dict(id='quote',plan_id='quote-plan',direction='outgoing',status='sent',post_quote_minutes=5)]
value={}
assert post_quote.arm(value,{},sent,'quote-plan',now)
assert value['next_check_minutes']==5
assert not post_quote.arm(value,{},sent,'quote-plan',now)
for key in ('handoff','opt_out','lead_assist','human_followup'):
    assert not post_quote.arm({key:True},{},sent,'quote-plan',now)
assert not post_quote.arm({},dict(contact_capture_declined=True),sent,'quote-plan',now)
for key in bundle['routes']:
    if key==ali:continue
    x.update(route_variant=key,buffered_questions=[],state={'introduction_route':key})
    assert old_consult.task(x)==consultation.task(x)
    assert old_consult.validation_error(deepcopy(d),x)==consultation.validation_error(deepcopy(d),x)
print('PASS difficulty, lead and quote timers, contact refusal, large and private routes, unaffected wrap-up tasks',flush=True)

