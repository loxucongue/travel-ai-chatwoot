import importlib.util, unittest
from pathlib import Path
spec=importlib.util.spec_from_file_location('interaction',Path(__file__).parent/'payload/backend/app/reception_v3/interaction_followup.py')
i=importlib.util.module_from_spec(spec);spec.loader.exec_module(i)

class InteractionTests(unittest.TestCase):
    def setUp(self):
        self.v={'interaction_policy':{'enabled':True,'minutes':15,'revision':'1'},'interaction_round':'c1'}
        self.messages=[{'id':'c1','direction':'incoming'}, {'id':'a1','direction':'outgoing','status':'sent'}]
        self.now='2026-12-06T10:00:00+08:00'
    def arm(self):i.arm(self.v,{},self.messages,self.now)
    def test_success_only(self):
        for status in ('draft','failed','cancelled'):
            self.messages[-1]['status']=status;self.arm();self.assertNotIn('interaction_pending',self.v)
        self.messages[-1]['status']='sent';self.arm();self.assertEqual(self.v['interaction_pending']['due_at'],'2026-12-06T10:15:00+08:00')
    def test_once_per_round(self):
        self.arm();i.consume(self.v);self.arm();self.assertNotIn('interaction_pending',self.v)
    def test_new_round(self):
        self.arm();i.consume(self.v);self.messages.extend([{'id':'c2','direction':'incoming'},{'id':'a2','direction':'outgoing','status':'sent'}]);self.v['interaction_round']='c2';self.arm();self.assertEqual(self.v['interaction_pending']['round_id'],'c2')
    def test_contact_invitation_reanchors(self):
        self.arm();self.messages.append({'id':'invite','direction':'outgoing','contact_invitation':True,'status':'sent'});i.arm(self.v,{},self.messages,'2026-12-06T10:05:00+08:00');self.assertEqual(self.v['interaction_pending']['due_at'],'2026-12-06T10:20:00+08:00')
    def test_ordinary_task_wins_collision(self):
        self.arm();self.v['next_check_at']='2026-12-06T10:15:00+08:00';self.assertFalse(i.due(self.v,'2026-12-06T10:16:00+08:00'))
    def test_later_ordinary_task_preserved(self):
        self.arm();self.v['next_check_at']='2026-12-07T20:00:00+08:00';self.assertTrue(i.due(self.v,'2026-12-06T10:15:00+08:00'));i.consume(self.v);self.assertEqual(self.v['next_check_at'],'2026-12-07T20:00:00+08:00')
    def test_no_early_touch(self):
        self.arm();self.assertFalse(i.due(self.v,'2026-12-06T10:14:59+08:00'))
    def test_owner_and_contact_boundaries(self):
        for flag in ('human_followup','handoff','opt_out','lead_assist'):
            self.assertFalse(i.eligible({flag:True},{}))
        self.assertFalse(i.eligible({}, {'contact_status':'provided'}))
        self.assertFalse(i.eligible({}, {'reception_status':'abusive'}))
    def test_no_known_contact_and_decline_capture_can_interact(self):
        self.assertTrue(i.eligible({}, {'contact_capture_declined':True}))
    def test_concrete_appointment(self):
        self.v['interaction_appointment']=True;self.arm();self.assertNotIn('interaction_pending',self.v)
    def test_stale_round(self):
        self.messages.insert(-1,{'id':'c2','direction':'incoming'});self.arm();self.assertNotIn('interaction_pending',self.v)
    def test_no_recursive_touch(self):
        self.messages[-1]['interaction_touch']=True;self.arm();self.assertNotIn('interaction_pending',self.v)
    def test_plan_contract(self):
        ctx={'event':'interaction_due'}
        self.assertIsNone(i.validation_error({'action':'wait','messages':[]},ctx))
        for part in ({'asset_keys':['x']},{'script_id':'price'},{'purpose':'contact_invitation'},{'text':'x'*101}):
            self.assertTrue(i.validation_error({'action':'reply','messages':[part]},ctx))
    def test_delivery_rechecks_round_owner_and_revision(self):
        part={'interaction_touch':True,'interaction_revision':'1','interaction_round':'c1'}
        policy={'enabled':True,'revision':'1','inbox_ids':[123]}
        self.assertTrue(i.delivery_allowed(part,{}, {},self.messages,policy,123))
        self.assertFalse(i.delivery_allowed(part,{}, {},self.messages,policy,999))
        self.assertFalse(i.delivery_allowed(part,{'handoff':True}, {},self.messages,policy,123))
        self.assertFalse(i.delivery_allowed(part,{}, {},self.messages,{**policy,'revision':'2'},123))
        self.assertFalse(i.delivery_allowed(part,{}, {},self.messages+[{'id':'new','direction':'incoming'}],policy,123))
    def test_cancel_preserves_quota_and_other_schedule(self):
        self.v.update(silence_step=3,next_check_at='tomorrow');self.arm();i.cancel(self.v);self.assertEqual(self.v['silence_step'],3);self.assertEqual(self.v['next_check_at'],'tomorrow')

if __name__=='__main__':unittest.main()
