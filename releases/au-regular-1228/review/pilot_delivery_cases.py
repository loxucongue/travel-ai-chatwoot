"""Timing, revalidation and shutdown on the shared AU scheduler only."""
import threading
import time
from concurrent.futures import Future

import pytest
from sqlalchemy import select

from app.models import OutboundMessage
from app.automation_models import AutomationRun
from app.reception_pilot import service, worker
from test_combined import lane, incoming
from test_pilot_timing import clock, page, _start, _answer


def test_next_clean_turn_is_fast_but_a_second_input_rearms(lane, clock, page, monkeypatch):
    _start(lane)
    calls = _answer(monkeypatch, 'Yes, you can join on your own.')
    row = incoming(lane, text='Can I come alone?')
    clock(1)
    worker.model_turn(row.id, 'live')
    worker.delivery_turn(row.id, 'live')
    lane.expire_all()
    assert len(calls) == 1 and page.create_text_message.call_count == 1
    second = clock(12)
    row = incoming(lane, 102, text='How long is it?')
    assert service.state(row)['model_not_before'] == service.later(second, 1)
    clock(0.6)
    incoming(lane, 103, text='And for two people?')
    assert service.state(row)['model_not_before'] == service.later(clock(), 2)
    clock(0.41)
    worker.model_turn(row.id, 'live')
    assert len(calls) == 1
    clock(1.59)
    worker.model_turn(row.id, 'live')
    assert calls[-1] == ['cw-102', 'cw-103']


def test_due_model_and_delivery_do_not_wait_for_the_next_relay_scan(lane, clock, page, monkeypatch):
    _start(lane)
    row = incoming(lane, text='Can I join on my own?')
    lane.commit()
    calls = _answer(monkeypatch, 'Yes, you can join on your own.')
    reached = threading.Event()
    old = worker.delivery_turn

    def sent(*args):
        result = old(*args)
        reached.set()
        return result

    monkeypatch.setattr(worker, 'delivery_turn', sent)
    pool = worker.Scheduler('live', concurrency=2, wake_on_due=True)
    try:
        clock(0.78)
        start = time.monotonic()
        pool.tick()
        assert not calls and not pool.model_jobs
        clock(0.22)
        # No second tick. The outer relay may be waiting on another channel.
        assert reached.wait(8)
        elapsed = time.monotonic() - start
        assert elapsed >= .18
        for _ in range(4):
            pool.tick()
    finally:
        pool.close()
    lane.expire_all()
    assert calls == [['cw-101']] and page.create_text_message.call_count == 1
    assert len(lane.scalars(select(OutboundMessage)).all()) == 1
    assert lane.scalars(select(AutomationRun.status)).all() == ['completed']
    assert not pool._alarms and not pool._thread.is_alive()
    print('synthetic_due_to_fake_post_ms', round((elapsed - .22) * 1000, 2))


def test_wakeup_rechecks_generation_after_extension(lane, clock, page, monkeypatch):
    _start(lane)
    calls = _answer(monkeypatch, 'Thanks.')
    row = incoming(lane)
    pool = worker.Scheduler('live', concurrency=2, wake_on_due=True)
    seen = threading.Event()
    scan = pool._scan

    def traced(key=None, job=None):
        scan(key, job)
        if key == row.id:
            seen.set()

    monkeypatch.setattr(pool, '_scan', traced)
    try:
        clock(.78)
        pool.tick()
        with pool._condition:
            clock(.04)
            incoming(lane, 102)
            lane.commit()
            clock(.18)
        assert seen.wait(4)
        assert not calls
        assert (row.id, 'model') in pool._alarms
    finally:
        pool.close()
    assert not calls and not pool._alarms and not pool._thread.is_alive()
    page.create_text_message.assert_not_called()


@pytest.mark.parametrize('mode', ['review', 'dedicated', 'incumbent', 'limited'])
def test_other_lanes_have_no_fast_wakes(lane, clock, page, mode):
    if mode == 'limited':
        from test_pilot_coexist import _begin
        _begin(lane, continuous=False)
    elif mode != 'incumbent':
        _start(lane, shared=mode != 'dedicated', mode='review' if mode == 'review' else 'automatic')
    incoming(lane)
    pool = worker.Scheduler('live', concurrency=2, wake_on_due=True)
    try:
        pool.tick()
        assert not pool._alarms and not pool._thread
    finally:
        pool.close()
    page.create_text_message.assert_not_called()


def test_failed_and_closed_jobs_do_not_requeue():
    pool = worker.Scheduler('live', concurrency=2, wake_on_due=True)
    future = Future()
    future.set_exception(RuntimeError('test'))
    pool._completed(1, 'model', future)
    assert not pool._alarms
    pool.close()
    done = Future()
    done.set_result(None)
    pool._completed(1, 'model', done)
    assert not pool._alarms and not pool._thread
