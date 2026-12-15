import os,sys,tempfile
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import patch
from sqlalchemy import create_engine,select
from sqlalchemy.orm import sessionmaker
from build import build
src=Path(sys.argv[1]).resolve()
tmp=tempfile.TemporaryDirectory()
import atexit
atexit.register(os.chdir,os.getcwd())
os.chdir(tmp.name)
os.environ.update(DATABASE_URL='sqlite://',APP_PROFILE='evaluation',OUTBOUND_MODE='disabled')
sys.path.insert(0,str(src))
import app
build(src/'app',Path('candidate'))
app.__path__.insert(0,str(Path('candidate').resolve()))
from app.models import *
from app.db import Base
from app import contact_close as cc, notification_dispatch as nd,advisor_assignment as aa,live_reply
from app.bi_models import BiEvent
for module in [cc,nd,aa,live_reply]:
 assert Path(module.__file__).parent==Path('candidate').resolve()
now='2026-12-10T10:00:00+00:00'
later='2026-12-10T10:03:00+00:00'
def fixture(label='加私訊',kind='contact',old='',at=later):
 global factory,db,c,t,event,n,delivery,assignment
 factory=sessionmaker(bind=create_engine('sqlite://'),expire_on_commit=False)
 db=factory()
 Base.metadata.create_all(db.get_bind())
 c=ConversationState(id=1,tenant_id=1,inbox_binding_id=1,chatwoot_conversation_id=2131,labels=[label,'人工接管'],ai_mode='disabled')
 t=HandoffTask(id=1,conversation_state_id=1,reason_code=kind,created_at=now,sla_due_at=later)
 event=WebhookEvent(id=9,connection_id=1,event='conversation_updated',account_id=1,resource_id='2131',idempotency_key='test',payload={'id':2131,'changed_attributes':[{'updated_at':{'current_value':at}},{'cached_label_list':{'previous_value':old,'current_value':label}}]})
 n=Notification(id=1,tenant_id=1,event_type='handoff.overdue',title='test',conversation_id=2131,body='handoff:1 · example')
 delivery=NotificationDelivery(notification_id=1,status='retry')
 assignment=AdvisorAssignment(conversation_state_id=1,event_key='overdue:1',event_type='handoff.overdue')
 db.add_all([Tenant(id=1),c,t,event,n,delivery,assignment,BiEvent(key='test',conversation_state_id=1,kind='added',source='label_observed',occurred_at=later,evidence={'webhook_id':9})])
 db.commit()
for label in cc.ADDED_LABELS:
 for kind in cc.KINDS:
  fixture(label,kind)
  other=HandoffTask(id=10,conversation_state_id=1,reason_code='model_failed',sla_due_at=later)
  db.add(other);db.commit()
  cc.observe(db,c,event);cc.observe(db,c,event);db.commit()
  assert t.status=='completed' and not t.sla_due_at and t.version==2 and c.ai_mode=='disabled'
  assert delivery.status==assignment.status=='cancelled' and other.status=='pending'
  assert not cc.due(db,c,'1',utcnow()) and cc.due(db,c,'10',utcnow())
  assert len(db.scalars(select(AuditLog)).all())==1
for kw in [dict(kind='manual'),dict(kind='model_failed'),dict(kind='followup_customer_replied'),dict(old='已加私訊'),dict(label='已開口'),dict(at=now),dict(at='bad')]:
 fixture(**kw);assert not cc.close(db,c,t,event)
fixture();t.status='claimed';assert not cc.close(db,c,t,event)
fixture();c.labels=[];assert not cc.close(db,c,t,event)
fixture();event.payload={'id':2131};assert not cc.close(db,c,t,event)
fixture();c.chatwoot_conversation_id=42;assert not cc.close(db,c,t,event)
fixture();delivery.status='delivered';db.commit()
assert cc.close(db,c,t) and delivery.status=='delivered'
db.rollback();assert t.status=='pending'
fixture();db.delete(n);db.commit()
nd.process_handoff_overdue(factory);db.expire_all()
assert t.status=='completed' and not db.scalar(select(Notification))
fixture(kind='knowledge');db.delete(n);db.commit()
assert nd.process_handoff_overdue(factory);db.expire_all()
assert t.status=='pending' and db.scalar(select(Notification))
fixture()
with patch.object(nd,'settings',Obj(app_profile='test',outbound_enabled=True)),patch.object(nd,'setting_value',return_value={'enabled':True}):
 assert nd.process_notification_delivery(factory)
db.expire_all();assert delivery.status=='cancelled' and t.status=='completed'
fixture()
with patch('app.config.settings',Obj(app_profile='test',outbound_enabled=True)),patch.object(aa,'configuration',return_value=Obj(enabled=True)):
 assert aa.process_assignment(factory)
db.expire_all();assert assignment.status=='cancelled' and t.status=='completed'
print('PASS: label transitions, task isolation, stale events, duplicate, rollback, SLA, notification delivery and routing')

fixture()
c.inbox=InboxBinding(id=1,tenant_id=1,chatwoot_inbox_id=1,name="probe",channel_type="test")
with patch.object(live_reply,"live_policy",return_value={"armed_at":now}),patch.object(live_reply,"upsert_mirrors",return_value=(c,None,{"previous_labels":[]},None)),patch("app.business_labels.remote_removed"),patch.object(live_reply,"reception_inbox_allowed",return_value=True),patch("app.reception_v3.live.apply_label_change"),patch.object(live_reply,"permitted",return_value=True):
 live_reply.mirror_event(db,event)
assert t.status=="completed" and event.status=="live_observed"
print("PASS: live mirror hook")
os.chdir(src)
tmp.cleanup()
