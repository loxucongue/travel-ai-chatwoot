"""Compare the quote candidate with the stage-1225 worker using only a local product catalog."""
import argparse
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
PREVIOUS = HERE.parent / 'stage-1225'
spec = importlib.util.spec_from_file_location('frozen_stage_checks', PREVIOUS / 'check_baseline.py')
stage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stage)

SERVICE = 'reception_v3/service.py'
RUNTIME = stage.RUNTIME
CONSULTATION = stage.CONSULTATION
NOW = stage.NOW
PIN = '80eb886f61d794f82d8ad8f29b4f5593748166e53ceb3768eb4db7b880b4d1e0'


def check_files(source, candidate):
    if not __debug__ or source == candidate:
        raise RuntimeError('Use distinct app directories with assertions enabled')
    old = stage.inventory(source)
    new = stage.inventory(candidate)
    before = {}
    for name in ('ali-1224', 'ali-1225', 'budget-1225', 'stage-1225'):
        before.update(json.loads((HERE.parent / name / 'manifest.json').read_bytes()))
    assert before[RUNTIME] == PIN and SERVICE in before
    for name, digest in before.items():
        assert old[name] == digest, ('baseline', name)
    changes = json.loads((HERE / 'manifest.json').read_bytes())
    assert set(changes) == {RUNTIME, CONSULTATION, SERVICE}
    assert new == {**old, **changes}
    assert all(old[k] != changes[k] for k in changes)
    print(f'PASS {len(old) - len(changes)} unchanged app files, {len(changes)} pinned overlays')


def load_baseline(source):
    """Bind the previous service's imports to the previous runtime, including lazy imports."""
    old = stage.load_baseline(source)
    with stage.baseline_imports(old):
        old.service = stage.prior(source / SERVICE)
        old.departure_quote = stage.prior(source / 'reception_v3/seasonal_quotes.py').departure_quote
    assert old.service.run_agent is old.run_agent and old.service.consultation is old.consultation
    return old


@contextmanager
def imports(module):
    import app.reception_v3 as package
    from app.reception_v3 import runtime, service
    if module is runtime:
        yield
        return
    name = service.__name__
    with stage.baseline_imports(module), patch.object(package, 'service', module.service):
        sys.modules[name] = module.service
        try:
            yield
        finally:
            sys.modules[name] = service


