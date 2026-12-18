"""Read-only regression on original decisions. No agent calls or channel clients."""
import sys, os, json, hashlib
from pathlib import Path
from copy import deepcopy
from types import SimpleNamespace
from sqlalchemy import create_engine,text
from sqlalchemy.orm import Session
root=Path('/opt/china2go-ai/backend')
os.chdir(root)
sys.path.insert(0,str(root))
from app.reception_v3 import service as s
from app.reception_v3.runtime import Decision
assert hashlib.sha256(Path(s.__file__).read_bytes()).hexdigest()==sys.argv[1]
engine=create_engine('sqlite:///file:/opt/china2go-ai/backend/data/app.db?mode=ro&uri=true')
db=Session(engine)
db.execute(text('pragma query_only=1'))
def read(n):
    record=db.execute(text('select input_snapshot, decision, inbox_binding_id from automation_runs a join automation_sessions b on a.session_id=b.id where a.id=:n'),{'n':n}).one()
    x,d=map(json.loads,record[:2])
    row=SimpleNamespace(messages=x['messages'],controls={'v3':x['state'],'route_variant':x['route_variant']},
        memory=x['profile'],virtual_now=x['now'],inbox_binding_id=record[2],conversation_state_id=None,environment='live')
    return row,x['skills'],d
def media(parts):
    return [m['media_id'] for m in parts if m.get('media_id')]
def plan(r,b,d):
    return s.parts_for(db,r,b,d)[1]
ali='tibet_ali_15d'
for n in (17798,17737):
    r,b,d=read(n)
    p=plan(r,b,d)
    print(n,media(p),flush=True)
    assert media(p)==[198,178,177] and p[0]['media_id']==198
    assert '文布南村' in p[1]['content']
    assert not any(x.get('post_quote_minutes') for x in p[:2])
    assert sum(bool(x.get('post_quote_minutes')) for x in p)==1
    for status in ['draft','cancelled','failed','sent','read','submitted','delivered']:
        rr=deepcopy(r)
        rr.messages.append(dict(p[0],direction='outgoing',status=status))
        assert media(plan(rr,b,d)).count(198)==int(status in ('draft','cancelled','failed')),status
    no=deepcopy(d)
    for m in no['messages']:m['include_itinerary']=False
    assert 198 not in media(plan(r,b,no))
    manual=deepcopy(d)
    manual['messages'][0]['asset_keys'].append('ali15_map')
    assert media(plan(r,b,manual)).count(198)==1
    assert 198 not in media(plan(r,b,{**d,'opt_out':True}))
    rr=deepcopy(r)
    rr.messages.append(dict(p[0],direction='outgoing',status='read'))
    interrupted=plan(rr,b,manual)
    assert media(interrupted)==[178,177] and interrupted[0]['content']==p[1]['content']
    assert plan(r,b,{**d,'messages':[], 'action':'wait'})==[]
    assert plan(r,b,{**d,'messages':[], 'action':'handoff'})==[]
    only=deepcopy(d)
    only['messages']=[m for m in only['messages'] if m['is_trip_quote']]
    assert media(plan(r,b,only))==[198]
    only['messages'][0]['include_itinerary']=False
    assert not media(plan(r,b,only))
    assert not media(plan(r,b,{**only,'route_choice':'unchanged','messages':[dict(only['messages'][0],is_trip_quote=False,include_itinerary=True,text='機票另計')]}))
r,b,d=read(17797)
assert d['start_introduction']
assert s.begin_intake(r,s.state(r),b,ali,db=db)
drafts=[m for m in r.messages if m.get('status')=='draft']
assert [m['content_type'] for m in drafts]==['image','text','input_select']
assert media(drafts)==[198]
for m in drafts:m['status']='read'
continued=plan(r,b,d)
assert 198 not in media(continued)
assert not any(m['content']==drafts[1]['content'] for m in continued)
assert 177 in media(continued) and 178 in media(continued)
r,b,d=read(17798)
r.messages.extend(drafts)
assert media(plan(r,b,d))==[178,177]
assert len(b['routes'])==10
results={}
for name,spec in b['routes'].items():
    r,_,_=read(17797)
    r.controls['route_variant']=name
    parts=s.first_look(db,r,b,name)
    results[name]=media(parts)
    if name.startswith(('tibet_', 'peach_')):
        assert parts and parts[-1]['content'],name
        if name=='tibet_winter_8d':
            assert not media(parts) and '仁龍巴' in parts[-1]['content']
        else:
            assert len(media(parts))==1 and parts[0]['asset_key'] in spec['groups']['itinerary_overview']['assets']
        prev=deepcopy(r)
        prev.messages.extend(drafts)
        if name!=ali:assert media(s.first_look(db,prev,b,name))==media(parts)
        normal=Decision(route_variant=name,start_introduction=True).model_dump()
        actual=plan(r,b,normal)
        assert all(media(actual).count(i)==1 for i in media(parts))
    else:
        assert not parts
print('PASS',results,flush=True)
db.close()
