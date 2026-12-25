"""Exercise 1.0 request compaction before model transport. Synthetic traffic only."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import sys

import httpx
import pytest


ROOT = Path(__file__).resolve().parents[2]
BACKEND = Path(os.environ.get('ALI_TEST_BACKEND', ROOT / 'tmp/budget-1225/candidate/backend'))
sys.path.insert(0, str(BACKEND.resolve()))
os.environ.update(APP_PROFILE='evaluation', DATABASE_URL='sqlite://', OUTBOUND_MODE='disabled',
                  CHATWOOT_WRITE_ENABLED='false', LIVE_SOP_ENABLED='false', RELAY_BASE_URL='', RELAY_API_TOKEN='')

from app.reception_v3 import customer_images, party_quotes, runtime


ROUTE = 'tibet_overview_10d'
PHOTO = {'type':'image_url', 'image_url':{'url':'data:image/png;base64,' + 'AA==' * 256}}
QUESTION = '請核對林芝拉薩珠峰十天的六月出發日。'
ANSWER = '這條線六月有公布團期，實際名額還需確認。'


def encode(data):
    return json.dumps(data, ensure_ascii=False)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    assert Path(runtime.__file__).resolve().is_relative_to(BACKEND.resolve())
    def forbidden(*args, **kwargs):
        pytest.fail('Unexpected network access during budget test')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(httpx.Client, 'send', forbidden)
    monkeypatch.setattr(runtime.settings, 'reception_route_understanding_enabled', False)


def tool_call():
    args = dict(route=ROUTE, start='2027-06-01', end='2027-06-30', party_size=2, group_type='shared')
    return dict(id='quote-june', type='function',
                function={'name':'get_departure_quote', 'arguments':encode(args)})


def sample():
    prices = {ROUTE:{'amount':18800, 'scope':'2 位，雙人一室', 'currency':'CNY'}}
    skills = [dict(name='route', content='六月  十日團\n住宿與用車', flags=[True, False, None])]
    task = dict(profile={'group_type':'shared'}, conversation_focus={'current':[QUESTION]},
                pricing_evidence={**prices, 'other':{'amount':9000}}, route_variant=ROUTE)
    review = dict(kind='delivery_review', instruction='核對月份', **task)
    messages = [
        dict(role='system', content='團費 ' + encode(prices) + '\n資料 ' + encode(skills)),
        dict(role='user', content=encode(review)),
        dict(role='assistant', content='好的，先看十天團。'),
        dict(role='user', content=[dict(type='text',text=QUESTION), PHOTO]),
        dict(role='user', content=encode(task)),
        dict(role='user', content=encode(review)),
        dict(role='assistant', content=None, reasoning_content='test', tool_calls=[tool_call()]),
        dict(role='tool', tool_call_id='quote-june', content=encode(prices)),
        dict(role='assistant', content='{"draft": "待修正"}'),
        dict(role='user', content='修正引用，保留其他回答。'),
    ]
    return messages, 5, task, skills, [ROUTE]


def test_count_only_omits_image_payload_and_keeps_unicode_and_tool_data():
    messages = sample()[0]
    messages.append(dict(role='user', content=[PHOTO, {'type':'text','text':'台灣😀'}, PHOTO]))
    expected = deepcopy(messages)
    expected[3]['content'] = expected[3]['content'][:1]
    expected[-1]['content'] = expected[-1]['content'][1:2]
    text, size = runtime._count_request(messages)
    assert text == expected
    assert size == len(encode(expected)) < len(encode(messages))
    assert messages[3]['content'][-1] == PHOTO and len(messages[-1]['content']) == 3


@pytest.mark.parametrize('room', [0, 1, 500])
def test_within_limit_does_not_rewrite_any_message(room):
    args = sample()
    before = deepcopy(args)
    text, size = runtime._count_request(args[0])
    assert runtime._fit_request(*args, size + room) == (before[0], text, size, {})
    assert args == before


def test_compacts_only_known_duplicates_while_retaining_tool_order_and_originals():
    args = sample()
    backup = deepcopy(args)
    original, count, task, skills, _ = args
    size = runtime._count_request(original)[1]
    packed, text, length, meta = runtime._fit_request(*args, size - 1)
    assert meta['original_characters'] == size and meta['recovered'] and length < size
    assert set(meta['recovery_steps']) == {'pack_task','reuse_profile','reuse_conversation_focus',
                                           'reuse_pricing_evidence','reuse_group_prices','pack_loaded_skills'}
    assert len(packed) == len(original) and packed[1:count-1] == original[1:count-1]
    assert packed[count+1:] == original[count+1:]
    assert json.loads(packed[count-1]['content']) == task
    assert json.loads(packed[0]['content'].split('\n資料 ')[1]) == skills
    review = json.loads(packed[count]['content'])
    keys = review.pop('use_task_fields')
    assert not set(keys).intersection(review)
    assert {**review, **{k:task[k] for k in keys}} == json.loads(original[count]['content'])
    assert (text, length) == runtime._count_request(packed) and args == backup
    assert runtime._fit_request(*args, length)[3]['recovered']
    failed, _, minimum, failure = runtime._fit_request(*args, length - 1)
    assert minimum == length and not failure['recovered'] and failed == packed
    assert args == backup


@pytest.mark.parametrize('key,different', [
    ('profile', {'group_type':'private'}), ('conversation_focus', {'current':['改成七月']}),
    ('pricing_evidence', {ROUTE:{'amount':18801, 'scope':'4 位，雙人一室', 'currency':'CNY'}})])
def test_review_preserves_different_prices_profiles_and_focus(key, different):
    messages, count, current, skills, routes = sample()
    review = json.loads(messages[count]['content'])
    review[key] = different
    messages[count]['content'] = encode(review)
    out, _, _, details = runtime._fit_request(messages, count, current, skills, routes, 10)
    after = json.loads(out[count]['content'])
    assert after[key] == different and key not in after.get('use_task_fields', [])
    assert json.loads(out[count - 1]['content'])[key] == current[key]
    assert 'reuse_' + key not in details['recovery_steps']


@pytest.mark.parametrize('mode', ['different', 'duplicate', 'no_canonical_task'])
def test_ambiguous_system_evidence_never_replaced(mode):
    args = sample()
    messages, count = args[:2]
    if mode == 'different':
        messages[0]['content'] = messages[0]['content'].replace('18800', '19500').replace('十日團', '八日團')
    elif mode == 'duplicate':
        messages[0]['content'] *= 2
    else:
        messages[count-1]['content'] = '額外的自由文字，不能改寫。'
    backup = deepcopy(messages)
    out, _, _, details = runtime._fit_request(*args, 1)
    assert out[0] == backup[0] and not details['recovered']
    if mode == 'no_canonical_task':
        assert out == backup and not details['recovery_steps']


@pytest.mark.parametrize('content', ['請依照前一則說明回覆。', '{', [PHOTO], None,
                                     encode({'kind':'other','pricing_evidence':{}})])
def test_adjacent_non_review_payload_cannot_break_recovery(content):
    args = sample()
    messages, count = args[:2]
    messages[count] = {'role':'user', 'content':content}
    out, _, _, _ = runtime._fit_request(*args, 1)
    assert out[count] == {'role':'user', 'content':content}


def turn():
    path = ROOT / 'tmp/dialogue-1223/skills-only.json'
    skills = (json.loads(path.read_bytes()) if path.exists()
              else json.loads((ROOT / 'tmp/ali-1225/scenes.json').read_bytes())['19273']['skills'])
    latest = dict(id='image', direction='incoming', content=QUESTION, content_type='image',
                  attachments=[dict(file_type='image')])
    return dict(event='customer_message', now='2026-12-25T12:00:00+08:00', route_variant=ROUTE,
                skills=skills, profile={}, state={'completed_introductions':[ROUTE]},
                messages=[dict(id='old', direction='incoming', content='我想看看珠峰十天'),
                          dict(id='reply', direction='outgoing', status='read', content='前面給您的是全程路線圖。'),
                          latest], buffered_questions=[latest], available_materials=[], material_rules=[],
                website_facts=[], website_version='synthetic',
                route_understanding=dict(intent='inquire', has_question=True, selected_route='',
                                         discussed_routes=[ROUTE], answer_topics=['departure'],
                                         travel_time=dict(task='check_departures', start='', end='')))


def fingerprint(payloads):
    digests = [sha256(json.dumps(p, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
               for p in payloads]
    return sha256('|'.join(digests).encode()).hexdigest()


@pytest.fixture
def transport(monkeypatch):
    sent = []
    monkeypatch.setattr(customer_images, 'read_customer_media', lambda ctx: ({'image':[PHOTO]}, {}))

    def model(payload, timeout):
        assert len(sent) < 2
        sent.append(deepcopy(payload))
        msg = (dict(content=None, tool_calls=[tool_call()]) if len(sent) == 1
               else dict(content=encode(dict(messages=[dict(text=ANSWER)]))))
        return httpx.Response(200, request=httpx.Request('POST','https://offline.invalid'),
                              json={'choices':[{'message':msg}], 'usage':{'prompt_tokens':10,'completion_tokens':5}})
    monkeypatch.setattr(runtime, '_post_with_deadline', model)
    return sent


def execute(monkeypatch, transport, limit):
    transport.clear()
    monkeypatch.setattr(runtime.settings, 'deepseek_max_input_characters', limit)
    decision, logs, digest = runtime.run_agent(turn())
    assert decision['messages'][0]['text'] == ANSWER
    check = decision['profile']['_departure_check']
    assert check['route'] == ROUTE and check['result']['status'] == 'quoted'
    budgets = [log for log in logs if log['node'] == 'context_budget']
    assert len(budgets) == len(transport) == 2 and digest == fingerprint(transport)
    for record, payload in zip(budgets, transport):
        text, size = runtime._count_request(payload['messages'])
        assert size == record['input_characters'] <= limit
        assert record['message_characters'] == [len(encode(m)) for m in text]
        assert any(isinstance(m['content'], list) and PHOTO in m['content'] for m in payload['messages'])
    tool, = [m for m in transport[1]['messages'] if m['role'] == 'tool']
    assert tool['tool_call_id'] == 'quote-june' and json.loads(tool['content']) == check['result']
    return budgets, digest


def test_run_agent_recovers_before_transport_and_hashes_the_actual_packed_payload(monkeypatch, transport):
    normal, original = execute(monkeypatch, transport, 1_000_000)
    before = deepcopy(transport)
    limit = min(log['input_characters'] for log in normal) - 1
    packed, recovered = execute(monkeypatch, transport, limit)
    assert recovered != original
    def conversation(payload):
        return [m for m in payload['messages'] if m['role'] in ('assistant', 'user', 'tool')]
    for index, record in enumerate(packed):
        assert record['recovered'] and record['original_characters'] == normal[index]['input_characters']
        assert 'pack_task' in record['recovery_steps']
        source, history = conversation(before[index]), conversation(transport[index])
        assert history[:3] == source[:3]
        assert json.loads(history[3]['content']) == json.loads(source[3]['content'])
        assert history[5:] == source[5:]


def audit_hashes(monkeypatch):
    attempted = []
    original_hash = runtime._request_hash
    def audit(payload):
        attempted.append(deepcopy(payload))
        return original_hash(payload)
    monkeypatch.setattr(runtime, '_request_hash', audit)
    return attempted


def test_run_agent_still_oversized_never_calls_transport(monkeypatch, transport):
    monkeypatch.setattr(runtime.settings, 'deepseek_max_input_characters', 100)
    attempted = audit_hashes(monkeypatch)
    with pytest.raises(runtime.EvaluationCallError) as failure:
        runtime.run_agent(turn())
    error = failure.value
    assert not transport and error.code == 'v3_context_too_large'
    budget, = [log for log in error.logs if log['node'] == 'context_budget']
    assert not budget['recovered'] and budget['original_characters'] > budget['input_characters'] > 100
    assert len(attempted) == 1 and error.digest == fingerprint(attempted)
    assert budget['input_characters'] == runtime._count_request(attempted[0]['messages'])[1]


def test_run_agent_tool_result_exceeds_remaining_capacity(monkeypatch, transport):
    baseline, _ = execute(monkeypatch, transport, 1_000_000)
    packed, _ = execute(monkeypatch, transport, min(b['input_characters'] for b in baseline) - 1)
    limit = packed[0]['input_characters']
    assert packed[1]['input_characters'] > limit
    transport.clear()
    monkeypatch.setattr(runtime.settings, 'deepseek_max_input_characters', limit)
    attempted = audit_hashes(monkeypatch)
    with pytest.raises(runtime.EvaluationCallError) as failure:
        runtime.run_agent(turn())
    error = failure.value
    assert error.code == 'v3_context_too_large'
    assert len(attempted) == 2 and transport == attempted[:1] and fingerprint(attempted) == error.digest
    first, second = [log for log in error.logs if log['node'] == 'context_budget']
    assert first['recovered'] and first['input_characters'] == limit
    assert not second['recovered'] and second['input_characters'] > limit
    result, = [m for m in attempted[1]['messages'] if m['role'] == 'tool']
    assert result['tool_call_id'] == 'quote-june' and json.loads(result['content'])['status'] == 'quoted'


def test_large_price_review_preserves_full_canonical_data(monkeypatch, transport):
    original_pricing = party_quotes.pricing_evidence
    distinct = {'periods':[{'month':n, 'amount':20000+n, 'note':'不同月份的條件' * 250} for n in range(1,13)]}
    def expanded(skills):
        return {**original_pricing(skills), 'fixture_only':distinct}
    monkeypatch.setattr(party_quotes, 'pricing_evidence', expanded)
    budgets, _ = execute(monkeypatch, transport, 1_000_000)
    for budget, payload in zip(budgets, transport):
        assert budget['reused_pricing']
        records = [json.loads(m['content']) for m in payload['messages'] if m['role'] == 'user'
                   and isinstance(m['content'], str) and m['content'].startswith('{')]
        task = next(m for m in records if 'consultation' in m)
        review = next(m for m in records if m.get('kind') == 'delivery_review')
        assert task['pricing_evidence']['fixture_only'] == distinct
        assert review['pricing_evidence_ref'] and 'pricing_evidence' not in review
