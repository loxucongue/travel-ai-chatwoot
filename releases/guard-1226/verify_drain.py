"""Exercise only the release guard with a fake clock. No production imports or I/O."""
import ast
from pathlib import Path
from types import SimpleNamespace


def scenario(hazard):
    clock = SimpleNamespace(now=0.0)
    clock.monotonic = lambda: clock.now
    calls = []
    sequence = iter(['initial', 'initial', 'initial', 'first', 'first', 'second'])
    def advance(seconds):
        clock.now += seconds
    clock.sleep = advance
    def query(sql):
        if 'bi_refresh' in sql:
            stamp = next(sequence)
            clock.stamp = stamp
            return SimpleNamespace(fetchone=lambda:(stamp, 9 if hazard=='stale' and stamp=='first' else 1))
        assert 'automation_runs' in sql or 'outbound_messages' in sql
        return SimpleNamespace(fetchone=lambda: (1,) if hazard in sql and clock.stamp=='first' else None)
    def verify(is_new):
        assert is_new
        calls.append('config')
    def ownership(p):
        assert p==1
        if hazard=='slow' and clock.stamp=='first':
            advance(.3)
        return not (hazard=='lost_lock' and clock.stamp=='first')
    def stop(unit, pid):
        assert unit=='old' and pid==1 and calls==[(1,False),(2, True),'config']
        calls.append(clock.stamp)
    helpers = SimpleNamespace(log=lambda **kv:None, pid=lambda u:1 if u=='old' else 2, temp='standby',
        prop=lambda *a:'running', ownership=ownership, stop=stop,
        backlog=lambda db: hazard=='backlog' and clock.stamp=='first')
    context = dict(time=clock, unit='old', r=helpers, worker=lambda p, new:calls.append((p,new)), check_config=verify)
    source = Path(__file__).with_name('rollout.py')
    matches = [f for f in ast.parse(source.read_bytes()).body if isinstance(f,ast.FunctionDef) and f.name=='drain']
    assert len(matches)==1
    exec(compile(ast.Module(body=matches,type_ignores=[]),str(source),'exec'),context)
    try:
        context['drain'](SimpleNamespace(execute=query),1,2,True)
    except AssertionError:
        if hazard!='lost_lock' or calls!=[(1,False),(2,True),'config'] or clock.stamp!='first':
            raise
    else:
        assert hazard!='lost_lock' and calls[-1]==('first' if hazard=='clear' else 'second')


if __name__=='__main__':
    if not __debug__:
        raise RuntimeError('requires assertions')
    for hazard in ['clear','backlog','automation_runs','outbound_messages','slow','stale','lost_lock']:
        scenario(hazard)
        print('PASS', hazard)
