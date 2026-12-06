"""Integration checks with real service state transitions and an in-memory DB."""
import os,sys,copy,unittest
from pathlib import Path
from types import SimpleNamespace as Row
HERE=Path(__file__).resolve().parent
os.chdir('/opt/china2go-ai/backend');sys.path.insert(0,os.getcwd())
os.environ.update(APP_PROFILE='evaluation',OUTBOUND_MODE='disabled',CHATWOOT_WRITE_ENABLED='false',LIVE_SOP_ENABLED='false',DATABASE_URL='sqlite://')
import app
app.__path__.insert(0,str(HERE/'payload/backend/app'))
import app.reception_v3 as pkg
pkg.__path__.insert(0,str(HERE/'payload/backend/app/reception_v3'))
from app.reception_v3 import service,interaction_followup as interaction,runtime
from app.engagement_rules import eligible
from app.reception_v3.worker import clock_due

class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.now='2026-12-06T10:00:00+08:00'
        self.row=Row(id=-1,virtual_now=self.now,generation=0,memory={},due_at=None,controls={'simulation':{'status':'running','last_wall_at':self.now},'v3':{}},messages=[{'id':'c1','direction':'incoming','content':'酒店有雙床嗎？','created_at':self.now}])
        self.value={'interaction_round':'c1','interaction_policy':{'enabled':True,'minutes':15,'revision':'1'},'next_check_minutes':1440,'next_check_at':'2026-12-07T20:00:00+08:00','followup_settings':{'enabled':True,'daily_at':'20:00','active_start':'07:00','active_end':'01:00'},'silence_step':2,'appointment_pending':False}
        service.append_plan(self.row,self.value,[{'content':'有雙床，可以協助安排。','content_type':'text'}],'reply',2,1)
        service.save(self.row,self.value)
    def delivered(self):
        service.complete_delivery(self.row,self.row.messages[-1]['id'],'sent')
    def test_complete_arms_real_clock(self):
        self.delivered();v=service.state(self.row);self.assertEqual(v['interaction_pending']['due_at'],'2026-12-06T10:15:00+08:00')
    def test_advance_selects_interaction_without_changing_daily(self):
        self.delivered();daily=service.state(self.row)['next_check_at'];service.advance(self.row,'2026-12-06T10:15:00+08:00');v=service.state(self.row);self.assertEqual(v['pending_event'],'interaction_due');self.assertEqual(v['next_check_at'],daily)
    def test_apply_and_delivery_do_not_charge_or_shift_daily(self):
        self.delivered();v=service.state(self.row);daily=v['next_check_at'];v['pending_event']='interaction_due';service.save(self.row,v)
        decision=runtime.Decision(messages=[{'text':'這是您第一次到西藏嗎？'}]).model_dump()
        run=Row(id=2,input_snapshot={'event':'interaction_due'},trace={})
        service.apply_decision(None,self.row,run,{},decision)
        part=self.row.messages[-1];self.assertTrue(part['interaction_touch']);self.assertTrue(part['proactive'])
        service.complete_delivery(self.row,part['id'],'sent');v=service.state(self.row)
        self.assertNotIn('daily_last_touch_at',v);self.assertEqual(v['silence_step'],2);self.assertEqual(v['next_check_at'],daily);self.assertNotIn('interaction_pending',v)
    def test_wait_consumes_once(self):
        self.delivered();service.apply_decision(None,self.row,Row(id=2,input_snapshot={'event':'interaction_due'},trace={}),{},runtime.Decision(action='wait').model_dump());self.assertEqual(service.state(self.row)['interaction_consumed_round'],'c1')
    def test_stop_cancels(self):
        self.delivered();service.control(self.row,'stop');self.assertNotIn('interaction_pending',service.state(self.row))
    def test_human_does_not_fire(self):
        self.delivered();v=service.state(self.row);v['handoff']=True;service.save(self.row,v);service.advance(self.row,'2026-12-06T10:15:00+08:00');self.assertNotEqual(service.state(self.row).get('pending_event'),'interaction_due')
    def test_quiet_delivery_keeps_other_timer(self):
        self.delivered();v=service.state(self.row);daily=v['next_check_at'];service.apply_decision(None,self.row,Row(id=2,input_snapshot={'event':'interaction_due'},trace={}),{},runtime.Decision(messages=[{'text':'第一次到西藏嗎？'}]).model_dump());self.row.virtual_now='2026-12-07T02:00:00+08:00';self.assertTrue(service.skip_quiet_delivery(self.row,self.row.messages[-1]));self.assertEqual(service.state(self.row)['next_check_at'],daily)
    def test_engagement_before_intro(self):
        m=Row(direction='incoming',private=False,content_attributes={},content='多少錢？',attachments=[],created_at=self.now,chatwoot_message_id=1)
        self.assertTrue(eligible(m,None));self.assertTrue(eligible(m,{'at':self.now,'message_id':2}))
        self.assertFalse(eligible(m,None,True));m.content='Get Started';self.assertFalse(eligible(m,None))
        m.content='問題';m.private=True;self.assertFalse(eligible(m,None));m.private=False;m.content_attributes={'external_echo':True};self.assertFalse(eligible(m,None))
    def test_idle_scheduler_writes_only_when_due(self):
        self.delivered();self.assertFalse(clock_due(self.row,'2026-12-06T10:14:59+08:00'))
        self.assertTrue(clock_due(self.row,'2026-12-06T10:15:00+08:00'))
    def test_ordinary_due_still_dispatched(self):
        self.delivered();v=service.state(self.row);v.pop('interaction_pending');service.save(self.row,v)
        self.assertFalse(clock_due(self.row,'2026-12-06T10:15:00+08:00'))
        self.assertTrue(clock_due(self.row,'2026-12-07T20:00:00+08:00'))
    def test_pending_customer_dispatched_immediately(self):
        self.delivered();v=service.state(self.row);v['pending_event']='customer_message';service.save(self.row,v)
        self.assertTrue(clock_due(self.row,self.now))
    def test_next_simulation_step_uses_fifteen_minute_clock(self):
        self.delivered();service.advance_next(self.row);self.assertEqual(service.state(self.row)['pending_event'],'interaction_due')

if __name__=='__main__':unittest.main()
