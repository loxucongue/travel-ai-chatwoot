"""No live channel requests, paid models, or writes to production data."""
import hashlib, json, os, sys, runpy
from pathlib import Path
from types import SimpleNamespace, ModuleType
from unittest.mock import patch
from sqlalchemy import create_engine, text, select
from sqlalchemy.orm import Session, sessionmaker
from build import HERE, CHANGES

root = Path('/opt/china2go-ai/backend')
assert Path.cwd() == root
sys.path.insert(0,str(root))
from app import notification_dispatch as dispatch, reception_rollout
from app.reception_v3 import service
from app.db import Base
from app.models import (Tenant, NotificationDelivery, AppSetting, MessageEvent, InboxBinding,
                        ConversationState, HandoffTask, ChatwootConnection)
sys.path.append(str(HERE.parent/'context-1221'))
from check_flow import verify

for path, artifact in CHANGES.items():
    assert (root/'app'/path).read_bytes() == (HERE/artifact).read_bytes()
with Session(create_engine('sqlite:///file:/opt/china2go-ai/backend/data/app.db?mode=ro&uri=true')) as db:
    db.execute(text('pragma query_only=1'))
    for n in (18643,18319,18288):
        x=json.loads(db.execute(text('select input_snapshot from automation_runs where id=:id'),{'id':n}).scalar_one())
        assert service._gap_candidate(x)
        verify(service, 'missing', x)
        print('PASS isolated entry, duplicate and resumption',n,flush=True)
    for n in (18644,18645,18646,18647,18543,18520,18515,18095,17798,17797):
        assert not service._gap_candidate(json.loads(db.execute(text(
            'select input_snapshot from automation_runs where id=:id'),{'id':n}).scalar_one()))
    print('PASS ten other production contexts unaffected',flush=True)

for name in ('restored','burst','manual','takeover','racing','disabled','timeout','newer'):
    verify(service,name)
    print('PASS worker behavior',name,flush=True)
for seconds in (60,90,120):
    for reply in ('4～6位','先介紹吧','在哪裡集合？'):
        verify(service,'intake',intake=(seconds,reply))
print('PASS nine explicit intake transitions and preserved questions',flush=True)

# Check the installed dispatch code with an isolated, in-memory database and
# a fake client containing no public send or assignment methods.
factory=sessionmaker(create_engine('sqlite://'),expire_on_commit=False)
Base.metadata.create_all(factory.kw['bind'])
cfg=dict(enabled=True,channel='chatwoot',event_types=['handoff.created','handoff.overdue'],
         agent_id=7,bot_id=8,handoff_notify_agent_ids=[7,9,10],assign_on_handoff=True)
with factory() as db:
    c=ConversationState(id=1,inbox_binding_id=1,tenant_id=1,chatwoot_conversation_id=42,
            ai_mode='enabled',ai_label_present=True,effective_ai_state='AI_ACTIVE')
    db.add_all([Tenant(id=1), AppSetting(key='notification_settings',value=cfg), c,
                InboxBinding(id=1,name='test',tenant_id=1,chatwoot_inbox_id=1001,channel_type='Channel::FacebookPage'),
                ChatwootConnection(tenant_id=1,account_id=1234,connection_key='isolated'),
                MessageEvent(conversation_state_id=1,chatwoot_message_id=1,direction='incoming',content='對')])
    db.commit()
    assert service.context_notice(db,c) and service.context_notice(db,c)
    db.commit()
notes=[]
def fake_private(cid,content,bot):
    notes.append(content)
    return {'id':9,'private':True,'sender':{'type':'agent_bot','id':8}}
client=SimpleNamespace(close=lambda:None, create_private_notification=fake_private,
    get_conversation=lambda n:dict(id=n,inbox_id=1001,status='open',labels=['ai','已開口']),
    list_inbox_agents=lambda n:[{'id':i} for i in (7,9,10)])
with patch.object(dispatch,'settings',SimpleNamespace(app_profile='live_reply',outbound_enabled=True,live_reply_account_id=1234)), \
        patch.object(reception_rollout,'reception_inbox_ids',return_value=[1001]), \
        patch.object(dispatch,'client_for',return_value=client):
    assert dispatch.process_notification_delivery(factory)
    assert not dispatch.process_notification_delivery(factory)
with factory() as db:
    assert db.scalar(select(NotificationDelivery)).status=='delivered'
    assert not db.scalar(select(HandoffTask))
assert len(notes)==1 and notes[0].count('mention://')==3 and '疑似缺少前文' in notes[0]
print('PASS one private note, three recipients, no handoff or public message',flush=True)


from app.reception_v3 import skills, consultation, runtime
import media
from check_intro import verify_intro_runs
from check_knowledge import verify_knowledge
from check_preserved import verify_preserved
from campaign import verify_campaign
from check_campaign import verify_old_daily
assert sys.argv[1] in ('stage','registered','live')
with Session(create_engine('sqlite:///file:/opt/china2go-ai/backend/data/app.db?mode=ro&uri=true')) as db:
    conn=db.connection().connection.driver_connection
    if sys.argv[1]=='stage':
        media.register(conn,tmp=True)
    db.execute(text('pragma query_only=1'))
    assert db.execute(text('pragma query_only')).scalar_one()==1
    def original(n):
        return tuple(map(json.loads,db.execute(text(
            'select input_snapshot,decision from automation_runs where id=:n'),{'n':n}).one()))
    bundle=skills.compile_skills(db)
    assert len(bundle['routes'])==10
    print('PASS entry and resumption',verify_intro_runs(db,bundle,service,original),flush=True)
    verify_knowledge(bundle,consultation,runtime,*original(18937))
    print('PASS campaign',verify_campaign(service,bundle,db,SimpleNamespace(inbox_binding_id=6)),flush=True)
    print('PASS archived choices',verify_old_daily(db,bundle,service,original,production_capture=True),flush=True)
    print('PASS preserved',verify_preserved(db,bundle,service,original),flush=True)
    assert db.execute(text('pragma query_only')).scalar_one()==1
runpy.run_path(str(HERE/'probe_delivery.py'),run_name='__main__')
sys.argv=[str(HERE.parent/'itinerary-1218/replay.py'),hashlib.sha256(Path(service.__file__).read_bytes()).hexdigest()]
runpy.run_path(sys.argv[0],run_name='__main__')
print('PASS old itinerary checks, no model traffic or external messages',flush=True)
