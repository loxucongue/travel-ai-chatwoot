"""Offline ownership model. Never executes a unit, SSH command or media installation."""
from hashlib import sha256
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest


@pytest.fixture
def module():
    spec = importlib.util.spec_from_file_location('focus_release', Path(__file__).with_name('rollout.py'))
    m = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, fcntl=SimpleNamespace(), grp=SimpleNamespace()):
        spec.loader.exec_module(m)
    return m


class Worker:
    def __init__(self, m):
        self.m=m
        self.live=m.TARGET['pid']
        self.temp=0
        self.lock=self.live
        self.changes=[]
        self.compiled={self.live:False}
        self.new=False
        self.fail=''
        self.next_pid=self.live
        m.s=self
        m.audit=self
        m.au=SimpleNamespace(guard=lambda report: self.point('owner_guard'))
        m.stage=SimpleNamespace(read=lambda path: {'unit_files':{}})
        m.settings=lambda: {}
        m.mounted=self.mounted
        m.prepare=self.prepare
        m.ready=self.ready
        m.preserved=lambda: self.point('preserved')
        m.capacity=lambda: self.point('capacity')
        m.DROP=SimpleNamespace(exists=lambda: self.new)
        m.config=lambda new: m.require(new==self.new,'config')
        m.log=lambda name,**values: self.changes.append(name)
        m.quiet=self.quiet
        m.files=lambda folder: {}
        m.BASE=m.MANIFEST={}
        m.install=self.install

    def point(self, label):
        if self.fail==label:
            self.fail=''
            raise RuntimeError(label)

    def pid(self, name):
        assert name in (self.m.LIVE, self.m.TEMP)
        return self.live if name==self.m.LIVE else self.temp

    def mounted(self, pid, new, active=None):
        assert pid and self.compiled[pid]==new
        assert self.owns_lock(pid)==active

    def owns_lock(self, pid):
        return pid and self.lock==pid

    def units(self):
        return {self.m.LIVE:{**self.m.TARGET, 'pid':self.live}}

    def run(self,*args):
        assert args==('systemctl','start',self.m.LIVE)
        assert not self.live and self.temp==self.lock
        self.next_pid+=1
        self.live=self.next_pid
        self.compiled[self.live]=self.new
        self.point('boot')

    def quiet(self, before, standby, reporting=True, check_receipts=False):
        assert self.live==before and self.temp==standby
        assert self.owns_lock(before if reporting else standby)
        assert check_receipts == (reporting and not self.compiled[before])
        self.point('quiet_old' if reporting else 'quiet_bridge')

    def stop(self,name,pid):
        assert pid and self.pid(name)==pid
        follower=self.live if name==self.m.TEMP else self.temp
        assert follower and follower in self.compiled
        if name==self.m.LIVE:
            self.live=0
        else:
            self.temp=0
        if self.owns_lock(pid):
            self.lock=follower
        self.changes.append('stop:'+name)

    def prepare(self, new):
        assert self.live and self.owns_lock(self.live) and not self.temp
        self.next_pid+=1
        self.temp=self.next_pid
        self.compiled[self.temp]=new
        self.point('prepare')
        return self.temp

    def ready(self, unit, new, active, expected=0):
        actual=self.pid(unit)
        assert not expected or expected==actual
        self.mounted(actual, new, active)
        self.point('bridge_ready' if unit==self.m.TEMP else ('final' if active else 'live_prepared'))
        return actual

    def db_gate(self):
        self.point('db_gate')

    def host_matches(self):
        return True

    def read_db(self,path):
        return {'callbacks':0,'active_runs':0,'submitting':0}

    def install(self,new):
        assert new!=self.new
        self.new=new
        self.point('install')


def test_prepared_before_drain_and_safe_reverse(module):
    worker=Worker(module)
    module.switch(True)
    assert not worker.temp and worker.new and worker.live==worker.lock
    assert worker.changes==['prepared','draining','stop:'+module.LIVE,
                            'bridge_active','stop:'+module.TEMP,'active']
    module.switch(False)
    assert not worker.temp and not worker.new and worker.live==worker.lock


@pytest.mark.parametrize('at',['prepare','preserved','quiet_old','db_gate','install','bridge_ready',
                               'boot','live_prepared','quiet_bridge','final'])
