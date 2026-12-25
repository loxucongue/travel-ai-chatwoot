"""Offline 1.0 regression against the 12/25 Ali worker and a product-only bundle."""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
RUNTIME = 'reception_v3/runtime.py'


ALI = 'tibet_ali_15d'
NOW = '2026-12-23T09:15:00+08:00'


def inventory(root):
    return {p.relative_to(root).as_posix(): sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file() and '__pycache__' not in p.parts}


def prior(path):
    # Called only after validating the entire tree and its pinned release files.
    module = ModuleType('baseline_' + path.stem)
    exec(compile(path.read_bytes(), str(path), 'exec'), module.__dict__)
    return module


def plain_reply(module, x, decision):
    from app.reception_v3 import material_rules
    row = SimpleNamespace(id=-1, generation=1, controls={'route_variant': x['route_variant']},
                          memory={}, messages=deepcopy(x['messages']), virtual_now=NOW)
    with patch.object(module, 'candidate_materials', return_value=[]), \
            patch.object(module, 'tenant_for_session', return_value=1), \
            patch.object(material_rules, 'conversation_labels', return_value=[]):
        return module.parts_for(None, row, x['skills'], deepcopy(decision))


def request(module, x):
    """Capture the real assembled first request without crossing the transport boundary."""
    class Snapshot(BaseException):
        pass

    def capture(payload, timeout):
        raise Snapshot(deepcopy(payload))

    with patch.object(module.settings, 'reception_route_understanding_enabled', False), \
            patch.object(module, '_post_with_deadline', capture):
        try:
            module.run_agent(deepcopy(x))
        except Snapshot as result:
            return result.args[0]
    raise AssertionError('The ordinary request was not assembled')


