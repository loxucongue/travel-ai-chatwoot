"""Offline 1.0 regression inside a read-only, network-isolated worker view."""
import sys, json, hashlib, os, runpy
from pathlib import Path
from types import SimpleNamespace
from copy import deepcopy
from unittest.mock import patch
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from build import HERE, BASE, SERVICE

root=Path('/opt/china2go-ai/backend')
sys.path.insert(0,str(root))
from app.reception_v3 import skills, interaction_followup as interaction, consultation, runtime, service

for mod in (skills,interaction,consultation,service):
    name=Path(mod.__file__).stem
    digest=hashlib.sha256(Path(mod.__file__).read_bytes()).hexdigest()
    assert digest == (SERVICE if mod is service else hashlib.sha256((HERE/(name+'.new')).read_bytes()).hexdigest())
db=Session(create_engine('sqlite:///file:/opt/china2go-ai/backend/data/app.db?mode=ro&uri=true'))
db.execute(text('pragma query_only=1'))
bundle=skills.compile_skills(db)
ali='tibet_ali_15d'
assert len(bundle['routes'])==10
spec=bundle['routes'][ali]
caption=spec['groups']['trekkers']['text']
assert '全程陪走' in caption and '急救' in caption and '馬匹' not in caption and '背夫' not in caption
assert '5,630' in spec['groups']['kora']['text']
assert 'trekkers' in spec['introduction_sequence']
assert any('費用另計' in f['text'] and '不能保證全段' in f['text'] for f in spec['facts'])
assert any('背夫' in s.get('answer_text','') for s in spec['scripts'])
assert all('導遊會照顧團員的行進狀況' not in str(item) for item in spec.values())
print('compiled 10 routes, guide/caption, safety, on-demand extras and price exclusions OK',flush=True)


def original(n):
    row=db.execute(text('select input_snapshot,decision from automation_runs where id=:n'),dict(n=n)).one()
    return tuple(map(json.loads,row))


def replay(x, bad, valid, expected):
    calls=[]
    def respond(payload,*args,**kwargs):
        calls.append(str(payload['messages']))
        d=[bad,valid][len(calls)-1]
        body={'choices':[{'message':{'content':json.dumps(d,ensure_ascii=False)}}], 'usage':{}}
        return SimpleNamespace(json=lambda:body,raise_for_status=lambda:None,extensions={})
    # Exercise the real orchestration and retry with a recorded first answer
    # and a synthetic second answer. No calls to providers or channel clients.
    with patch.object(runtime,'interpret',return_value=(None,[],None)), patch.object(runtime,'_post_with_deadline',respond):
        result,logs,_=runtime.run_agent(deepcopy(x))
    assert len(calls)==2 and expected in calls[0]
    assert any(l.get('status')=='invalid_json' for l in logs)
    assert [m['text'] for m in result['messages']]==[m['text'] for m in valid['messages']]
    return result


x,d=original(18515)
assert x['event']=='customer_message' and x['buffered_questions'][-1]['content']=='兩位'
x['skills']=bundle
assert 'party' not in consultation.task(x)['missing_topics']
assert consultation.validation_error(deepcopy(d),x)
clean=deepcopy(d)
clean['messages']=clean['messages'][:1]
result=replay(x,d,clean,'已答2位')
assert result['profile']['party_size']==2
assert result['party_evidence']['message_id']==x['buffered_questions'][-1]['id']
memory=consultation.memory_updates(result,x['messages'],x['profile'])
assert memory['_consultation_needs']['party']['status']=='known'
assert memory['_party_evidence']['quote']=='兩位'
print('2295: answered burst, duplicate blocked, count and citation retained',flush=True)

x,d=original(18520)
assert x['event']=='interaction_due' and x['profile']['discussion_route']==ali and x['route_variant']!=ali
x['skills']=bundle
assert interaction.validation_error(d,x)
clean=deepcopy(d)
clean['messages'][0]['text']='兩天精華轉山都有導遊陪走，您是想朝聖，還是想近距離看看岡仁波齊呢？'
result=replay(x,d,clean,'全程陪走')
assert not interaction.validation_error(result,x)
assert not interaction.validation_error({'action':'wait','messages':[]},x)
print('2295: 15 min interest decision and abstention passed',flush=True)
x,d=original(17797)
r=SimpleNamespace(messages=x['messages'], controls={'v3':x['state'],'route_variant':x['route_variant']},
                  memory=x['profile'],virtual_now=x['now'],inbox_binding_id=6,conversation_state_id=None,environment='live')
plan=service.parts_for(db,r,bundle,d)[1]
assert sum(p['content']==caption for p in plan)==1
assert not any('需要背夫或馬匹' in p['content'] for p in plan)
exec(compile((HERE/'intro_replay.py').read_bytes(),'intro_replay.py','exec'))
db.close()
sys.argv=[str(HERE.parent/'itinerary-1218/replay.py'), SERVICE]
runpy.run_path(sys.argv[0],run_name='__main__')

