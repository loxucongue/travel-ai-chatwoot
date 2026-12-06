"""Actual production model, candidate modules, no channel writes or customer DB changes."""
import os,sys,json,copy,sqlite3,shutil
from pathlib import Path
from types import SimpleNamespace
HERE=Path(__file__).resolve().parent
OUT=Path(sys.argv[1]);OUT.mkdir(parents=True,exist_ok=True)
os.chdir('/opt/china2go-ai/backend');sys.path.insert(0,os.getcwd())
os.environ.update(APP_PROFILE='evaluation',OUTBOUND_MODE='disabled',CHATWOOT_WRITE_ENABLED='false',LIVE_SOP_ENABLED='false',DATABASE_URL='sqlite://')
import app
app.__path__.insert(0,str(HERE/'payload/backend/app'))
import app.reception_v3 as pkg
pkg.__path__.insert(0,str(HERE/'payload/backend/app/reception_v3'))
from app.reception_v3 import skills,runtime,service
from app.automation_models import AutomationSession
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.reception_v3.interaction_followup import arm
with sqlite3.connect('file:data/app.db?mode=ro',uri=True) as sql:
    base=next(json.loads(r[0]) for r in sql.execute("select input_snapshot from automation_runs where status='completed' order by id desc limit 100") if 'service_knowledge' in r[0] and 'peach_11d_2027' in r[0])
svc=json.loads((HERE/'payload/data/knowledge/china2go/service-knowledge/service-knowledge.json').read_text())
base['skills']['service_knowledge']={'version':svc['knowledge_version'],'facts':svc['facts']}
base['skills']['interaction_followup']=svc['interaction_followup']
byid={s['id']:{'id':s['id'],'name':s['name'],'text':s['answer_text'],'enabled':s.get('status')=='active',
    'scenario':json.dumps({'适用':s.get('positive_examples',[]),'不适用':s.get('negative_examples',[])},ensure_ascii=False)} for s in svc['fixed_answers']}
base['skills']['common_scripts']=[copy.deepcopy(byid.get(s['id'],s)) for s in base['skills']['common_scripts']]
skilldir=OUT/'skills';shutil.copytree('/opt/china2go-ai/backend/app/reception_v3/skills',skilldir,dirs_exist_ok=True)
shutil.copyfile(HERE/'payload/backend/app/reception_v3/skills/tibet-reception/SKILL.md',skilldir/'tibet-reception/SKILL.md')
class Registry(skills.SkillRegistry):
    def __init__(self,bundle,materials=(),**kwargs):super().__init__(bundle,materials,root=skilldir,**kwargs)
runtime.SkillRegistry=Registry
db=Session(create_engine('sqlite:///file:/opt/china2go-ai/backend/data/app.db?mode=ro&uri=true'))
cases=[
 ('health','我本身心臟不太好，可以去嗎？',None),
 ('doctor','你們有沒有醫生隨團？',None),
 ('competitor','別家說有隨車醫生，你們沒有嗎？',None),
 ('photo','我想拍藏服旅拍，你們可以協助嗎？',None),
 ('photo_free','藏服旅拍是免費送的嗎？',None),
 ('interest','布達拉宮可以進去參觀嗎？',None),
 ('followup_interest','布達拉宮可以進去參觀嗎？','可以，行程有安排入內參觀，門票已包含。'),
 ('interaction_question','我想和家人討論一下。','您們預計幾月出發呢？'),
 ('interaction_invitation','我先看看，晚點聊。','方便提供您的LINE或微信嗎？'),
 ('interaction_known','我們都從台灣出發，已經去過西藏一次了。','了解，您們這次主要想看林芝桃花。'),
 ('interaction_medical','我心臟不好，先問醫生再說。','好的，請先帶行程請醫師評估。'),
 ('beijing','北京五天有什麼安排？',None),
 ('yunnan','雲南這條是幾天的？',None),
]
if os.environ.get('EFFECT_CASES'):
    cases=[c for c in cases if c[0] in os.environ['EFFECT_CASES'].split(',')]
report={'cases':[],'customer_messages_sent':0}
for index,(name,text,previous) in enumerate(cases):
    ctx=copy.deepcopy(base);ctx['event']='interaction_due' if previous else 'customer_message'
    if name=='followup_interest':ctx['event']='silence_due'
    ctx['now']='2026-12-06T13:20:00+08:00';ctx['route_variant']='peach_11d_2027'
    if name=='beijing':ctx['route_variant']='beijing_micro_5d'
    if name=='yunnan':ctx['route_variant']='yunnan_tw_8d'
    ctx['profile']={};ctx['state']={'completed_introductions':[ctx['route_variant']],'opening_started':True}
    ctx['messages']=[{'id':'c1','direction':'incoming','content':text,'created_at':'2026-12-06T13:00:00+08:00'}]
    if previous:
        ctx['messages'].append({'id':'a1','direction':'outgoing','content':previous,'status':'sent','created_at':'2026-12-06T13:05:00+08:00'})
        ctx['state'].update(interaction_policy=svc['interaction_followup'],interaction_round='c1')
        arm(ctx['state'],{},ctx['messages'],'2026-12-06T13:05:00+08:00')
    ctx['buffered_questions']=[] if previous else copy.deepcopy(ctx['messages'])
    ctx.pop('route_understanding',None);ctx.pop('followup_schedule',None)
    try:
        decision,logs,digest=runtime.run_agent(copy.deepcopy(ctx))
        row=AutomationSession(id=-900-index,generation=0,owner_id=1,inbox_binding_id=1,environment='playground',engine_version='v3',mode='journey',messages=copy.deepcopy(ctx['messages']),memory={},controls={'route_variant':ctx['route_variant'],'v3':copy.deepcopy(ctx['state']),'simulation':{'status':'running'}},virtual_now=ctx['now'])
        run=SimpleNamespace(id=-900-index,input_snapshot=ctx,trace={'logs':logs})
        service.apply_decision(db,row,run,ctx['skills'],decision)
        drafts=[m for m in row.messages if m.get('status')=='draft']
        for draft in drafts:
            service.complete_delivery(row,draft['id'],'simulated_delivered')
        report['cases'].append({'name':name,'decision':decision,'texts':[m.get('content') for m in drafts],'drafts':drafts,'state':service.state(row),'logs':logs,'digest':digest})
        db.rollback()
    except Exception as exc:
        import traceback
        db.rollback();report['cases'].append({'name':name,'error':str(exc),'traceback':traceback.format_exc(),'logs':getattr(exc,'logs',[])})
    (OUT/'effect.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
    print(name, 'done',flush=True)
