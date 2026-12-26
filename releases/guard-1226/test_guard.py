"""Customer side effects are forbidden. Fakes below only emulate CRM responses."""
from types import SimpleNamespace as NS
from unittest.mock import Mock
import pytest
from sqlalchemy import select
from app import engagement_labels as labels, delivery_status as receipts
from app.chatwoot import ChatwootError
from app.models import (ConversationLabelAddition as Job, ConversationState, ConversationLabelSync,
                        OutboundMessage, HandoffTask, MessageEvent, LabelEvent, InboxBinding, utcnow)
from app.reception_v3 import live, service
from live_fixture import setup
from test_live_audit_fixes import session
from conftest import session_factory, safe_test_runtime


@pytest.mark.parametrize('action',['queue','reply','handoff','wait'])
@pytest.mark.parametrize('field,category',[('reception_status','sensitive'),('reception_status','abusive'),
    ('beijing_request_kind','sensitive'),('yunnan_request_kind','sensitive')])
def test_fresh_sensitive_turn_always_silent_and_idempotent(session_factory,monkeypatch,action,field,category):
    setup(session_factory,monkeypatch)
    with session_factory() as db:
        row=session(db)
        row.messages=[dict(status='draft',content='never send',direction='outgoing')]
        row.memory={'contact_value':'not-a-real-contact'}
        row.controls={**row.controls,'v3':{'buffered_questions':['cw-100'],'interaction_pending':{'due_at':utcnow()},
                      'post_quote_pending':{'due_at':utcnow()},'next_check_at':utcnow()}}
        run=NS(input_snapshot={'event':'introduction_completed' if action=='queue' else 'customer_message',
                              'buffered_questions':[{'id':'cw-100','direction':'incoming'}]},trace={})
        decision={'action':action,'profile':{field:category},'messages':[{'text':'never send'}]}
        for _ in range(2):
            service.apply_decision(db,row,run,{},decision)
            db.commit()
        assert row.messages[0]['status']=='cancelled'
        assert row.controls['human'] and row.controls['simulation']['status']=='stopped'
        assert not row.due_at and not any(service.state(row).get(k) for k in (
            'interaction_pending','post_quote_pending','next_check_at','pending_event','buffered_questions'))
        task,=db.scalars(select(HandoffTask)).all()
        assert task.reason_code=='sensitive' and not task.ai_assist_allowed
        assert db.get(ConversationLabelSync,1).target=='human'
        assert db.get(Job,(1,'敏感・轉真人')).status=='pending'
        assert run.trace['execution_reason']=='sensitive_handoff'
        assert not db.scalar(select(OutboundMessage.id))
        assert not live.permitted(db,db.get(ConversationState,1))


@pytest.mark.parametrize('event,question,profile',[
    ('customer_message',{'content':'天安門、宗教的歷史能介紹嗎？'},{}),
    ('customer_message',{'content':'台灣人的證件？'},{'reception_status':'normal'}),
    ('customer_message',{'private':True},{'reception_status':'sensitive'}),
    ('silence_due',{'direction':'outgoing'},{'reception_status':'sensitive'}),
    ('interaction_due',{'direction':'incoming'},{'reception_status':'sensitive'}),
])
def test_sensitivity_does_not_use_old_memory_or_keywords(event,question,profile):
    assert not service._sensitive_update({'profile':{'reception_status':'sensitive'},
        'event':event,'buffered_questions':[question]},dict(profile=profile))

OLD='高價值・整團'
TITLE='高價值-整團'

class CRM:
    def __init__(self, existing=()):
        self.posts=[]
        self.catalog=[]
        self.current=['ai','custom',*existing]
        self.created=[]
        self.offline=False

    def get_conversation_labels(self, cid):
        if self.offline:
            raise ChatwootError('error','retry',502)
        return {'payload':self.current[:]}

    def list_labels(self):
        return {'payload':[{'title':t} for t in self.catalog]}

    def create_label(self,title,*args):
        self.created.append(title)
        self.catalog.append(title)

    def set_conversation_labels(self,cid,labels):
        self.posts.append(labels)
        self.current=labels[:]

    def close(self):pass


