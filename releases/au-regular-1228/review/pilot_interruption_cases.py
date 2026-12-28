"""Interleave two committed, independent inbound events. No network or provider."""
import json
import pytest
import httpx
from sqlalchemy import select
import sqlite3
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from app.model_metering import calls
from app.automation_models import AutomationRun,AutomationSession
from app.models import HandoffTask,OutboundMessage
from app.reception_pilot import runtime,service,worker
from test_combined import incoming,lane
from test_pilot_timing import clock,page,_start

def packet(v):
    if 'tool_calls' not in v:
        v={'content':json.dumps(v,ensure_ascii=False)}
    return httpx.Response(200,request=httpx.Request('POST','https://model.invalid'),json={'choices':[{'message':v}],'usage':{'prompt_tokens':18,'completion_tokens':9}})

def tool_response(step=1):
    return packet(dict(content=None,tool_calls=[dict(id='skill'+str(step),type='function',function=dict(name='load_skill',arguments=json.dumps({'name':'peach-9d-2027' if step==1 else 'peach-11d-2027'})))]))

@pytest.mark.parametrize('mode',['changed','unchanged','duplicate','receipt','second','stop','late','busy','plain','dedicated','other_user','protocol','busy_changed'])
def test_turn_race(lane,clock,page,monkeypatch,session_factory,mode):
    _start(lane,shared=mode!='dedicated')
    row=incoming(lane,101,text='3~4月林芝桃花节｜不上珠峰9日')
    clock(2)
    counts=[]
    probes=[]
    stale=mode in {'changed','second','late','protocol','busy_changed'}
    probe_guard=hasattr(runtime, "generation_changed") and mode!='dedicated'
    scalar=Session.scalar
    def measured(self,stmt,*args,**kwargs):
        cols=getattr(stmt,'column_descriptions',[])
        if len(cols)==1 and cols[0].get('expr') is AutomationSession.generation:
            probes.append(len(counts))
            if mode in ('busy','busy_changed') and len(probes)==1:
                cause=sqlite3.OperationalError('database temporarily locked')
                cause.sqlite_errorcode=sqlite3.SQLITE_BUSY
                raise OperationalError('generation',{},cause)
        return scalar(self,stmt,*args,**kwargs)
    monkeypatch.setattr(Session,'scalar',measured)
    def meter():
        calls.get().append(dict(id='test-'+str(len(counts)),input_tokens=18,output_tokens=9,usage_known=True))
    def post(payload,timeout):
        counts.append(1)
        assert 'generation_changed' not in json.dumps(payload)
        num=len(counts)
        meter()
        if mode=='plain':
            return packet(dict(profile={'reply_locale':'zh-Hans'},messages=[dict(text='九日行程不含珠峰。')]))
        if num==(2 if mode in ('late','second') else 1):
            with session_factory() as other:
                if mode=='duplicate':
                    incoming(other,101,text='3~4月林芝桃花节｜不上珠峰9日',key='redelivered')
                elif mode=='receipt':
                    other.get(AutomationSession,row.id).revision+=1
                    other.commit()
                elif mode=='stop':
                    current=other.get(AutomationSession,row.id)
                    service.control(current,'stop')
                    other.commit()
                elif mode=='other_user':
                    incoming(other,201,cid=29,text='另一位客人的咨询')
                elif stale:
                    incoming(other,102,text='我想看含珠峰的11日行程')
        if num==1 and mode=='protocol':
            raise ValueError('deepseek_output_token_limit')
        if num==1 or num==2 and mode=='second':
            return tool_response(num)
        return packet(dict(profile={'reply_locale':'zh-Hans'},messages=[dict(text='九日行程不含珠峰。')]))
    monkeypatch.setattr(runtime,'_post_with_deadline',post)
    worker.model_turn(row.id,'live')
    lane.expire_all()
    run=lane.scalar(select(AutomationRun))
    assert run is not None
    expected=1 if mode=='plain' else (3 if mode=='second' else 2)
    if probe_guard and mode in ('changed','protocol','stop','second'):
        expected-=1
    assert len(counts)==expected,(len(counts),run.status,run.error_code)
    assert run.trace['model_http_request_count']==len(counts)
    assert run.trace['model_input_tokens']==len(counts)*18
    if hasattr(runtime, "generation_changed"):
        assert runtime.generation_changed.get() is None
        assert probes==([] if mode in ('plain','dedicated') else [1,2] if mode=='second' else [1]),probes
        if mode in ('busy','busy_changed'):
            assert any(i.get('node')=='turn_generation' and i.get('status')=='busy' for i in run.trace['logs'])
    assert 'generation_changed' not in json.dumps(run.input_snapshot)
    if mode=='stop':
        assert run.status=='cancelled'
        assert row.controls['simulation']['status']=='stopped'
        assert not any(m.get('status')=='draft' for m in row.messages)
        page.create_text_message.assert_not_called()
        return
    assert not lane.scalar(select(HandoffTask.id))
    if stale:
        assert run.status=='cancelled' and run.error_code=='superseded'
        if probe_guard and mode not in ('late','busy_changed'):
            assert run.decision=={} and run.trace['logs'][-1]['status']=='superseded'
        assert not any(m.get('status')=='draft' for m in row.messages)
        assert not lane.scalar(select(OutboundMessage.id))
        assert service.state(row)['pending_event']=='customer_message'
        assert service.state(row)['buffered_questions']==['cw-101','cw-102']
        clock(3)
        fresh=[]
        def next_post(payload,timeout):
            fresh.append(1)
            return packet(dict(profile={'reply_locale':'zh-Hans'},messages=[dict(text='十一日行程包含珠峰。')]))
        monkeypatch.setattr(runtime,'_post_with_deadline',next_post)
        worker.model_turn(row.id,'live')
        lane.expire_all()
        latest=lane.scalar(select(AutomationRun).order_by(AutomationRun.id.desc()))
        assert latest.status=='completed' and len(fresh)==1,(latest.status,latest.error_code,len(fresh))
        assert [m['id'] for m in latest.input_snapshot['buffered_questions']]==['cw-101','cw-102']
    else:
        assert run.status=='completed',(run.status,run.error_code)
    worker.delivery_turn(row.id,'live')
    lane.expire_all()
    page.create_text_message.assert_called_once_with(26,'十一日行程包含珠峰。' if stale else '九日行程不含珠峰。')
    assert not lane.scalar(select(HandoffTask.id))
    assert not service.state(row).get('pending_event')
