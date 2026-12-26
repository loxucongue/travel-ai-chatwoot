"""Drive the actual worker loop without any transport or persistent state."""
import signal
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import Mock
from concurrent.futures import Future
import pytest
from app import live_reply_worker as worker


@pytest.mark.parametrize('stop_at', ['slow_refresh', 'later_refresh', 'incoming'])
def test_report_resubmission_and_handoff(monkeypatch,stop_at):
    events = []
    now = [0]
    orig = signal.getsignal(signal.SIGINT)
    def interrupt():
        handler = signal.getsignal(signal.SIGINT)
        assert handler != orig
        handler(signal.SIGINT,None)
    class Pool:
        def __init__(self, max_workers, thread_name_prefix):
            self.tag=thread_name_prefix
        def __enter__(self):
            return self
        def __exit__(self,*exc):
            events.append(self.tag+' drained')
        def submit(self,fn,*args):
            fut=Future()
            if self.tag=='reporting':
                events.append(('report',now[0]))
            fut.set_result(None)
            return fut
    def advance(seconds):
        assert seconds==0.5
        now[0]={0:640,640:641,641:699,699:700,700:701}[now[0]]
        if now[0]==(641 if stop_at=='slow_refresh' else 701):
            interrupt()
    def mirror(*args):
        events.append('inbound')
        interrupt()
    lock=NS(closed=False,close=lambda:events.append('release'))
    scheduler=NS(tick=lambda:events.append('tick'),close=lambda:events.append('scheduler drained'))
    db=Mock()
    db.scalars.return_value.all.return_value=[1,2,3] if stop_at=='incoming' else []
    for name,value in dict(ThreadPoolExecutor=Pool,SessionLocal=lambda:nullcontext(db),
            settings=NS(relay_enabled=False,log_level='INFO',live_reply_concurrency=1),
            time=NS(monotonic=lambda:now[0],sleep=advance),acquire_lock=lambda:lock,
            heartbeat=lambda *_: None,assert_worker_ready=lambda *_:None,mirror_event=mirror,
            Scheduler=lambda *_:scheduler).items():
        monkeypatch.setattr(worker,name,value)
    worker.run()
    assert signal.getsignal(signal.SIGINT)==orig
    assert events[-2:]==['scheduler drained','release']
    assert [e for e in events if isinstance(e,tuple)]=={
        'slow_refresh':[('report',0)],'later_refresh':[('report',0),('report',700)],'incoming':[]
    }[stop_at]
    assert events.count('inbound')==int(stop_at=='incoming')
    assert 'reporting drained' in events and 'maintenance drained' in events
    if stop_at=='incoming':
        assert 'tick' not in events