def job_setup(factory,monkeypatch,c,attempts=0):
    setup(factory,monkeypatch)
    monkeypatch.setattr(labels,'client_for',lambda _:c)
    with factory() as db:
        db.add(Job(conversation_state_id=1,source_message_id=1,label=OLD,attempts=attempts))
        db.commit()


@pytest.mark.parametrize('exists',[OLD,TITLE,None])
def test_account_catalog_and_conversation_are_different(session_factory,monkeypatch,exists):
    client=CRM([exists] if exists else [])
    job_setup(session_factory,monkeypatch,client,41)
    assert labels.process_label_addition(session_factory)
    with session_factory() as db:
        assert db.get(Job,(1,OLD)).status=='synced'
        assert (exists or TITLE) in db.get(ConversationState,1).labels
    assert client.created==([] if exists else [TITLE])
    assert client.posts==([] if exists else [['ai','custom',TITLE]])
    assert not labels.process_label_addition(session_factory)


@pytest.mark.parametrize('mode',['operator','history','withdrawn','race','transient','invalid','duplicate'])
def test_label_safety(session_factory,monkeypatch,mode):
    c=CRM()
    job_setup(session_factory,monkeypatch,c,2)
    with session_factory() as db:
        if mode=='operator':
            db.add(LabelEvent(conversation_state_id=1,label=OLD,action='removed'))
        if mode=='history':
            db.add(ConversationLabelSync(conversation_state_id=1,status='synced',target='human'))
        if mode=='withdrawn':
            db.get(MessageEvent,1).content_attributes={'deleted':True}
        db.commit()
    def create(t,*args):
        c.created.append(t)
        if mode=='race':
            c.current=['人工接管']
        if mode=='duplicate':
            c.catalog.append(t)
        if mode in ('invalid','duplicate'):
            raise ChatwootError('reject','invalid',422)
    c.create_label=create
    c.offline=mode=='transient'
    assert labels.process_label_addition(session_factory)
    with session_factory() as db:
        job=db.get(Job,(1,OLD))
        assert job.status=={'race':'pending','invalid':'blocked','duplicate':'synced',
                            'transient':'pending'}.get(mode,'review')
        if mode=='invalid':
            assert job.error=='catalog_http_422'
        if mode=='transient':
            assert job.attempts==3 and job.due_at>utcnow()
        if mode in ('operator','history','withdrawn'):
            assert not c.created
    assert not c.posts if mode!='duplicate' else c.posts==[['ai','custom',TITLE]]


def test_new_customer_first(session_factory,monkeypatch):
    c=CRM()
    job_setup(session_factory,monkeypatch,c,20)
    with session_factory() as db:
        db.add(Job(conversation_state_id=1,source_message_id=1,label='已問價'))
        db.commit()
    assert labels.process_label_addition(session_factory)
    assert c.posts==[['ai','custom','已問價']]


def test_control_labels_never_wait_for_or_copy_unverified_titles(session_factory,monkeypatch):
    from app import conversation_labels as ctrl
    from test_conversation_controls import FakeChatwoot
    c=FakeChatwoot()
    c.current_labels=['ai','原有']
    job_setup(session_factory,monkeypatch,c,2)
    monkeypatch.setattr(ctrl,'client_for',lambda _:c)
    with session_factory() as db:
        ctrl.queue_labels(db,db.get(ConversationState,1),'human')
        db.commit()
    assert ctrl.process_label_sync(session_factory)
    assert set(c.current_labels)=={'人工接管','原有'}
    with session_factory() as db:
        assert db.get(Job,(1,OLD)).status=='pending'
        assert db.get(ConversationLabelSync,1).status=='synced'


def test_retired_inbox_excluded_and_reactivation_resumes(session_factory,monkeypatch):
    from test_channel_receipt_regression import outgoing
    setup(session_factory,monkeypatch)
    monkeypatch.setattr(receipts,'SessionLocal',session_factory)
    client=Mock()
    client.get_messages.return_value={'payload':[dict(id=201,status='read',message_type=1,private=False)]}
    monkeypatch.setattr(receipts,'ReadOnlyChatwootClient',lambda *a,**k:client)
    with session_factory() as db:
        outgoing(db,201)
        db.get(InboxBinding,1).status='inactive'
        db.commit()
    assert receipts.reconcile_live_delivery({})==0
    client.get_messages.assert_not_called()
    with session_factory() as db:
        assert db.scalar(select(OutboundMessage)).status in ('sent','submitted')
        db.get(InboxBinding,1).status='active'
        db.commit()
    assert receipts.reconcile_live_delivery({})==1
    with session_factory() as db:
        assert db.scalar(select(OutboundMessage)).status=='read'


