"""Network-isolated read-only checks on the worker mounts, including real session snapshots."""
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

DB = Path('/opt/china2go-ai/backend/data/app.db')


def replay(db, run_id, case, binding):
    from app.reception_v3.runtime import Decision
    body = db.connection().exec_driver_sql(
        'SELECT r.input_snapshot,r.decision FROM automation_runs r JOIN automation_sessions s '
        'ON s.id=r.session_id JOIN conversation_states c ON c.id=s.conversation_state_id '
        'WHERE r.id=? AND s.environment=? AND c.chatwoot_conversation_id=? '
        'AND c.tenant_id=1 AND s.inbox_binding_id=? AND r.status=?',
        (run_id, 'live', case, binding, 'completed')).one()
    snap, decision = map(json.loads, body)
    row = SimpleNamespace(memory=deepcopy(snap['profile']), id=-case, generation=1,
        controls={'route_variant': snap['route_variant'], 'v3':deepcopy(snap['state'])},
        messages=deepcopy(snap['messages']), virtual_now=snap['now'], conversation_state_id=None,
        environment='live', inbox_binding_id=binding)
    return row, snap, Decision.model_validate(decision).model_dump()


def probe(db):
    from app.reception_v3 import service as s, skills, interaction_followup as timer, winter_offer
    from app.reception_v3.runtime import Decision, departure_quote

    bundle = skills.compile_skills(db)
    assert len(bundle['routes']) == 11 and 'jiangnan_micro_5d' in bundle['routes']
    row, ctx, decision = replay(db,19829,2453,6)
    assert ctx['event'] == 'introduction_completed' and ctx['route_variant'] == s.ALI
    assert len(decision['messages']) == 1 and not decision['messages'][0]['asset_keys']
    route, parts = s.parts_for(db, row, bundle, decision, followup_context=ctx)
    assert route == s.ALI and [p['content_type'] for p in parts] == ['text','image','text','image','text']
    assert [p['content'] for p in parts[::2]] == s.CAPTIONS
    assert [p['asset_key'] for p in parts[1::2]] == s.PICTURES
    assert s._ali_approved_files(db, 1, parts[1::2])
    value = s.state(row)
    s.append_plan(row, value, parts, 'reply', 2, 19829, paragraphs=True)
    s.save(row,value)
    draft = [m for m in row.messages if m.get('status')=='draft']
    assert len(draft)==5 and all(p.get('kora_completion') for p in draft)
    for p in draft:
        assert not s.skip_revoked_contact(db,row,p)
        s.complete_delivery(row,p['id'],'simulated_delivered')
    assert not s.parts_for(db,row,bundle,decision,followup_context=ctx)[1]
    row, ctx, decision = replay(db,19829,2453,6)
    opt = dict(id='example',direction='incoming',content='不用發圖片，只要文字。')
    row.messages.append(opt)
    plain = s.parts_for(db,row,bundle,decision,followup_context=ctx)[1]
    assert len(plain)==1 and plain[0]['content_type']=='text'

    row, ctx, decision = replay(db,16356,2067,8)
    winter = winter_offer.ROUTE
    assert ctx['route_variant']==winter
    quote = departure_quote(bundle,winter,'2027-01-25','2027-01-31',ctx['now'],
                             party_size=2,group_type='shared')
    assert quote['status']=='quoted' and quote['price_cny']==9280 and quote['departure_examples']==['2027-01-28']
    row.messages.append(opt)
    result = s.parts_for(db,row,bundle,decision,followup_context=ctx)[1]
    assert all(p['content_type']=='text' for p in result)
    assert any('9280' in p['content'].replace(',','') for p in result)
    for start,end,allowed in [('2027-05-01','2027-05-31',False),('2027-01-25','2027-01-31',True)]:
        evidence={'start':start,'end':end}
        checks={}
        error = winter_offer.review(dict(skills=bundle,profile={},now=ctx['now']),{},None,
                                    evidence,checks,decision)
        assert (error is None)==allowed and (winter in checks)==allowed

    row.messages=[opt]
    row.memory={}
    ten='tibet_overview_10d'
    row.controls={'v3':{},'route_variant':ten}
    d=Decision(route_variant=ten,route_choice='selected',messages=[dict(text='西藏全覽10天')]).model_dump()
    assert [p['content'] for p in s.parts_for(db,row,bundle,d)[1]]==['西藏全覽10天']
    row.messages.append(dict(id='yes',direction='incoming',content='現在可以傳行程圖嗎？'))
    assert sum(p.get('content_type')=='image' for p in s.parts_for(db,row,bundle,d)[1])==1
    state={'interaction_round':'yes','interaction_policy':bundle['interaction_followup']}
    row.messages.append(dict(id='answer',direction='outgoing',content='文字說明',status='submitted'))
    timer.arm(state,{},row.messages,row.virtual_now)
    assert not timer.due(state,s.later(row.virtual_now,899)) and timer.due(state,s.later(row.virtual_now,900))
    timer.consume(state)
    timer.arm(state,{},row.messages,row.virtual_now)
    assert not timer.due(state,s.later(row.virtual_now,901))
    return {'routes':11,'plan_2453':[p.get('asset_key','text') for p in parts],
            'winter_2067':9280,'refusal_images':0,'consent_images':1,'interaction':[False,True,False]}


def main():
    assert __debug__
    backend, phase = Path(sys.argv[1]), sys.argv[2]
    assert phase in ('preflight','installed','active')
    sys.path.insert(0,str(backend))
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.reception_v3 import service
    assert Path(service.__file__).resolve()==backend/'app/reception_v3/service.py'
    engine=create_engine('sqlite://',creator=lambda:sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True,timeout=10))
    with Session(engine,autoflush=False) as db:
        db.connection().exec_driver_sql('PRAGMA query_only=ON')
        db.connection().exec_driver_sql('BEGIN')
        result=probe(db)
        db.rollback()
    print(json.dumps(dict(ok=True,phase=phase,**result)))


if __name__=='__main__':
    if not __debug__:
        raise RuntimeError('assertions_disabled')
    main()
