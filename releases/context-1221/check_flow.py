"""In-memory integration checks shared by local tests and the isolated worker."""
from contextlib import ExitStack
from copy import deepcopy
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from app.db import Base
from app.automation_models import AutomationRun, AutomationSession
from app.models import (AppSetting, InboxBinding, ConversationState, Tenant, MessageEvent, HandoffTask,
                        Notification, NotificationDelivery, AdvisorAssignment, utcnow)
from app.reception_v3 import live
from app.reception_v3.runtime import Decision
from app import reception_rollout


def verify(s, case, sample=None, intake=None):
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    fb = 'Channel::FacebookPage'
    now = utcnow()
    base = {'digest':'test', 'routes':{}, 'common_scripts':[], 'intake':{'enabled':True},
            'reply':{'opening_messages':['品牌開場'],'opening_interval_seconds':2},
            'silence':{'enabled':True, 'intervals_minutes':[5,15]}}
    with ExitStack() as stack, Session(engine, expire_on_commit=False) as db:
        x = deepcopy(sample or {})
        first = x.get('messages', [dict(id='cw-101', content='對')])[0]
        mid = int(first['id'][3:])
        bundle = x.get('skills', base)
        if intake:
            from app.reception_config import IntakeSettings
            bundle['intake'] = IntakeSettings(wait_seconds=intake[0]).model_dump()
            bundle['routes']['nine'] = {'name':'九日', 'interval_seconds':2, 'scripts':[],
                'introduction_sequence':['map','hotel'], 'groups': {
                  'map':{'text':'完整行程圖','delivery_mode':'text_only','assets':[]},
                  'hotel':{'text':'住宿原文','delivery_mode':'text_only','assets':[]}}}
        c = ConversationState(id=1, tenant_id=1, inbox_binding_id=1, chatwoot_conversation_id=42, status='open',
                ai_mode='enabled', ai_label_present=True, effective_ai_state='AI_ACTIVE',labels=['ai','已開口'])
        config = dict(enabled=case!='disabled', channel='chatwoot', bot_id=12, agent_id=34,
                      event_types=['handoff.created','handoff.overdue'])
        db.add_all([Tenant(id=1), AppSetting(key='notification_settings',value=config),
            InboxBinding(id=1, tenant_id=1, chatwoot_inbox_id=152400, channel_type=fb, name='test'), c])
        row = AutomationSession(id=1, owner_id=1, inbox_binding_id=1, conversation_state_id=1,
            mode='journey', environment='live', engine_version='v3', generation=1,
            virtual_now=now, controls={'simulation':{'status':'running','last_wall_at':now},
                                      'v3':{'opening_started':False,'buffered_questions':[]}})
        db.add(row)
        db.commit()
        mock = lambda obj, name, val: stack.enter_context(patch.object(obj, name, val))
        mock(s, 'compile_skills', lambda db: deepcopy(bundle))
        mock(s, 'personalize_quotes', lambda db,r,b:b)
        mock(s, 'candidate_materials', lambda *args:[])
        mock(s, 'active_web_facts', lambda *args,**kwargs:([], 'test'))
        mock(reception_rollout, 'manual_activation_required', lambda *args:False)
        mock(live, 'permitted', lambda db,v,**kw: v.ai_label_present)
        calls, lookups = [], []
        def agent(ctx):
            calls.append(deepcopy(ctx))
            if intake and ctx['event']=='customer_message':
                return Decision(route_variant='nine', start_introduction=True).model_dump(), [], 'intro'
            return Decision(action='reply', messages=[dict(text='有看到您的問題')]).model_dump(), [], 'synthetic'
        mock(s,'run_agent',agent)
        def add(num, content, direction='incoming'):
            db.add(MessageEvent(conversation_state_id=1,chatwoot_message_id=num,direction=direction,
                                content=content,created_at=now,status='sent'))
            if direction=='incoming':
                s.add_message(db,row,content,'cw-'+str(num))
            db.commit()
        add(mid, '九日' if intake else first['content'])
        if x:
            row.messages = x['messages']
            row.controls = {**row.controls, 'v3':x['state']}
            db.commit()
        def check_remote(db,conv):
            lookups.append(conv.id)
            if case=='timeout':
                from app.chatwoot import ChatwootError
                raise ChatwootError('chatwoot_unreachable','timeout')
            if case=='racing':
                add(mid+1,'我想去西藏')
            if case=='takeover':
                conv.ai_label_present=False
                db.commit()
            return [
                dict(id=mid, message_type=0, content=first['content'], created_at=now),
                dict(id=mid+10, message_type=2, content='add ai'),
                dict(id=mid-2, private=True, message_type=1, content='internal only'),
                dict(id=mid-3, message_type=1, content='failed question',status='failed'),
                *([dict(id=mid-1, message_type=1, content='您想了解阿里15日嗎？', created_at=now)]
                  if case=='restored' else []),
                *([dict(id=mid+1, message_type=1, content='人工已回覆',created_at=now)]
                  if case=='newer' else [])]
        mock(s,'_gap_remote',check_remote)
        if case=='burst':
            add(mid+1,'我想去西藏')
        def tick():
            s.tick(db,session_id=1,environment='live',advance_clock=False)
            db.refresh(row)
            return db.scalar(select(AutomationRun).order_by(AutomationRun.id.desc()))
        def check_clear():
            assert not db.scalar(select(HandoffTask)) and c.ai_mode=='enabled'
            assert not any(m.get('status')=='draft' for m in row.messages)
            assert not row.due_at and not s.state(row).get('pending_event')
            assert not s.state(row).get('next_check_at') and not s.state(row).get('interaction_pending')
        def notes():
            return db.scalars(select(Notification)).all()
        if intake:
            def step(seconds):
                s.tick(db, session_id=1, environment='live',
                       wall_now=s.later(row.controls['simulation']['last_wall_at'],seconds))
            step(0)
            assert s.state(row)['intake_status']=='waiting'
            add(mid+1,intake[1])
            step(0)
            assert s.state(row)['delivery_kind']=='introduction'
            for _ in range(4):
                step(2)
            assert calls[-1]['event']=='introduction_completed'
            assert calls[-1]['buffered_questions'][-1]['content']==intake[1]
            assert not notes() and not lookups
            return
        run=tick()
        if case in ('racing','takeover'):
            assert run.status=='cancelled' and not notes() and not calls, (run.status,run.error_code)
            assert run.error_code==('superseded' if case=='racing' else 'reception_blocked')
        elif case in ('burst','disabled','restored'):
            assert len(calls)==1 and not notes() and run.status=='completed', (run.status,run.error_code)
            if case=='restored':
                assert calls[0]['messages'][0]['content']=='您想了解阿里15日嗎？'
                assert run.input_snapshot['state']['opening_started']
                assert row.messages[0]['direction']=='outgoing'
                assert not any(m.get('content')=='品牌開場' for m in row.messages)
            else:
                assert not lookups and any(m.get('content')=='品牌開場' for m in row.messages)
        elif case=='newer':
            check_clear()
            assert not notes() and not calls
        else:
            assert run.status=='completed' and run.decision['action']=='wait', (run.status,run.error_code)
            assert len(notes())==1 and notes()[0].event_type=='context.missing'
            assert first['content'] in notes()[0].body or '疑似缺少前文' in notes()[0].body
            assert db.scalar(select(AdvisorAssignment)).action=='notify'
            assert db.scalar(select(NotificationDelivery)).status=='pending'
            assert not calls and lookups==[1]
            check_clear()
            s.advance(row,s.later(now, 86400),deliver=False)
            check_clear()
            # Same webhook, then a second message without useful new context.
            s.add_message(db,row,first['content'],first['id'])
            assert len(row.messages)==1
            add(mid+1,'是的')
            assert tick().status=='completed' and len(notes())==1 and not calls
            check_clear()
            if case=='manual':
                row.messages = row.messages+[dict(id='cw-'+str(mid+2),direction='outgoing',
                    content='您想了解阿里15日嗎？',status='sent',created_at=now)]
                add(mid+3,'對')
            else:
                add(mid+2,'我想了解阿里轉山15天')
            run=tick()
            assert run.status=='completed' and len(calls)==1 and len(notes())==1, (run.status,run.error_code)
            assert any(m.get('content')=='有看到您的問題' for m in row.messages)
            if case=='manual':
                assert not any(m.get('content')=='品牌開場' for m in row.messages)
            assert not s.state(row).get('context_notice') and not db.scalar(select(HandoffTask))
    engine.dispose()
