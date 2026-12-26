"""Offline parity check against the 1.0 month-1226 worker. Product data only."""
import argparse
from collections import Counter
from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('prior_quote_checks', HERE.parent/'quote-1226/check_baseline.py')
quote = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(quote)
stage = quote.stage
PIN = '7622beb43f12ea2042ec39e13e13cb7df7845b73c6bf8a80646a0498a68e19ad'


def check_files(source, candidate):
    if not __debug__ or source == candidate:
        raise RuntimeError('Use distinct app directories with assertions enabled')
    previous = stage.inventory(source)
    current = stage.inventory(candidate)
    expected = {}
    for name in ('ali-1224', 'ali-1225', 'budget-1225', 'stage-1225', 'quote-1226', 'month-1226'):
        expected.update(json.loads((HERE.parent/name/'manifest.json').read_bytes()))
    expected.update({
        'live_reply.py': '0c17f02a983b8de3635a234ca140cc11ffabae268224443d722124bb0fef7cbd',
        'webhook_recovery.py': '8d2076fa6df690de361aa90368a4d332558d0a26d54e06797eb6e8dcfb4b95bf',
        'reception_v3/live.py': 'b400651f42f4ce7a584f2d6bf2180f86b5e02ae163638cfb3eca79c461ad3312',
        'notification_dispatch.py': '5167234dd4f06968747c193485cccc2835df036c52ba48e1f0041f935c52c44b',
    })
    assert expected[stage.RUNTIME] == PIN
    for path, digest in expected.items():
        assert previous[path] == digest, ('prior worker mismatch', path)
    overlay = json.loads((HERE/'manifest.json').read_bytes())
    assert set(overlay) == {quote.SERVICE, stage.RUNTIME, 'notification_dispatch.py',
                            'reception_v3/live.py', 'live_reply.py', 'webhook_recovery.py'}
    assert all(previous[path] != digest for path, digest in overlay.items())
    assert current == {**previous, **overlay}
    print(f'PASS {len(current)-len(overlay)} preserved app files and {len(overlay)} advisor-worker overlays')
    return previous, current


def verify_request(old, runtime, case, prior, label, counts):
    """Ordinary inquiries retain the entire prior request, including Ali."""
    current = stage.request(runtime, case)
    assert current['tools'] == prior['tools'] and current['tool_choice'] == prior['tool_choice'], label
    assert current == prior, label
    counts['identical'] += 1


