"""No-network transport replay for the 2370 / 2251 provider outage."""
import json
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from app import model_metering as meter, model_transport as t
from app.config import settings


def request(seconds=30):
    return t._post_with_deadline({
        'model': 'deepseek-flash', 'messages': [{'role': 'user', 'content': 'test'}],
        'max_tokens': 50, 'stream': True, 'thinking': {'type': 'disabled'},
    }, seconds)


def complete():
    return httpx.Response(200, json={'choices': [{'message': {'content': 'complete'}, 'finish_reason': 'stop'}]})


def broken():
    return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                          content='data: {"choices":[{"delta":{"content":"discard"}}]}\n\n')


@pytest.fixture
def gateway(monkeypatch):
    t.close_deepseek_transport()
    monkeypatch.delenv('MODEL_TEST_COST_LEDGER', raising=False)
    for name, value in dict(
        deepseek_base_url='https://primary.invalid', deepseek_api_key=secrets.token_hex(8),
        google_gemini_base_url='https://secondary.invalid', gemini_api_key=secrets.token_hex(8),
        gemini_model='qwen-plus', gemini_fallback_enabled=True, model_fallback_provider='bailian',
        model_primary_cooldown_seconds=0, model_fallback_cooldown_seconds=300,
    ).items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(t, '_primary_failures', {})
    monkeypatch.setattr(t, '_fallback_failures', {})
    g = SimpleNamespace(now=1000, log=[], history=[], primary=lambda: httpx.Response(402),
                        fallback=complete)
    token = meter.calls.set(g.log)
    monkeypatch.setattr(t, 'time', SimpleNamespace(monotonic=lambda: g.now))
    original = httpx.AsyncClient

    def handle(req):
        model = json.loads(req.content)['model']
        g.history.append((model, req.extensions['timeout']['read']))
        if req.url.host == 'primary.invalid':
            assert model == 'deepseek-flash'
            return g.primary()
        assert req.url.host == 'secondary.invalid' and model == 'qwen-plus'
        return g.fallback()

    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: original(transport=httpx.MockTransport(handle)))
    try:
        yield g
    finally:
        meter.calls.reset(token)
        t.close_deepseek_transport()


def test_2370_tool_continuation_recovers_without_emitting_partial_content(gateway):
    g = gateway
    request()
    replies = iter([broken, complete])
    g.fallback = lambda: next(replies)()
    result = request()
    assert result.json()['choices'][0]['message']['content'] == 'complete'
    assert [a['fallback_reason'] for a in g.log] == [
        None, 'http_402', 'turn_continuation', 'fallback_unavailable', 'fallback_recovery_probe']
    assert [a['status'] for a in g.log] == ['failed', 'completed', 'failed', 'failed', 'completed']
    assert g.log[2]['error'] == 'ReadError' and g.log[3]['http_status'] == 402
    assert len(g.history) == len(g.log) == len({a['id'] for a in g.log})
    assert t._fallback_ready()
    assert settings.gemini_api_key not in json.dumps(g.log)


def test_2251_recovers_during_global_cooldown_if_previous_retry_failed(gateway):
    g = gateway
    request()
    g.fallback = broken
    with pytest.raises(httpx.ReadError):
        request()
    assert not t._fallback_ready() and len(g.history) == 5
    g.fallback = complete
    g.log.clear()  # next turn
    g.now += 9
    with pytest.raises(httpx.HTTPStatusError):
        request()
    assert len(g.log) == 1 and g.log[0]['http_status'] == 402
    g.now += 11
    assert request().extensions['fallback_reason'] == 'fallback_recovery_probe'
    assert t._fallback_ready() and len(g.log) == 3
    g.log.clear()
    g.primary = complete
    assert request().extensions['model_provider'] == 'deepseek'


def test_probe_preserves_primary_cooldown_and_eventual_recovery(gateway, monkeypatch):
    monkeypatch.setattr(settings, 'model_primary_cooldown_seconds', 60)
    replies = iter([broken, complete, complete])
    gateway.fallback = lambda: next(replies)()
    assert request().extensions['fallback_reason'] == 'fallback_recovery_probe'
    gateway.log.clear()
    assert request().extensions['fallback_reason'] == 'primary_cooldown'
    gateway.log.clear()
    gateway.primary = complete
    gateway.now += 61
    assert request().extensions['model_provider'] == 'deepseek'