def verify(source, candidate, bundle):
    check_files(source, candidate)
    sys.path[:0] = [str(candidate.parent), str(HERE.parent / 'ali-1222')]
    from app.config import settings
    from app.reception_v3 import consultation, runtime, interaction_followup, service, seasonal_quotes
    from app.reception_v3.skills import SkillRegistry
    from check_knowledge import verify_topics
    from check_preserved import _prices
    assert settings.app_profile == 'evaluation' and not settings.outbound_enabled
    assert not settings.chatwoot_write_enabled and not settings.live_sop_enabled
    for module in (consultation, runtime, interaction_followup, service, seasonal_quotes):
        assert Path(module.__file__).resolve().parents[1] == candidate
    old = load_baseline(source)
    assert old.Decision.model_json_schema() == runtime.Decision.model_json_schema()
    assert len(bundle['routes']) == 10
    original = deepcopy(bundle)
    registry = SkillRegistry(deepcopy(bundle))
    tasks = replies = requests = direct = 0
    for route in bundle['routes']:
        skill = registry.route_skill(route)
        assert skill and registry.load(skill)['digest']
        decision = runtime.Decision(route_variant=route, messages=[{'text':'您這次有幾位一起出發呢？'}]).model_dump()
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
                         route_understanding={'has_question':True, 'answer_topics':[topic],
                                              'travel_time':{'task':action}})
                label = (route, event, topic)
                before = deepcopy(x)
                assert old.consultation.task(before) == consultation.task(x), label
                assert old.consultation.reply_focus(before) == consultation.reply_focus(x), label
                assert old.consultation.verified_date_context(before) == consultation.verified_date_context(x), label
                assert old.consultation.answer_scope(before) == consultation.answer_scope(x), label
                if event == 'customer_message':
                    assert old.consultation.validation_error(deepcopy(decision), before) == \
                        consultation.validation_error(deepcopy(decision), x), label
                    with imports(old):
                        parts = stage.plain_reply(old.service, before, decision)
                    assert parts == stage.plain_reply(service, x, decision), label
                    assert parts == (route, [{'content':decision['messages'][0]['text'], 'content_type':'text'}]), label
                    replies += 1
                    case = dict(x, now=NOW, available_materials=[], material_rules=[], website_facts=[],
                                website_version='test', state={'completed_introductions':[route]})
                    case['route_understanding'] = {**case['route_understanding'], 'intent':'inquire',
                                                   'selected_route':'', 'discussed_routes':[route]}
                    with imports(old):
                        prior = stage.request(old, case)
                    assert prior == stage.request(runtime, case), label
                    requests += 1
                assert x == before, label
                tasks += 1
        for day, size, group in (
            ('2027-01-28', 2, 'shared'), ('2027-03-20', 3, 'shared'), ('2027-06-10', 1, 'shared'),
            ('2027-07-10', 4, 'private'), ('2027-09-10', 7, 'shared'), ('2027-12-25', 4, 'shared'),
        ):
            args = (bundle, route, day, day, NOW)
            kwargs = dict(party_size=size, group_type=group)
            with imports(old):
                result = old.departure_quote(*args, **kwargs)
            assert result == runtime.departure_quote(*args, **kwargs), (route, day)
            direct += 1
    assert (tasks, replies, requests, direct) == (160, 40, 40, 60)
    print('PASS 10 route loads, 160 tasks, 40 ordinary replies, 40 full requests, 60 direct date/price checks')
    _prices(deepcopy(bundle))
    for day, expected in [('2027-01-14', 'ask_document'), ('2027-01-28', 'quoted'), ('2027-12-25', 'unavailable')]:
        answer = runtime.departure_quote(bundle, 'tibet_winter_8d', day, day, NOW, party_size=4, group_type='shared')
        assert answer['status'] == expected, (day, answer['status'])
    print('PASS 11 Ali and 3 winter price/calendar checks')
    verify_topics(deepcopy(bundle), consultation)
    outcomes = Counter()
    for route in bundle['routes']:
        for month in range(1, 13):
            for size, group in ((2, 'shared'), (4, 'private'), (6, 'shared')):
                label = (route, month, size, group)
                x = stage.monthly_request(bundle, *label)
                travel = x['route_understanding']['travel_time']
                args = (bundle, route, travel['start'], travel['end'], NOW)
                kwargs = dict(party_size=size, group_type=group, traveler_profile=x['profile'])
                with imports(old):
                    result = old.departure_quote(*args, **kwargs)
                    prior = stage.request(old, x)
                checked = runtime.departure_quote(*args, **kwargs)
                assert checked == result, ('catalog evidence', label)
                assert stage.request(runtime, x) == prior, ('first model request including tools and evidence', label)
                outcomes[checked['status']] += 1
    assert bundle == original and sum(outcomes.values()) == 360
    assert outcomes['quoted'] and outcomes['unavailable'] and outcomes['not_seasonal']
    print('PASS 360 identical date/price results and full model inputs across 10 routes:', dict(outcomes))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('baseline_app', type=Path)
    parser.add_argument('skills_json', type=Path, help='Plain product configuration only, no conversations')
    parser.add_argument('--candidate-app', type=Path, default=Path('tmp/quote-1226/candidate/backend/app'))
    args = parser.parse_args()
    os.environ.update(APP_PROFILE='evaluation', DATABASE_URL='sqlite://', OUTBOUND_MODE='disabled',
                      CHATWOOT_WRITE_ENABLED='false', LIVE_SOP_ENABLED='false', RELAY_BASE_URL='', RELAY_API_TOKEN='')
    with patch.object(socket.socket, 'connect', side_effect=AssertionError('unexpected network access')):
        verify(args.baseline_app.resolve(), args.candidate_app.resolve(), json.loads(args.skills_json.read_bytes()))