@pytest.mark.parametrize('link',['china2go.tw/阿里?日期=20270101','example.net?你好=1','https://x.tw/阿里?a=3'])
def test_bare_url_unchanged(link):
    text='您可以先看看這一份詳細的介紹資料，裡面有完整行程喔。'+link+'。您方便嗎？我安排顧問。'
    assert service._paragraph_part(dict(content=text))['content']==text


def test_spacing_idempotent_and_bounded():
    for body in ['您有空再看～請問適合嗎？我來安排。','想請問能不能留個 WhatsApp ID？我可以把這條行程和住宿資料傳給您。','可以嗎？2位也可以報名，我們會協助併團。']:
        text='我们一起再看看這份行程的細節～'+body
        out=service._paragraph_part(dict(content=text))['content']
        assert '？\n\n' in out
        assert service._paragraph_part(dict(content=out))['content']==out
        assert out.replace('\n','')==text
    long_text=text.rjust(1000,'甲')
    assert service._paragraph_part(dict(content=long_text))['content']==long_text

@pytest.mark.parametrize('mode',['public','failed','private','deleted','unrelated','other_task','before','plain'])
def test_contact_progress_is_not_acknowledgement(session_factory,monkeypatch,mode):
    from app.models import AuditLog
    from app.notification_dispatch import _contact_progress
    setup(session_factory,monkeypatch)
    with session_factory() as db:
        c=db.get(ConversationState,1)
        t=HandoffTask(conversation_state_id=c.id,reason_code='contact' if mode!='other_task' else 'manual')
        db.add(t)
        db.flush()
        m=MessageEvent(conversation_state_id=c.id,chatwoot_message_id=99991,direction='outgoing',
                       content='example',content_attributes={'deleted':mode=='deleted'},private=mode=='private',
                       status='failed' if mode=='failed' else 'sent')
        if mode=='before':m.created_at='2020-01-01T00:00:00+00:00'
        db.add(m)
        if mode!='plain':
            db.add(AuditLog(tenant_id=c.tenant_id,action='reception.advisor_supplement',
                   resource_type='conversation',resource_id=str(c.chatwoot_conversation_id),
                   details={'message_id':99992 if mode=='unrelated' else 99991}))
        db.flush()
        reminder=_contact_progress(db,c,str(t.id))
        assert (reminder is None)==(mode=='other_task')
        assert ('顾问已补充' in (reminder or ''))==(mode=='public')
        assert t.status=='pending' and t.claimed_at is None
        assert 'example' not in (reminder or '')

def test_active_404_backoff_manual_review_and_recovery(session_factory,monkeypatch,caplog):
    from test_channel_receipt_regression import outgoing
    setup(session_factory,monkeypatch)
    monkeypatch.setattr(receipts,'SessionLocal',session_factory)
    client=Mock()
    client.get_messages.side_effect=[ChatwootError('missing','gone',404) for i in range(3)]+[
        {'payload':[dict(id=201,status='delivered',message_type=1,private=False)]}]
    monkeypatch.setattr(receipts,'ReadOnlyChatwootClient',lambda *a,**k:client)
    with session_factory() as db:
        outgoing(db,201)
        db.commit()
    checked={}
    for it in range(3):
        checked[('unavailable_until',1)]=0
        assert receipts.reconcile_live_delivery(checked)==0
        assert checked['missing_receipts',1]==it+1
        assert receipts.reconcile_live_delivery(checked)==0
        assert client.get_messages.call_count==it+1
    assert 'receipt_review_required' in caplog.text
    checked[('unavailable_until',1)]=0
    assert receipts.reconcile_live_delivery(checked)==1
    assert ('missing_receipts',1) not in checked
    with session_factory() as db:
        assert db.scalar(select(OutboundMessage)).status=='delivered'
