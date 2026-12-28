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
    spec = importlib.util.spec_from_file_location('jiangnan_release', Path(__file__).with_name('rollout.py'))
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

    def quiet(self, before, standby, reporting=True):
        assert self.live==before and self.temp==standby
        assert self.owns_lock(before if reporting else standby)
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


def test_preserve_pilot_loader_inode_in_both_namespaces(module):
    module.s=SimpleNamespace(ENV='old-env')
    module.au=SimpleNamespace(ENV='authority',grant=lambda:'unchanged')
    assert len(module.BIND.split())==2
    assert module.BIND.split()[1]==f'{module.OLD}/pilot_market.py:{module.APP}/pilot_market.py'
    for new in (False,True):
        props=module.properties(new)
        assert 'Environment=authority=unchanged' in props
        assert f'Environment=CHINA2GO_PILOT_BUNDLE={module.AU}/worker' in props
        mounts=[p for p in props if p.startswith('BindReadOnlyPaths=')]
        assert mounts==['BindReadOnlyPaths='+(module.BIND if new else f'{module.OLD}:{module.APP}')]


def test_file_inventory_sensitive_to_every_byte(tmp_path,module):
    path=tmp_path/'route-package.json'
    path.write_bytes(b'1')
    before=module.files(tmp_path)
    assert before=={'route-package.json':sha256(b'1').hexdigest()}
    path.write_bytes(b'2')
    assert module.files(tmp_path)!=before