def test_restore_without_parallel_owner(module, at):
    worker=Worker(module)
    worker.fail=at
    with pytest.raises(RuntimeError,match=at):
        module.switch(True)
    assert not worker.new and worker.live and worker.live==worker.lock and not worker.temp
    assert not worker.compiled[worker.live]


def test_refuse_target_drift(module):
    worker=Worker(module)
    module.TARGET={**module.TARGET,'pid':worker.live-1}
    module.audit=SimpleNamespace(units=lambda: {module.LIVE:{'pid':worker.live}})
    with pytest.raises(RuntimeError,match='changed_target'):
        module.switch(True)
    assert worker.live==worker.lock and not worker.temp and not worker.changes


def test_reverse_checks_ownership_even_if_ingress_is_down(module):
    worker=Worker(module)
    module.switch(True)
    worker.fail='preserved'
    module.switch(False)
    assert worker.live==worker.lock and not worker.new
    worker=Worker(module)
    module.switch(True)
    worker.fail='owner_guard'
    with pytest.raises(RuntimeError,match='owner_guard'):
        module.switch(False)
    assert worker.live==worker.lock and worker.new and not worker.temp


def test_transient_queue_rechecks_full_gate(module):
    worker=Worker(module)
    times=iter((1,0))
    worker.read_db=lambda db: {'callbacks':next(times),'active_runs':0,'submitting':0}
    module.time=SimpleNamespace(monotonic=lambda:0,sleep=lambda delay:None)
    worker.fail='db_gate'
    with pytest.raises(RuntimeError,match='db_gate'):
        module.queue_gate()


@pytest.mark.parametrize('reason', ['recover', 'deadline', 'overdue', 'unknown', 'unique', 'owner'])
def test_second_sample_must_still_pass_full_gate(module,reason):
    worker = Worker(module)
    times = iter([0, 0, 126 if reason=='deadline' else 1])
    module.time = SimpleNamespace(monotonic=lambda:next(times),sleep=lambda delay:None)
    worker.read_db = lambda db: dict(callbacks=0,active_runs=0,submitting=0,
        unknown_receipts=17 if reason=='unknown' else 16,reused_external_inboxes=0,
        heartbeats_s={'live-maintenance-worker':61,'live-reply-worker':0})
    worker._database_checks = lambda *a, **kw: dict(heartbeats=False,queue_quiet_at_sample=True,
        no_failed_or_overdue_tasks=reason!='overdue',continuous_admission=reason!='owner',
        unique_both_engines=reason!='unique')
    calls = []
    def gate():
        calls.append(1)
        if len(calls)==1:
            raise ValueError('unsafe_queue')
    worker.db_gate = gate
    if reason=='recover':
        module.queue_gate()
        assert len(calls)==2
    else:
        with pytest.raises(TimeoutError if reason=='deadline' else ValueError):
            module.queue_gate()
        assert len(calls)==1


@pytest.mark.parametrize('case', ['resolved', 'unresolved', 'only_callback', 'expired', 'unrelated',
                                   'timeout', 'other_task_failed', 'new_unknown'])
def test_busy_submission_never_bypasses_admission(module, case):
    worker = Worker(module)
    times = iter([0,0,126 if case=='timeout' else 1])
    module.time = SimpleNamespace(monotonic=lambda:next(times),sleep=lambda delay:None)
    free = dict(callbacks=0, active_runs=0, submitting=0, unknown_receipts=16,
                heartbeats_s={}, reused_external_inboxes=0)
    busy = dict(free, callbacks=1, submitting=int(case!='only_callback'),
                unknown_receipts=18 if case=='unrelated' else 17)
    samples = iter([free, busy, dict(free, unknown_receipts=17 if case=='unresolved' else 16)])
    worker.read_db = lambda db: next(samples)
    worker._database_checks = lambda *a, **kw: dict(heartbeats=case!='expired',
        queue_quiet_at_sample=False, no_failed_or_overdue_tasks=case!='other_task_failed',
        continuous_admission=True, unique_both_engines=True)
    calls = []
    def gate():
        calls.append(1)
        if len(calls)==1:
            raise ValueError('new_unknown_delivery' if case=='new_unknown' else 'unsafe_queue')
        if case=='unresolved':
            raise ValueError('new_unknown_delivery')
    worker.db_gate = gate
    if case=='resolved':
        module.queue_gate()
    else:
        with pytest.raises(TimeoutError if case=='timeout' else ValueError):
            module.queue_gate()
    assert len(calls)==(2 if case in ('resolved','unresolved') else 1)


