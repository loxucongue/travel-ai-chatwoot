"""Offline #2454 control & counterfactuals. Pass assembled backend and redacted harness dirs.

Preserve the original 19837 history, optionally change only its last inbound question,
then drive run_agent, decision application, and simulated delivery through controlled
provider outputs. No access to credentials, production sessions or outbound network.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

if not __debug__:
    raise RuntimeError('run with assertions enabled')
base, harness = [Path(x).resolve() for x in sys.argv[1:]]
repo = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(base), str(repo/'releases/ali-1222')]


def audit(event, _):
    if event in ('socket.getaddrinfo', 'socket.connect', 'socket.sendto'):
        raise RuntimeError('no network allowed')


sys.addaudithook(audit)
os.environ.update(APP_PROFILE='evaluation', DATABASE_URL='sqlite://', OUTBOUND_MODE='disabled',
    CHATWOOT_WRITE_ENABLED='false', LIVE_SOP_ENABLED='false', GEMINI_FALLBACK_ENABLED='false',
    DEEPSEEK_API_KEY='offline', DEEPSEEK_MODEL='deepseek-flash', CUSTOMER_IMAGE_VISION_ENABLED='false',
    RECEPTION_ROUTE_UNDERSTANDING_MODEL='deepseek-flash', RECEPTION_ROUTE_UNDERSTANDING_ENABLED='true')
tmp = TemporaryDirectory()
original = Path.cwd()
os.chdir(tmp.name)
import httpx
from app.reception_v3 import runtime as r, service as s, consultation
from app import material_library
from app.models import InboxBinding
from test_intro import _row, _run, _deliver, _assert_quote, ALI

assert not (r.settings.outbound_enabled or r.settings.chatwoot_write_enabled or r.settings.live_sop_enabled)
assert Path(r.__file__).resolve().is_relative_to(base) and Path(s.__file__).resolve().is_relative_to(base)
real = json.loads((harness/'real.json').read_bytes())
src = json.loads((harness/'archive.json').read_bytes())['19837']['x']
assert src['event'] == 'introduction_completed' and src['route_variant'] == ALI
assert src['profile']['party_size'] == 2 and len(src['buffered_questions']) == 2
assert src['messages'][-1]['id'] == src['buffered_questions'][-1]['id']
assert src['messages'][-1]['content'] == '團費'
assets = real['available_materials']


def get(kind, pk):
    assert kind is InboxBinding
    return SimpleNamespace(chatwoot_inbox_id=152413)


def no_assets(db, keys, *a, **k):
    assert not keys, 'unexpected asset'
    return []


db = SimpleNamespace(get=get)
for mod in (s, material_library):
    mod.tenant_for_session = lambda *a: 1
    mod.candidate_materials = lambda *a: deepcopy(assets)
    mod.resolve_materials = no_assets
material_library.catalog_assets = lambda db, tenant: [SimpleNamespace(asset_key=m['key'], available=True,
    file_hash=m['media_hash'], metadata_json=dict(stored_media_id=m['media_id'], live_approved=True,
    review_state='approved')) for m in assets]
s.compile_skills = lambda *a, **k: real['skills']


def tool(month, count=2):
    args = dict(route=ALI, start=f'2027-{month:02d}-01', end=f'2027-{month:02d}-28',
                group_type='shared', party_size=count)
    return dict(content=None, tool_calls=[dict(id=f'fake{month}', type='function', function=dict(
        name='get_departure_quote', arguments=json.dumps(args, ensure_ascii=False)))])


def reply(*messages):
    return dict(content=r.Decision(route_variant=ALI, messages=list(messages)).model_dump_json())


def quote(month=None):
    return reply(dict(script_id=f'price_{month:02d}' if month else 'price_ali_from', is_trip_quote=True))


def run(question, sequence, expected, failure=None):
    x = deepcopy({**{k:v for k,v in real.items() if k != 'runs'}, **src})
    if question:
        x['messages'][-1]['content'] = x['buffered_questions'][-1]['content'] = question
    queue = list(sequence)

    def offline(payload, timeout):
        assert queue, 'missing or unexpected repair request'
        return httpx.Response(200, request=httpx.Request('POST', 'https://offline.invalid'),
            json=dict(choices=[dict(message=queue.pop(0))], usage=dict(prompt_tokens=12, completion_tokens=2)))

    with patch.object(r, '_post_with_deadline', offline), patch.object(
            httpx.Client, 'send', side_effect=AssertionError('network')), patch.object(
            httpx.AsyncClient, 'send', side_effect=AssertionError('network')):
        decision, trace, _ = r.run_agent(deepcopy(x))
        assert not queue, 'bad candidate accepted or repair omitted'
        errors = [v.get('error_code') for v in trace if v.get('error_code')]
        if failure:
            assert len(errors) == 1 and failure in errors[0], errors
        else:
            assert not errors, errors
        assert decision['action'] == 'reply'
        row = _row(x, None)
        start = len(row.messages)
        _run(s, row, x['skills'], decision, db=db, snapshot=x, trace={'logs':trace}, rid=-19837)
        assert _deliver(s, row) > 0
        batch = row.messages[start:]
        assert all(m['status'] == 'simulated_delivered' for m in batch)
        text = '\n'.join(m.get('content', '') for m in batch)
        assert consultation.fare_amounts(text) == expected, text
        if expected:
            assert _assert_quote(s, row) == 1 and text.count('包含：') == text.count('不含：') == 1
        else:
            assert not s.state(row).get('post_quote_pending')
        print('PASS', question or '#2454 actual question', 'repairs', len(errors),
              'simulated', len(batch), 'amounts', sorted(expected))
        return text


try:
    joining = dict(text='您們兩位可以和其他旅客一起拼團，滿4位成團，最多6位～')
    minimum = reply(dict(text='5月這個日期需要4位一起報名，兩位的話可以再看看其他月份。'))
    october = reply(dict(text='10月10日可能下雪封山，您還想選這個日期嗎？', question_topic='departure'))
    assert '24,800起' in run(None, [reply(joining, dict(script_id='price_ali_from', is_trip_quote=True))], {24800})
    assert '7月' in run('7月團費', [tool(7), quote(7)], {26800})
    assert '7月' in run('7月團費', [quote(), tool(7), quote(7)], {26800}, '有明確日期')
    assert '4位' in run('我們兩個，5月團費', [quote(), minimum], set(), '有明確日期')
    assert '4位' in run('我們兩個，5月團費', [tool(5,4), quote(5), minimum], set(), '實際同行人數')
    assert '4位' in run('我們兩個，5月團費', [tool(5), tool(6), quote(6), minimum], set(), '所問日期')
    assert '封山' in run('我們兩個，10月團費', [tool(10), quote(10), october], set(), '說明日期風險')
    assert '全覽' in run('想換成全覽10天，兩位成團嗎？',
        [quote(), reply(dict(text='全覽10天可以兩位一起報名拼團。'))], set(), '其他產品')
finally:
    os.chdir(original)
    tmp.cleanup()
