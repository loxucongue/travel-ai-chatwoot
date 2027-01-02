from hashlib import sha256
import importlib.util
from pathlib import Path
import json
import sqlite3
import unittest

spec=importlib.util.spec_from_file_location('receipt',Path(__file__).with_name('stopped_receipt.py'))
tool=importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


class Receipt(unittest.TestCase):
    def setUp(self):
        self.db=db=sqlite3.connect(':memory:')
        db.executescript("""
        create table conversation_states(id,inbox_binding_id,chatwoot_conversation_id,tenant_id,ai_engine_version,effective_ai_state);
        insert into conversation_states values(1,2,3,4,'v3','CHANNEL_BLOCKED');
        create table automation_sessions(id,messages,revision,generation,conversation_state_id,inbox_binding_id,environment,engine_version,mode,due_at,controls);
        create table automation_runs(id,session_id,status,completed_at);
        insert into automation_runs values(6,5,'completed','old');
        create table handoff_tasks(id,conversation_state_id,status,claimed_at,reason_code);
        insert into handoff_tasks values(7,1,'pending',null,'channel_send_failed');
        create table outbound_messages(id,source_id,conversation_state_id,source_type,media_id,content_type,chatwoot_message_id,status,error_code,submitted_at,idempotency_key);
        insert into outbound_messages values(9,5,1,'ai',8,'image',10,'failed','channel_send_failed','2020-01-01','live-v3:5:a');
        create table message_events(conversation_state_id,chatwoot_message_id,status,private,direction,attribution);
        insert into message_events values(1,10,'failed',0,'outgoing','ai');
        """)
        self.ref=dict(session=5,state=1,chat=3,tenant=4,inbox=2,revision=11,generation=12,run=6,
                      task=7,length=2,part='a',plan='p',outbound=9,media=8,receipt=10)
        self.raw=json.dumps([{'id':'x','status':'sent'},dict(id='a',status='submitting',media_id=8,
                       run_id=6,plan_id='p',direction='outgoing',content_type='image')])
        db.execute("""insert into automation_sessions values(5,?,11,12,1,2,'live','v3','journey',null,
                      '{"simulation":{"status":"stopped"}}')""",(self.raw,))
        db.commit()

    def tearDown(self):
        self.db.close()

    def attempt(self, **kwargs):
        with sqlite3.connect(':memory:') as test:
            self.db.backup(test)
            save=[]
            options=dict(save=save.append,expected=sha256(self.raw.encode()).hexdigest(),owner=lambda:None)
            result=tool.sync(test,self.ref,**{**options,**kwargs})
            self.assertEqual(result['count'],1)
            self.assertEqual(test.total_changes,1)
            self.assertEqual(self.raw,save[0]['before'])
            after=json.loads(self.raw)
            after[-1].update(status='failed',chatwoot_message_id=10)
            self.assertEqual(json.loads(test.execute('select messages from automation_sessions').fetchone()[0]),after)
            self.assertEqual(test.execute('select status from handoff_tasks').fetchone()[0],'pending')
            test.execute('begin')
            with self.assertRaises(ValueError):
                tool.check(test,self.ref)

    def test_target_and_idempotence(self):
        self.attempt()

    def test_ownership_and_evidence(self):
        with self.assertRaises(ValueError):
            self.attempt(expected='mismatch')
        def fail(*args):
            raise RuntimeError('blocked')
        for error in ('owner','save'):
            with self.assertRaises(RuntimeError):
                self.attempt(**{error:fail})

    def test_refuse_drift(self):
        for key in self.ref:
            with self.subTest(key=key):
                self.db.execute('begin')
                with self.assertRaises(ValueError):
                    tool.check(self.db,{**self.ref,key:99})
                self.db.rollback()

    def test_reject_active_or_unresolved(self):
        for sql in ["update handoff_tasks set status='claimed'", "update outbound_messages set status='delivered'",
                    "update outbound_messages set idempotency_key='other'", "update outbound_messages set status='submission_unknown'",
                    "update outbound_messages set submitted_at=datetime('now')", "update message_events set status='read'",
                    "update automation_sessions set due_at='soon'", "update automation_sessions set controls='{}'",
                    "update conversation_states set effective_ai_state='ready'",
                    "insert into message_events values(1,11,'sent',0,'incoming','guest')",
                    "insert into automation_runs values(15,5,'processing',null)",
                    "update automation_sessions set messages=json_set(messages,'$[0].status','draft')"]:
            with self.subTest(sql=sql):
                self.db.execute('begin')
                self.db.execute(sql)
                with self.assertRaises(ValueError):
                    tool.check(self.db,self.ref)
                self.db.rollback()


if __name__=='__main__':
    unittest.main()