def test_same_count_cannot_hide_a_new_unknown_receipt(module):
    with module.sqlite3.connect(':memory:') as db:
        db.execute('create table outbound_messages(id integer primary key, status text)')
        assert len(module.PRIOR_UNKNOWN)==16
        db.executemany("insert into outbound_messages values (?, 'submission_unknown')",
                       [(n,) for n in module.PRIOR_UNKNOWN])
        assert module.existing_receipts_only(db)
        db.execute("update outbound_messages set status='sent' where id=5716")
        assert module.existing_receipts_only(db)
        db.execute("insert into outbound_messages values (54786, 'unknown')")
        assert not module.existing_receipts_only(db)
        db.execute("update outbound_messages set status='submission_unknown' where id=54786")
        assert not module.existing_receipts_only(db)
        db.execute("update outbound_messages set status='sent' where id=54786")
        assert module.existing_receipts_only(db)


def test_snapshot_is_released_before_sleep_and_must_be_clean(module):
    db = module.sqlite3.connect(':memory:', isolation_level=None)
    module.DB = Path(__file__).resolve()
    db.execute('create table outbound_messages(id integer primary key, status text)')
    db.execute("insert into outbound_messages values (54786,'submission_unknown')")
    module.sqlite3 = SimpleNamespace(connect=lambda *a,**kw: db)
    module.active_since = lambda pid: 1
    module.reporting_window = lambda db,since: True
    module.s = SimpleNamespace(idle=lambda conn,au:conn.in_transaction,
                               pid=lambda name:1 if name==module.LIVE else 2)
    module.au = object()
    module.audit = SimpleNamespace(owns_lock=lambda pid:pid==1)
    sleeps = []
    def sleep(delay):
        assert not db.in_transaction and not sleeps
        sleeps.append(delay)
        db.execute('pragma query_only=off')
        db.execute("update outbound_messages set status='sent'")
        db.execute('pragma query_only=on')
    module.time = SimpleNamespace(monotonic=lambda:0,sleep=sleep)
    module.quiet(1,2,check_receipts=True)
    assert len(sleeps)==1 and not db.in_transaction
    db.close()


def test_preserve_pilot_loader_inode_in_both_namespaces(module):
    module.s=SimpleNamespace(ENV='old-env')
    module.au=SimpleNamespace(ENV='authority',grant=lambda:'unchanged')
    assert len(module.BIND.split())==2
    assert module.BIND.split()[1]==f'{module.LOADER}:{module.APP}/pilot_market.py'
    for new in (False,True):
        props=module.properties(new)
        assert 'Environment=authority=unchanged' in props
        assert f'Environment=CHINA2GO_PILOT_BUNDLE={module.AU}/worker' in props
        mounts=[p for p in props if p.startswith('BindReadOnlyPaths=')]
        assert mounts==['BindReadOnlyPaths='+(module.BIND if new else f'{module.OLD}:{module.APP} {module.LOADER}:{module.APP}/pilot_market.py')]


def test_file_inventory_sensitive_to_every_byte(tmp_path,module):
    path=tmp_path/'route-package.json'
    path.write_bytes(b'1')
    before=module.files(tmp_path)
    assert before=={'route-package.json':sha256(b'1').hexdigest()}
    path.write_bytes(b'2')
    assert module.files(tmp_path)!=before


def test_exact_candidate_delta(module):
    base = {'jiangnan/route-package.json': 'retained', 'pilot_market.py': 'original',
            'reception_v3/live.py': 'old', 'reception_v3/runtime.py': 'old', 'reception_v3/service.py': 'old'}
    changes = {'reception_v3/'+key+'.py': 'new' for key in
               ['live','runtime','service','winter_offer','kora_completion','picture_preference']}
    merged = {**base, **changes}
    assert module.candidate_changes(base,merged)==sorted(changes)
    for key in merged:
        with pytest.raises(RuntimeError,match='unexpected_worker_change'):
            module.candidate_changes(base,{k:v for k,v in merged.items() if k!=key})
    for name in ('pilot_market.py','reception_v3/other.py','jiangnan/route-package.json'):
        with pytest.raises(RuntimeError,match='unexpected_worker_change'):
            module.candidate_changes(base,{**merged,name:'changed'})