def verify(source, candidate, bundle):
    baseline, tested = check_files(source, candidate)
    sys.path[:0] = [str(candidate.parent), str(HERE.parent/'ali-1222')]
    from app.config import settings
    from app.reception_v3 import consultation, interaction_followup, runtime, seasonal_quotes, service
    from app.reception_v3.skills import SkillRegistry
    from check_knowledge import verify_topics
    from check_preserved import _prices

    assert settings.app_profile == 'evaluation' and settings.database_url == 'sqlite://'
    assert not (settings.outbound_enabled or settings.live_sop_enabled or settings.chatwoot_write_enabled)
    for module in (consultation, interaction_followup, runtime, seasonal_quotes, service):
        assert Path(module.__file__).resolve().parents[1] == candidate
    old = quote.load_baseline(source)
    assert old.service.interaction_followup is old.interaction_followup
    assert old.Decision.model_json_schema() == runtime.Decision.model_json_schema()
    original = deepcopy(bundle)
    assert len(bundle['routes']) == 10
    registry = SkillRegistry(deepcopy(bundle))
    events = ('interaction_due', 'silence_due', 'introduction_completed', 'customer_message')
    counts = Counter()
    outcomes = Counter()
    requests = Counter()
    for route in bundle['routes']:
        skill = registry.route_skill(route)
        assert skill and registry.load(skill)['digest']
        decision = runtime.Decision(route_variant=route, messages=[{'text':'您這次有幾位一起出發呢？'}]).model_dump()
        for event in events:
            for topic, question in (('price','團費多少？'), ('departure','請問有哪些出發日？'),
                                    ('itinerary','可以介紹景點嗎？'), ('accommodation','住宿怎麼安排？')):
                m = dict(id='ask', content=question, direction='incoming')
                u = dict(intent='inquire', selected_route='', discussed_routes=[route], has_question=True,
                         answer_topics=[topic], travel_time=dict(task='check_departures' if topic=='departure' else 'none'))
                case = dict(event=event, route_variant=route, profile={}, messages=[m], route_understanding=u,
                            buffered_questions=[m] if event=='customer_message' else [], now=stage.NOW,
                            skills=bundle, state={'completed_introductions':[route]}, available_materials=[],
                            material_rules=[], website_facts=[], website_version='offline')
                label = (route, event, topic)
                before = deepcopy(case)
                with quote.imports(old):
                    tasks = [fn(before) for fn in (old.consultation.task, old.consultation.reply_focus,
                             old.consultation.verified_date_context, old.consultation.answer_scope,
                             old.interaction_followup.task)]
                    if event == 'customer_message':
                        verdict = old.consultation.validation_error(deepcopy(decision), before)
                        parts = stage.plain_reply(old.service, before, decision)
                        prior = stage.request(old, case)
                assert tasks == [fn(case) for fn in (consultation.task, consultation.reply_focus,
                                 consultation.verified_date_context, consultation.answer_scope, interaction_followup.task)], label
                counts['tasks'] += 1
                if event == 'customer_message':
                    assert verdict == consultation.validation_error(deepcopy(decision), case), label
                    assert parts == stage.plain_reply(service, case, decision), label
                    assert parts == (route, [{'content':decision['messages'][0]['text'], 'content_type':'text'}]), label
                    verify_request(old, runtime, case, prior, label, requests)
                    counts['ordinary_replies_and_requests'] += 1
                assert before == case, label
        for day, size, group in (('2027-01-28',2,'shared'), ('2027-03-20',3,'shared'), ('2027-06-10',1,'shared'),
                                 ('2027-07-10',4,'private'), ('2027-09-10',7,'shared'), ('2027-12-25',4,'shared')):
            args = (bundle, route, day, day, stage.NOW)
            with quote.imports(old):
                previous = old.departure_quote(*args, party_size=size, group_type=group)
            assert previous == runtime.departure_quote(*args, party_size=size, group_type=group), (route, day)
            counts['specific_dates'] += 1
        for month in range(1,13):
            for size, group in ((2,'shared'),(4,'private'),(6,'shared')):
                label = (route, month, size, group)
                case = stage.monthly_request(bundle, *label)
                when = case['route_understanding']['travel_time']
                args = (bundle, route, when['start'], when['end'], stage.NOW)
                kwargs = dict(party_size=size, group_type=group, traveler_profile=case['profile'])
                with quote.imports(old):
                    prior = stage.request(old, case)
                    result = old.departure_quote(*args, **kwargs)
                assert runtime.departure_quote(*args, **kwargs) == result, ('monthly price', label)
                verify_request(old, runtime, case, prior, label, requests)
                outcomes[result['status']] += 1
    assert bundle == original
    assert counts == dict(tasks=160, ordinary_replies_and_requests=40, specific_dates=60)
    assert sum(outcomes.values()) == 360 and all(outcomes[k] for k in ('quoted', 'unavailable', 'not_seasonal'))
    print('PASS 10 routes', dict(counts))
    assert requests == dict(identical=400)
    print('PASS 360 unchanged catalog results', dict(outcomes))
    print('PASS 400 first requests and tools', dict(requests))
    _prices(deepcopy(bundle))
    for day, required in [('2027-01-14','ask_document'), ('2027-01-28','quoted'), ('2027-12-25','unavailable')]:
        actual = runtime.departure_quote(bundle, 'tibet_winter_8d', day, day, stage.NOW,
                                         party_size=4, group_type='shared')
        assert actual['status'] == required
    print('PASS 11 Ali and 3 winter price/calendar checks')
    verify_topics(deepcopy(bundle), consultation)
    assert baseline == stage.inventory(source) and tested == stage.inventory(candidate)
    assert tested == {**baseline, **json.loads((HERE/'manifest.json').read_bytes())}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('baseline_app', type=Path)
    parser.add_argument('skills_json', type=Path, help='plain route configuration, no conversations')
    parser.add_argument('--candidate-app', type=Path, default=Path('tmp/advisor-1226/candidate/backend/app'))
    args = parser.parse_args()
    os.environ.update(APP_PROFILE='evaluation', DATABASE_URL='sqlite://', OUTBOUND_MODE='disabled',
                      CHATWOOT_WRITE_ENABLED='false', LIVE_SOP_ENABLED='false', RELAY_BASE_URL='', RELAY_API_TOKEN='')
    with patch.object(socket.socket, 'connect', side_effect=AssertionError('offline only')):
        verify(args.baseline_app.resolve(), args.candidate_app.resolve(), json.loads(args.skills_json.read_bytes()))
