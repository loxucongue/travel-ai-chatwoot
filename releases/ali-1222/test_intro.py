"""Read-only historical decision replay and local V1 Ali delivery regressions.

Run directly with a Python environment containing the app dependencies.
No mocked outbound calls: verification only advances in-memory evaluation rows.
"""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace, ModuleType
import unittest
from unittest.mock import patch

ALI = 'tibet_ali_15d'
NOW = '2026-12-22T08:30:00+00:00'
ASSETS = ('ali15_map', 'ali15_kailash', 'ali15_vehicle', 'ali15_oxygen', 'ali15_rongbuk')


def _row(snapshot, db):
    from app.models import InboxBinding
    from sqlalchemy import select
    binding = db.scalar(select(InboxBinding.id).where(InboxBinding.tenant_id == 1).limit(1)) if db is not None else None
    if db is not None:
        assert binding is not None, 'missing tenant 1 inbox'
    return SimpleNamespace(id=-1001, inbox_binding_id=binding, environment='evaluation', conversation_state_id=None,
        virtual_now=snapshot['now'], controls={'route_variant':snapshot.get('route_variant',''),
        'v3':deepcopy(snapshot['state']), 'simulation':{'status':'running','last_wall_at':snapshot['now']}},
        messages=deepcopy(snapshot['messages']), memory=deepcopy(snapshot.get('profile',{})), generation=1, due_at=None)


def _run(s, row, bundle, decision, db=None, trace=None, snapshot=None, rid=-1):
    from app.reception_v3.runtime import Decision
    if snapshot is None:
        snapshot = {'event':s.state(row).get('pending_event') or 'customer_message', 'now':row.virtual_now,
                    'profile':row.memory, 'state':s.state(row), 'route_variant':row.controls['route_variant'],
                    'messages':row.messages, 'buffered_questions':[m for m in row.messages
                            if m.get('id') in s.state(row).get('buffered_questions', [])]}
    snap = {**snapshot, 'skills':bundle}
    run = SimpleNamespace(id=rid, input_snapshot=snap, trace=deepcopy(trace or {}), generation=row.generation)
    s.apply_decision(db, row, run, bundle, Decision.model_validate(decision).model_dump())
    return run.trace


def _step(s, row, seconds):
    s.advance(row, s.later(row.controls['simulation']['last_wall_at'], seconds))


def _deliver(s, row, limit=100):
    before = sum(m.get('status') == 'draft' for m in row.messages)
    for _ in range(min(before, limit)):
        _step(s, row, max(1, s.state(row).get('delivery_interval', 1)))
    assert sum(m.get('status') == 'draft' for m in row.messages) == max(before - limit, 0), 'draft stalled'
    return min(before, limit)


def _assert_quote(s, row):
    quotes = [m for m in row.messages if m.get('post_quote_minutes') and m.get('status') == 'simulated_delivered']
    if not quotes:
        state = s.state(row)
        assert state.get('route_checkpoint') == 'quote_wait' and state.get('appointment_pending'), 'missing quote checkpoint'
        answers = [m for m in row.messages if m.get('status') == 'simulated_delivered'
                   and not m.get('introduction_content') and not m.get('overview_route')]
        assert state['next_check_at'] == s.later(answers[-1]['confirmed_at'], state['next_check_minutes'] * 60)
        return 0
    assert quotes, 'expected original price'
    pending = s.state(row).get('post_quote_pending') or {}
    assert pending.get('quote_ids') == [m['id'] for m in quotes], 'quote ids'
    assert s.state(row)['next_check_at'] == pending['due_at'] == s.later(
        quotes[-1]['confirmed_at'], quotes[-1]['post_quote_minutes'] * 60), 'timer drift'
    return len(quotes)


def _assert_intro(s, row):
    v = s.state(row)
    assert v['completed_introductions'].count(ALI) == 1 and not v.get('ali_intro_paused')
    sent = [m for m in row.messages if m.get('direction') == 'outgoing' and m.get('status') in s.post_quote.DELIVERED]
    keys = [m['asset_key'] for m in sent if m.get('asset_key')]
    for key in ASSETS:
        assert keys.count(key) == 1, (key, keys.count(key))
    assert len(keys) == len(set(keys)), 'repeated media'
    intro = [m['content'] for m in sent if m.get('introduction_content') and m.get('content')]
    assert len(intro) == len(set(intro)), 'repeated intro text'
    return len(keys)