@pytest.mark.parametrize('new',[True,False])
def test_existing_jiangnan_probe_uses_installed_materials_read_only(module,new):
    module.s=SimpleNamespace(ENV='old-env',PY='python')
    module.au=SimpleNamespace(ENV='authority',grant=lambda:'unchanged')
    calls=[]
    module.command=lambda name,args,**opts: calls.append((name,args,opts))
    module.retained_business(new)
    assert len(calls)==1
    name,args,opts=calls[0]
    assert name=='jiangnan-'+('new' if new else 'old') and opts['ok']
    assert args[-3:]==[module.RETAINED/'verify.py',module.BACK,'active']
    assert '-pBindReadOnlyPaths='+(module.BIND if new else module.BEFORE) in args
    assert {'-pPrivateNetwork=yes','-pProtectSystem=strict','-pIPAddressDeny=any'}<=set(args)
    assert not any('ReadWritePaths=' in str(arg) for arg in args)


@pytest.mark.parametrize(('age','delay','owner_age','expected'),[
    (2,0,600,True), (34,1,600,True), (36,1,600,False), (-5,0,600,False),
    (5,-1,600,False), (5,1,3,False), (1,0,0,False),
])
def test_bi_heartbeat_and_commit_must_belong_to_owner(module,age,delay,owner_age,expected):
    with module.sqlite3.connect(':memory:') as db:
        db.executescript('''
            create table bi_refresh (id integer primary key, refreshed_at text);
            create table worker_heartbeats(worker_id text primary key, last_seen_at text);
        ''')
        now=db.execute("select unixepoch()").fetchone()[0]
        db.execute("insert into bi_refresh values (1,datetime(?,'unixepoch'))",(now-age,))
        assert not module.reporting_window(db,now-owner_age)
        db.execute("insert into worker_heartbeats values ('live-reporting-worker',datetime(?,'unixepoch'))",
                   (now-age+delay,))
        assert module.reporting_window(db,now-owner_age) is expected


@pytest.mark.parametrize('case',['both','inherited','lost_owner','missing','future'])
def test_final_readiness_requires_real_heartbeats(module,case):
    worker=Worker(module)
    db=module.sqlite3.connect(':memory:')
    db.execute('create table worker_heartbeats(worker_id text primary key, last_seen_at text)')
    now=db.execute('select unixepoch()').fetchone()[0]
    db.execute("insert into worker_heartbeats values ('live-reply-worker',datetime(?,'unixepoch'))",(now,))
    if case!='missing':
        when={'inherited':now-42,'future':now+60}.get(case,now-2)
        db.execute("insert into worker_heartbeats values ('live-maintenance-worker',datetime(?,'unixepoch'))",(when,))
    db.commit()
    before=db.total_changes
    module.active_since=lambda pid: now-10
    module.DB=Path(__file__).resolve()
    module.sqlite3=SimpleNamespace(connect=lambda *a,**kw:db)
    ticks=iter([0,0,61])
    module.time=SimpleNamespace(monotonic=lambda:next(ticks),sleep=lambda delay: None)
    if case=='both':
        module.own_heartbeats(worker.live)
    elif case=='lost_owner':
        worker.lock=0
        with pytest.raises(RuntimeError,match='heartbeat_owner'):
            module.own_heartbeats(worker.live)
    else:
        with pytest.raises(TimeoutError,match='owner_heartbeats'):
            module.own_heartbeats(worker.live)
    assert db.total_changes==before and db.execute('pragma query_only').fetchone()==(1,)
    db.close()


def test_rollback_restores_prior_service_without_rewriting_assets(module):
    worker=Worker(module)
    module.switch(True)
    records=[]
    module.acceptance=lambda new,phase: (records.append((new,phase)),worker.live)[1]
    module.state=lambda status,**kw: records.append((status,kw))
    module.rollback()
    assert not worker.new and worker.live==worker.lock and not worker.temp
    assert records==[(False,'reverted'),('rolled_back',dict(pid=worker.live,version=module.PRIOR))]