@pytest.mark.parametrize('status', [401, 402, 403, 429, 500, 502, 503, 504])
def test_outage_allows_one_additional_backup_attempt(gateway, status):
    gateway.primary = lambda: httpx.Response(status)
    gateway.fallback = broken
    with pytest.raises(httpx.ReadError):
        request()
    assert [r['model'] for r in gateway.log] == ['deepseek-flash', 'qwen-plus', 'qwen-plus']
    assert not t._fallback_ready()


@pytest.mark.parametrize('status', [400, 404, 413, 422])
def test_primary_payload_error_does_not_justify_emergency_probe(gateway, status):
    gateway.primary = lambda: httpx.Response(status)
    gateway.fallback = broken
    with pytest.raises(httpx.ReadError):
        request()
    assert len(gateway.history) == 2


@pytest.mark.parametrize('status', [400, 401, 402, 403, 404, 413, 422, 429, 503])
def test_hard_backup_errors_and_retry_after_keep_full_cooldown(gateway, status):
    gateway.fallback = lambda: httpx.Response(status, headers={'Retry-After': '300'} if status == 503 else {})
    with pytest.raises(httpx.HTTPStatusError):
        request()
    gateway.now += 299
    with pytest.raises(httpx.HTTPStatusError):
        request()
    assert len(gateway.history) == 3
    gateway.now += 2
    gateway.fallback = complete
    assert request().extensions['fallback_reason'] == 'http_402'


def test_invalid_draft_is_not_a_network_probe(gateway):
    gateway.fallback = lambda: httpx.Response(200, json={'choices': []})
    with pytest.raises(httpx.ReadError, match='invalid_model_response_format'):
        request()
    assert len(gateway.history) == 2


def test_backup_server_error_requires_delay_then_one_probe(gateway):
    gateway.fallback = lambda: httpx.Response(503)
    with pytest.raises(httpx.HTTPStatusError):
        request()
    assert len(gateway.history) == 2
    gateway.now += 10
    gateway.fallback = complete
    assert request().extensions['fallback_reason'] == 'fallback_recovery_probe'


def test_failure_probe_stays_within_original_deadline(gateway):
    def outage():
        gateway.now += 3
        return httpx.Response(402)
    def disconnect():
        gateway.now += 5
        return broken()
    gateway.primary, gateway.fallback = outage, disconnect
    with pytest.raises(httpx.ReadError):
        request(12)
    assert [timeout for _, timeout in gateway.history] == [8, 9, 4]
    gateway.now += 15
    gateway.log.clear()
    with pytest.raises(httpx.HTTPStatusError):
        request(3)
    assert len(gateway.log) == 1
    with pytest.raises(TimeoutError):
        request(0)
    assert len(gateway.log) == 1


def test_timer_jitter_on_timeout_does_not_start_an_extra_request(gateway):
    def early_timer():
        gateway.now += .299
        raise TimeoutError('simulated near deadline')
    gateway.fallback = early_timer
    with pytest.raises(TimeoutError):
        request(.3)
    assert len(gateway.log) == 2
    gateway.fallback = complete
    assert request().extensions['fallback_reason'] == 'fallback_recovery_probe'


def test_only_one_probe_in_flight_per_credential(gateway):
    started, release = threading.Event(), threading.Event()
    gateway.fallback = broken
    with pytest.raises(httpx.ReadError):
        request()
    gateway.now += 12

    def blocked_probe():
        started.set()
        assert release.wait(5)
        return complete()

    def thread_request():
        try:
            return request()
        finally:
            t.close_deepseek_transport()

    gateway.fallback = blocked_probe
    with ThreadPoolExecutor(max_workers=5) as pool:
        probe = pool.submit(thread_request)
        try:
            assert started.wait(5)
            others = [pool.submit(thread_request) for _ in range(4)]
            for job in others:
                with pytest.raises(httpx.HTTPStatusError):
                    job.result(timeout=3)
        finally:
            release.set()
        assert probe.result(timeout=3).extensions['fallback_reason'] == 'fallback_recovery_probe'
    assert sum(m == 'qwen-plus' for m, _ in gateway.history) == 3
    assert t._fallback_ready()


def test_disabled_backup_and_different_credentials_do_not_inherit_probe(gateway, monkeypatch):
    gateway.fallback = broken
    with pytest.raises(httpx.ReadError):
        request()
    gateway.now += 20
    gateway.fallback = complete
    monkeypatch.setattr(settings, 'gemini_fallback_enabled', False)
    with pytest.raises(httpx.HTTPStatusError):
        request()
    assert len(gateway.history) == 4
    monkeypatch.setattr(settings, 'gemini_fallback_enabled', True)
    monkeypatch.setattr(settings, 'gemini_api_key', secrets.token_hex(8))
    assert request().extensions['fallback_reason'] == 'http_402'