def verify(service, snapshot, decision, bundle, db, trace=None):
    """Replay initial intake or a price interruption, never send, never mutate an ORM session row."""
    s = service
    row = _row(snapshot, db)
    decision = deepcopy(decision)
    _run(s, row, bundle, decision, db, trace, snapshot)
    first = _deliver(s, row)
    state = s.state(row)
    result = {'initial_parts':first, 'completed':False}
    if state.get('intake_status') == 'waiting':
        mode = 'prepared' if decision.get('messages') else 'configured'
        assert state['intake_deadline'] == s.later(row.virtual_now, 30)
        if mode == 'prepared':
            assert any(m.get('content') == decision['messages'][0]['text'] for m in row.messages)
            assert not any(m.get('content_type') == 'input_select' for m in row.messages), 'duplicate party question'
        _step(s, row, 29)
        assert not s.state(row).get('pending_event'), 'early intro'
        _step(s, row, 1)
        assert s.state(row)['pending_event'] == 'intake_due'
        result.update(mode=mode, wait_seconds=30)
    elif decision.get('route_choice') == 'recommend':
        assert not state.get('ali_intro_paused') and row.controls['route_variant'] == snapshot.get('route_variant', '')
        assert not any(m.get('introduction_content') and m.get('run_id') == -1 for m in row.messages)
        result.update(mode='recommend', quote_parts=_assert_quote(s, row))
        return result
    elif decision.get('answer_before_introduction'):
        assert not state.get('pending_event') and not state.get('buffered_questions')
        result.update(mode='combined', quote_parts=_assert_quote(s, row),
                      assets=_assert_intro(s, row), completed=True)
        return result
    else:
        assert state.get('ali_intro_paused') and ALI not in state.get('completed_introductions', []), 'missing pause'
        assert not any(m.get('status') == 'simulated_delivered' and m.get('introduction_content')
                       and m.get('run_id') == -1 for m in row.messages), 'unsolicited continuation'
        result.update(mode='paused', quote_parts=_assert_quote(s, row))
        # Explicit customer request is simulated separately from the historical answer.
        _step(s, row, 15)
        s.add_message(db, row, '請繼續介紹阿里15天行程', 'evaluation-continue')
        assert not s.state(row).get('post_quote_pending')
    new_trace = _run(s, row, bundle, {'route_variant':ALI, 'start_introduction':True}, db, rid=-2)
    if result['mode'] == 'paused':
        assert new_trace.get('ali_resume')
    result['intro_parts'] = _deliver(s, row)
    result['assets'] = _assert_intro(s, row)
    assert s.state(row)['pending_event'] == 'introduction_completed'
    result['completed'] = True
    return result


def _example():
    text = '6～9月阿里大環線轉山15日'
    incoming = {'id':'a', 'content':text, 'direction':'incoming', 'content_type':'text', 'created_at':NOW}
    snapshot = {'event':'customer_message','now':NOW, 'route_variant':'', 'profile':{}, 'messages':[incoming],
                'buffered_questions':[incoming], 'state':{'buffered_questions':['a'],'pending_event':'customer_message'}}
    decision = {'route_variant':ALI, 'route_choice':'selected', 'substantive_reply':True, 'messages':[
        {'text':'這是阿里15天的安排喔，您這次有幾位呢？', 'question_topic':'party'}]}
    trace = {'logs':[{'node':'route_understanding','status':'completed','customer_message_ids':['a'],
                       'interpretation':{'intent':'select','selected_route':ALI,'evidence':[{'message_id':'a','quote':text}]}}]}
    return snapshot, decision, trace


def _quote(continue_now):
    return {'route_variant':ALI, 'interrupt':True, 'answer_before_introduction':continue_now, 'followup_checkpoint':'quote_wait','messages':[
        {'text':'先給您看車和住宿。'},
        {'text':'這是我們的車。','asset_keys':['ali15_vehicle','ali15_oxygen']},
        {'text':'這是珠峰那晚。','asset_keys':['ali15_rongbuk']},
        {'script_id':'price_06'}]}


class IntroRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import os, sys
        from contextlib import ExitStack
        root = Path(__file__).resolve().parents[2]
        backend = Path(os.environ.get('ALI_TEST_BACKEND', root / 'tmp/ali-prod-1222/backend'))
        sys.path[:0] = [str(backend), str(Path(__file__).parent)]
        env = patch.dict(os.environ, APP_PROFILE='evaluation', DATABASE_URL='sqlite://', OUTBOUND_MODE='disabled',
                         LIVE_SOP_ENABLED='false', CHATWOOT_WRITE_ENABLED='false', RELAY_BASE_URL='', RELAY_API_TOKEN='')
        env.start()
        cls.addClassCleanup(env.stop)
        from app import material_library as library
        from app import reception_v3
        from app.reception_v3 import service
        from intro import patch as inject
        s = cls.s = ModuleType('service_ali_test')
        path = backend / 'app/reception_v3/service.py'
        source = path.read_text(encoding='utf-8')
        if 'def _ali_intro_flow(' not in source:
            source = inject(source)
        exec(compile(source, str(path), 'exec'), s.__dict__)
        raw = json.loads((backend / 'data/route-packages/tibet_ali_15d/route-package.json').read_text(encoding='utf-8-sig'))
        groups = {k:{'text':g['approved_text'], 'assets':g['asset_keys'], 'delivery_mode':g.get('delivery_mode')}
                  for k,g in raw['content_groups'].items()}
        spec = {**raw, 'groups':groups, 'introduction_sequence':raw['content_sequence'], 'interval_seconds':2,
                'scripts':[{'id':'price_06','answer_text':'依核定報價。','status':'active'}]}
        cls.bundle = {'routes':{ALI:spec}, 'digest':'local', 'intake':{'enabled':True}, 'material_rules':[],
                      'lead_capture':{'enabled':True,'post_quote_invitation_minutes':5},
                      'reply':{'opening_messages':['問候'], 'opening_interval_seconds':2},
                      'silence':{'enabled':True,'intervals_minutes':[25,60]}}
        materials = [{'key':asset, 'content_type':'image', 'content_group_key':key, 'routes':[ALI]}
                     for key, group in groups.items() for asset in group['assets']]
        def resolve(db, keys, route, tenant):
            return [{'asset_key':k, 'media_hash':k, 'content_type':'image'} for k in keys]
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        for mod in (s, library):
            stack.enter_context(patch.object(mod, 'tenant_for_session', lambda *a:1))
            stack.enter_context(patch.object(mod, 'candidate_materials', lambda *a:materials))
            stack.enter_context(patch.object(mod, 'resolve_materials', resolve))
        stack.enter_context(patch.object(s, 'compile_skills', lambda db:cls.bundle))
        stack.enter_context(patch.object(reception_v3, 'service', s))

    def setup_entry(self, intro_count=None):
        snapshot, decision, trace = _example()
        row = _row(snapshot, None)
        _run(self.s, row, self.bundle, decision, trace=trace, snapshot=snapshot)
        _deliver(self.s, row)
        self.assertEqual(self.s.state(row)['intake_status'], 'waiting')
        if intro_count is not None:
            _step(self.s, row, 30)
            _run(self.s, row, self.bundle, {'route_variant':ALI,'start_introduction':True}, rid=-2)
            _deliver(self.s, row, intro_count)
        return row

    def test_entry(self):
        x, d, t = _example()
        self.assertEqual(verify(self.s, x, d, self.bundle, None, t)['mode'], 'prepared')
        self.assertEqual(verify(self.s, x, {**d, 'followup_checkpoint':'month_wait'},
                                self.bundle, None, t)['mode'], 'prepared')
        d.update(messages=[], start_introduction=True)
        self.assertEqual(verify(self.s, x, d, self.bundle, None, t)['mode'], 'configured')

    def test_interruption(self):
        for n in (None, 0, 5, 16, 25):
            with self.subTest(delivered=n):
                row = self.setup_entry(n)
                self.s.add_message(None, row, '請報價', 'b')
                x = {'event':'customer_message','now':row.virtual_now, 'messages':row.messages, 'state':self.s.state(row),
                     'profile':row.memory,'route_variant':ALI, 'buffered_questions':[row.messages[-1]]}
                self.assertEqual(verify(self.s, x, _quote(False), self.bundle, None)['mode'], 'paused')

    def test_combined(self):
        for n in (None, 0, 1, 16, 28):
            with self.subTest(delivered=n):
                row = self.setup_entry(n)
                self.s.add_message(None, row, '請給我詳細行程及報價', 'b')
                _run(self.s, row, self.bundle, _quote(True), rid=-3)
                _deliver(self.s, row)
                _assert_quote(self.s, row)
                _assert_intro(self.s, row)
                self.assertFalse(self.s.state(row).get('pending_event'))
                self.assertFalse(self.s.state(row)['buffered_questions'])

    def test_route_checkpoint_only(self):
        row = self.setup_entry(6)
        self.s.add_message(None, row, '阿里15日完整行程及費用', 'b')
        _run(self.s, row, {**self.bundle,'lead_capture':{'enabled':False}}, _quote(True), rid=-3)
        _deliver(self.s, row)
        self.assertEqual(_assert_quote(self.s, row), 0)
        _assert_intro(self.s, row)
        self.assertEqual(self.s.state(row)['next_check_minutes'], 180)

    def test_merged_intake(self):
        row = self.setup_entry()
        self.s.add_message(None, row, '有2位，請報價', 'b')
        row.controls['v3'].pop('intake_answered')
        _run(self.s, row, self.bundle, _quote(False), rid=-3)
        self.assertTrue(self.s.state(row)['ali_intro_paused'])
        self.assertEqual(self.s.state(row)['delivery_kind'], 'reply')

    def test_prior_content_does_not_arm(self):
        row = self.setup_entry()
        self.s.add_message(None, row, '請報價', 'b')
        row.controls['v3'].pop('intake_answered')
        row.messages.insert(-1, {'direction':'outgoing','status':'sent','v3_kind':'reply','content':'其他資料'})
        _run(self.s, row, self.bundle, _quote(True), rid=-3)
        self.assertFalse(self.s.state(row).get('ali_intro_paused'))
        self.assertEqual(self.s.state(row)['delivery_kind'], 'reply')

    def test_compare_route(self):
        row = self.setup_entry(6)
        self.s.add_message(None, row, '其他行程呢？', 'b')
        d = {'route_variant':ALI, 'interrupt':True, 'route_choice':'recommend', 'messages':[{'text':'也有十天。'}],
             'profile':{'discussion_route':'tibet_overview_10d'}}
        bundle = {**self.bundle, 'routes':{**self.bundle['routes'], 'tibet_overview_10d':{'name':'全覽'}}}
        _run(self.s, row, bundle, d, rid=-3)
        self.assertFalse(self.s.state(row).get('ali_intro_paused'))
        self.assertEqual(self.s.state(row)['delivery_kind'], 'reply')

    def test_comparison_uses_rendered_quote_route(self):
        target = 'tibet_overview_10d'
        script = 'price_group_12280_shared_1'
        other = {'name':'全覽', 'scripts':[{'id':script, 'answer_text':'全覽10天核定價。','status':'active'}]}
        bundle = {**self.bundle, 'routes':{**self.bundle['routes'],target:other}}
        for explicit in ('', target):
            for recommend in (False, True):
                with self.subTest(explicit=explicit, recommend=recommend):
                    row = self.setup_entry(16)
                    self.s.add_message(None, row, '那全覽10天的費用呢？', 'b')
                    d = {'route_variant':ALI, 'interrupt':True, 'answer_before_introduction':True,
                         'messages':[{'script_id':script, 'route':explicit}]}
                    if recommend:
                        d.update(route_choice='recommend', profile={'discussion_route':target})
                    _run(self.s, row, bundle, d, rid=-3)
                    self.assertEqual(_deliver(self.s, row), 1)
                    self.assertEqual(row.messages[-1]['content'], '全覽10天核定價。')
                    self.assertEqual(row.controls['route_variant'], ALI)
                    self.assertFalse(self.s.state(row).get('ali_intro_paused'))
                    self.assertFalse(self.s.state(row).get('completed_introductions'))

    def test_changed_captions(self):
        row = self.setup_entry(16)
        for m in row.messages:
            if (m.get('status') == 'simulated_delivered' and m.get('content')
                    and (m.get('overview_route') or m.get('ali_intro_group') in ('kora', 'holy_lakes'))):
                m['content'] = 'prior edition'
        self.s.add_message(None, row, '介紹及報價', 'b')
        _run(self.s, row, self.bundle, _quote(True), rid=-3)
        self.assertFalse(any(m.get('status') == 'draft' and m.get('ali_intro_group') in
                         ('itinerary_overview','kora','holy_lakes') for m in row.messages))

    def test_non_price_interruption_keeps_progress(self):
        for checkpoint in ('', 'month_wait', 'fitness_wait'):
            with self.subTest(checkpoint=checkpoint):
                row = self.setup_entry(16)
                remaining = [(m.get('content'), m.get('asset_key')) for m in row.messages if m.get('status') == 'draft']
                self.s.add_message(None, row, '夏天的天氣呢？', 'b')
                _run(self.s, row, self.bundle, {'route_variant':ALI, 'interrupt':True, 'followup_checkpoint':checkpoint,
                     'messages':[{'text':'夏天多雨'}]}, rid=-3)
                self.assertEqual(_deliver(self.s, row), 1)
                self.assertTrue(self.s.state(row)['ali_intro_paused'])
                self.s.add_message(None, row, '請繼續介紹', 'c')
                _run(self.s, row, self.bundle, {'route_variant':ALI,'start_introduction':True}, rid=-4)
                self.assertEqual([(m.get('content'), m.get('asset_key')) for m in row.messages
                                  if m.get('status') == 'draft'], remaining)
                _deliver(self.s, row)
                _assert_intro(self.s, row)

    def test_conflicting_start_suppressed(self):
        for paused in (False, True):
            for conflict in ({'opt_out':True}, {'profile':{'contact_capture_declined':True}},
                             {'profile':{'_departure_check':{'route':ALI,'result':{'status':'unavailable'}}}}):
                with self.subTest(paused=paused, condition=conflict):
                    row = self.setup_entry(16)
                    if paused:
                        self.s.add_message(None, row, '價錢？', 'b')
                        _run(self.s, row, self.bundle, _quote(False), rid=-3)
                        _deliver(self.s, row)
                    self.s.add_message(None, row, '先不要了', 'c')
                    trace = _run(self.s, row, self.bundle, {'route_variant':ALI,'route_choice':'selected',
                                 'start_introduction':True, **conflict}, rid=-4)
                    self.assertTrue(trace.get('ali_resume_suppressed'))
                    self.assertFalse(self.s.state(row).get('ali_intro_paused'))
                    self.assertFalse(self.s.state(row).get('delivery_kind'))
                    self.assertFalse(any(m.get('status') == 'draft' for m in row.messages))
                    self.assertFalse(self.s.state(row).get('completed_introductions'))

    def test_suppression_keeps_answer(self):
        row = self.setup_entry(7)
        self.s.add_message(None, row, '一月可以走嗎？', 'b')
        _run(self.s, row, self.bundle, {'route_variant':ALI,'start_introduction':True,
             'profile':{'_departure_check':{'route':ALI,'result':{'status':'unavailable'}}},
             'messages':[{'text':'一月沒有安排。'}]}, rid=-3)
        self.assertEqual(_deliver(self.s, row), 1)
        self.assertEqual(row.messages[-1]['content'], '一月沒有安排。')

    def test_entry_guards(self):
        for profile in ({'party_size':2}, {'party_size_range':'2-3'}, {'contact_capture_declined':True},
                        {'contact_value':'already'}, {'reception_status':'abusive'}):
            x,d,t = _example()
            x['profile'] = profile
            row = _row(x, None)
            _run(self.s, row, self.bundle, d, trace=t, snapshot=x)
            self.assertNotEqual(self.s.state(row).get('delivery_kind'), 'intake')
        for extra in ({'has_question':True}, {'answer_topics':['price']}, {'selected_route':'not_a_route'}):
            x,d,t = _example()
            t['logs'][0]['interpretation'].update(extra)
            row = _row(x, None)
            _run(self.s, row, self.bundle, d, trace=t, snapshot=x)
            self.assertNotEqual(self.s.state(row).get('delivery_kind'), 'intake')

    def test_protected(self):
        for extra in ({'stop_followup':True}, {'opt_out':True}, {'next_check_minutes':60}, {'action':'handoff'},
                      {'profile':{'contact_capture_declined':True}}, {'profile':{'contact_value':'provided'}},
                      {'profile':{'party_size':7}}, {'profile':{'group_type':'private'}},
                      {'profile':{'_departure_check':{'route':ALI,'result':{'status':'unavailable'}}}}):
            with self.subTest(case=extra):
                row = self.setup_entry(4)
                self.s.add_message(None, row, '先等等', 'b')
                trace = _run(self.s, row, self.bundle, {**_quote(True), **extra}, rid=-3)
                self.assertFalse(trace.get('ali_resume'))
                self.assertFalse(self.s.state(row).get('ali_intro_paused'))

    def test_repeated_interrupts(self):
        row = self.setup_entry(4)
        self.s.add_message(None, row, '請給我詳細行程及報價', 'b')
        _run(self.s, row, self.bundle, _quote(True), rid=-3)
        _deliver(self.s, row, 12)
        self.s.add_message(None, row, '其他問題', 'c')
        self.assertTrue(self.s.state(row)['route_review_pending'])
        _step(self.s, row, 60)
        _run(self.s, row, self.bundle, {'route_variant':ALI,'messages':[{'text':'直接答覆'}], 'interrupt':True}, rid=-4)
        self.assertEqual(_deliver(self.s, row), 1)
        self.assertTrue(self.s.state(row)['ali_intro_paused'])
        self.assertFalse(self.s.state(row).get('post_quote_pending'))
        self.s.add_message(None, row, '繼續', 'd')
        _run(self.s, row, self.bundle, {'route_variant':ALI,'start_introduction':True}, rid=-5)
        _deliver(self.s, row)
        _assert_intro(self.s, row)


if __name__ == '__main__':
    unittest.main(verbosity=2)
