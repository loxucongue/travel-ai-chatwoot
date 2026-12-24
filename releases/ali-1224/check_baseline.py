"""Compare an offline bundle against the pinned worker. Run with the candidate on PYTHONPATH."""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
from types import ModuleType

from assemble import BASE, HERE


def prior(path):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != BASE['reception_v3/consultation.py']:
        raise ValueError('Baseline consultation digest mismatch')
    module = ModuleType('baseline_consultation')
    exec(compile(raw, str(path), 'exec'), module.__dict__)
    return module


def verify(source, bundle):
    from app.config import settings
    from app.reception_v3 import consultation, runtime
    from app.reception_v3.skills import SkillRegistry
    from app.reception_v3.seasonal_quotes import departure_quote
    if not __debug__ or settings.app_profile != 'evaluation' or settings.outbound_enabled:
        raise RuntimeError('Run offline with assertions enabled')
    sys.path.insert(0, str(HERE.parent / 'ali-1222'))
    from check_knowledge import verify_topics
    from check_preserved import _prices
    candidate = Path(runtime.__file__).resolve().parents[1]
    expected = json.loads((HERE / 'manifest.json').read_bytes())
    for name, digest in expected.items():
        assert sha256((candidate / name).read_bytes()).hexdigest() == digest, name
    follow = 'reception_v3/interaction_followup.py'
    assert sha256((source / follow).read_bytes()).hexdigest() == BASE[follow]
    assert expected[follow] != BASE[follow]
    old = prior(source / 'reception_v3/consultation.py')
    assert len(bundle['routes']) == 10
    verify_topics(deepcopy(bundle), consultation)
    _prices(deepcopy(bundle))
    registry = SkillRegistry(deepcopy(bundle))
    for route in bundle['routes']:
        skill = registry.route_skill(route)
        assert skill and registry.load(skill)['digest']
        for event in ('interaction_due', 'silence_due', 'introduction_completed', 'customer_message'):
            m = dict(id='customer', content='請問幾號可以出發？', direction='incoming')
            x = dict(event=event, route_variant=route, profile={}, state={}, skills=bundle,
                     messages=[m], buffered_questions=[m] if event == 'customer_message' else [],
                     route_understanding={'has_question': True, 'answer_topics': ['departure'],
                                          'travel_time': {'task': 'check_departures'}})
            assert old.task(deepcopy(x)) == consultation.task(deepcopy(x)), (route, event)
            if route != 'tibet_ali_15d' or event != 'customer_message':
                assert not consultation.reply_focus(x)
    for rel in ('seasonal_quotes.py', 'lead_assist.py', 'post_quote.py',
                'service.py', 'route_understanding.py', 'route_followup.py', 'human_followup.py',
                'material_rules.py', 'worker.py'):
        name = 'reception_v3/' + rel
        assert (source / name).read_bytes() == (candidate / name).read_bytes(), name
    # 22 days away with no document facts must retain the existing document check.
    for day, status in [('2027-01-14', 'ask_document'), ('2027-01-28', 'quoted'),
                        ('2027-12-25', 'unavailable')]:
        answer = departure_quote(bundle, 'tibet_winter_8d', day, day, '2026-12-23T09:15:00+08:00',
                                 party_size=4, group_type='shared')
        assert answer['status'] == status, (day, answer['status'])
    print('PASS 10 route loads, 40 unchanged tasks, 11 Ali and 3 winter price/calendar checks')


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('baseline_app', type=Path)
    p.add_argument('skills_json', type=Path, help='Plain product configuration only, no conversations')
    args = p.parse_args()
    verify(args.baseline_app.resolve(), json.loads(args.skills_json.read_bytes()))