def verify(source, candidate, bundle):
    if not __debug__ or source == candidate:
        raise RuntimeError('Use distinct app directories with assertions enabled')
    previous, current = inventory(source), inventory(candidate)
    expected = json.loads((HERE / 'manifest.json').read_bytes())
    last = json.loads((HERE.parent / 'ali-1224' / 'manifest.json').read_bytes())
    active = json.loads((HERE.parent / 'ali-1225' / 'manifest.json').read_bytes())
    assert set(expected) == {RUNTIME}
    assert active[RUNTIME] == 'bddfce25b9fa1f3ac5060a922e68330c51e5e8981014cfc3027036eaa384251a'
    for name, digest in {**last, **active}.items():
        assert previous[name] == digest, ('baseline', name)
    assert previous.keys() == current.keys(), previous.keys() ^ current.keys()
    for name, digest in previous.items():
        assert current[name] == expected.get(name, digest), ('candidate', name)
    assert all(current[k] != previous[k] for k in expected)
    print(f'PASS {len(previous)-len(expected)} unchanged app files, {len(expected)} pinned overlays')

    sys.path[:0] = [str(candidate.parent), str(HERE.parent / 'ali-1222')]
    from app.config import settings
    if settings.app_profile != 'evaluation' or settings.outbound_enabled:
        raise RuntimeError('Run offline in evaluation mode')
    from app.reception_v3 import consultation, runtime, service, seasonal_quotes
    from app.reception_v3.skills import SkillRegistry
    from check_knowledge import verify_topics
    from check_preserved import _prices
    for module in (consultation, runtime, service, seasonal_quotes):
        assert Path(module.__file__).resolve().parents[1] == candidate
    old_runtime = prior(source / RUNTIME)
    assert old_runtime.Decision.model_json_schema() == runtime.Decision.model_json_schema()
    old = prior(source / 'reception_v3/consultation.py')
    old_service = prior(source / 'reception_v3/service.py')
    old_service.consultation = old
    old_quote = prior(source / 'reception_v3/seasonal_quotes.py').departure_quote
    departure_quote = seasonal_quotes.departure_quote
    assert len(bundle['routes']) == 10
    registry = SkillRegistry(deepcopy(bundle))
    original = deepcopy(bundle)
    scenarios = quotes = requests = 0
    for route in bundle['routes']:
        skill = registry.route_skill(route)
        assert skill and registry.load(skill)['digest']
        decision = runtime.Decision(route_variant=route, messages=[{'text': '您這次有幾位一起出發呢？'}]).model_dump()
        for event in ('interaction_due', 'silence_due', 'introduction_completed', 'customer_message'):
            for question, topic, action in (
                ('請問幾號可以出發？', 'departure', 'check_departures'),
                ('費用多少呢？', 'price', 'none'),
                ('住宿怎麼安排？', 'accommodation', 'none'),
                ('想知道每天的行程', 'itinerary', 'none'),
            ):
                m = dict(id='customer', content=question, direction='incoming')
                x = dict(event=event, route_variant=route, profile={}, state={}, skills=bundle,
                         messages=[m], buffered_questions=[m] if event == 'customer_message' else [],
                         route_understanding={'has_question': True, 'answer_topics': [topic],
                                              'travel_time': {'task': action}})
                label = (route, event, topic)
                before = deepcopy(x)
                assert old.task(before) == consultation.task(x), label
                assert old.reply_focus(before) == consultation.reply_focus(x), label
                assert old.verified_date_context(before) == consultation.verified_date_context(x), label
                if route != ALI or event != 'customer_message':
                    assert not consultation.answer_scope(x), label
                    assert not consultation.reply_focus(x), label
                if event == 'customer_message':
                    assert old.validation_error(deepcopy(decision), before) == consultation.validation_error(
                        deepcopy(decision), x), label
                    previous_parts = plain_reply(old_service, before, decision)
                    assert previous_parts == plain_reply(service, x, decision), label
                    assert previous_parts == (route, [{'content': decision['messages'][0]['text'],
                                                       'content_type': 'text'}]), label
                    if topic in ('price', 'departure'):
                        case = dict(x, now=NOW, available_materials=[], material_rules=[], website_facts=[],
                                    website_version='test', state={'completed_introductions': [route]})
                        case['route_understanding'] = {**case['route_understanding'], 'intent': 'inquire',
                                                       'selected_route': '', 'discussed_routes': [route]}
                        previous_request = request(old_runtime, case)
                        assert previous_request == request(runtime, case), label
                        requests += 1
                assert x == before, label
                scenarios += 1
        for day, size, group in (
            ('2027-01-28', 2, 'shared'), ('2027-03-20', 3, 'shared'), ('2027-06-10', 1, 'shared'),
            ('2027-07-10', 4, 'private'), ('2027-09-10', 7, 'shared'), ('2027-12-25', 4, 'shared'),
        ):
            args = (bundle, route, day, day, NOW)
            kwargs = dict(party_size=size, group_type=group)
            assert old_quote(*args, **kwargs) == departure_quote(*args, **kwargs), (route, day)
            quotes += 1
    assert bundle == original
    print(f'PASS 10 route loads, {scenarios} unchanged tasks, 40 plain replies and {quotes} quote comparisons')
    print(f'PASS {requests} unchanged ordinary model requests and unchanged decision schema')
    _prices(deepcopy(bundle))
    for day, status in [('2027-01-14', 'ask_document'), ('2027-01-28', 'quoted'),
                        ('2027-12-25', 'unavailable')]:
        answer = departure_quote(bundle, 'tibet_winter_8d', day, day, NOW, party_size=4, group_type='shared')
        assert answer['status'] == status, (day, answer['status'])
    print('PASS 11 Ali and 3 winter price/calendar checks')
    verify_topics(deepcopy(bundle), consultation)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('baseline_app', type=Path)
    parser.add_argument('skills_json', type=Path, help='Plain product configuration only, no conversations')
    parser.add_argument('--candidate-app', type=Path, default=Path('tmp/budget-1225/candidate/backend/app'))
    args = parser.parse_args()
    verify(args.baseline_app.resolve(), args.candidate_app.resolve(), json.loads(args.skills_json.read_bytes()))
