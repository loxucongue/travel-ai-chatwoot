"""Metered streaming HTTP transport, without reply policy or verification."""
import asyncio,json,time,threading
import httpx
from copy import deepcopy
from dataclasses import dataclass
from app.config import settings
_model_tls=None
_model_tls_lock=threading.Lock()
_transport=threading.local()
_primary_lock=threading.Lock()
_primary_failures={}
_fallback_failures={}
_PROBE_BACKOFF_SECONDS = 10
_MIN_PROBE_SECONDS = .25  # Ignore timer jitter at the end of an exhausted HTTP budget.


@dataclass
class _FallbackCooldown:
    until: float
    probe_after: float | None
    probing: bool = False


def gemini_endpoint():
    base = settings.google_gemini_base_url.rstrip('/')
    return base + ('/chat/completions' if base.endswith('/v1') else '/v1/chat/completions')


def gemini_available():
    return bool(settings.gemini_fallback_enabled and settings.gemini_api_key
                and settings.google_gemini_base_url and settings.gemini_model)


def _fallback_identity():
    return (settings.model_fallback_provider, gemini_endpoint(), settings.gemini_api_key, settings.gemini_model)


def _fallback_ready():
    with _primary_lock:
        state = _fallback_failures.get(_fallback_identity())
        return gemini_available() and (state is None or not state.probing and state.until <= time.monotonic())


def _can_retry_transport(exc):
    # A rejected credential, rate limit, malformed draft or budget refusal must
    # not result in a second paid request to the same endpoint.
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (408, 500, 502, 503, 504) and 'retry-after' not in exc.response.headers
    if isinstance(exc, httpx.ReadError) and str(exc) == 'invalid_model_response_format':
        return False
    return isinstance(exc, (httpx.NetworkError, httpx.RemoteProtocolError, httpx.TimeoutException, TimeoutError))


def _claim_probe(key, primary_error, deadline):
    # Only a confirmed outage on the primary justifies probing a cooling backup.
    unavailable = (isinstance(primary_error, httpx.HTTPStatusError)
                   and primary_error.response.status_code in (401, 402, 403, 429))
    if not (unavailable or _can_retry_transport(primary_error)):
        return None
    with _primary_lock:
        now = time.monotonic()
        state = _fallback_failures.get(key)
        if (not gemini_available() or key != _fallback_identity() or deadline - now < _MIN_PROBE_SECONDS
                or state is None or state.probing or state.probe_after is None or now < state.probe_after):
            return None
        state.probing = True
        return state


def _attempt_fallback(payload, deadline, identity, key, reason, probe=None):
    try:
        translated = _gemini_payload(payload)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('model_deadline_exceeded')
        response = _metered_attempt(translated, remaining, settings.model_fallback_provider, reason)
    except Exception as exc:
        now = time.monotonic()
        # A broken stream can be retried once immediately. Back off after an
        # unsuccessful probe or explicit server error, shared across all
        # threads in this process. Hard failures retain the full cooldown.
        retry_at = None
        if _can_retry_transport(exc):
            retry_at = now + (_PROBE_BACKOFF_SECONDS if probe or isinstance(exc, httpx.HTTPStatusError) else 0)
        with _primary_lock:
            current = _fallback_failures.get(key)
            if (current is probe or current is None or retry_at is None
                    or not current.probing and current.until <= now):
                _fallback_failures[key] = _FallbackCooldown(now + settings.model_fallback_cooldown_seconds, retry_at)
            _primary_failures.pop(identity, None)
        raise
    with _primary_lock:
        current = _fallback_failures.get(key)
        if current is probe or current is not None and not current.probing and current.until <= time.monotonic():
            _fallback_failures.pop(key, None)
        if probe and current is probe:
            _primary_failures[identity] = time.monotonic() + settings.model_primary_cooldown_seconds
    return response


def _retryable(exc):
    """Classify provider outages for scheduling; switching is not gated by this."""
    return isinstance(exc, (httpx.HTTPError, TimeoutError))


def _gemini_payload(payload):
    # Translate provider-only controls, without changing business messages/tools.
    result = deepcopy(payload)
    result['model'] = settings.gemini_model
    result['temperature'] = settings.gemini_temperature
    thinking = result.pop('thinking', None)
    if settings.model_fallback_provider == 'bailian':
        result['enable_thinking'] = bool(settings.model_fallback_thinking_enabled
                                        and thinking and thinking.get('type') != 'disabled')
        if not result['enable_thinking']:
            result.pop('reasoning_effort', None)
        return result
    if thinking:
        result['reasoning_effort'] = ('none' if thinking.get('type') == 'disabled'
                                      else result.get('reasoning_effort', 'low'))
    for message in result.get('messages', []):
        message.pop('reasoning_content', None)
    return result

def _model_ssl_context():
    """Share immutable trust configuration, never clients or event loops.

    Loading the certificate bundle repeatedly is expensive on Windows. HTTPX's
    public factory preserves its normal certificate and environment settings.
    """
    global _model_tls
    with _model_tls_lock:
        if _model_tls is None:
            _model_tls = httpx.create_ssl_context(verify=True, trust_env=True)
        return _model_tls


class EvaluationCallError(RuntimeError):
    def __init__(self, code: str, logs: list[dict], digest: str):
        super().__init__(code)
        self.code = code
        self.logs = logs
        self.digest = digest


def _post_with_deadline(payload: dict, timeout: float) -> httpx.Response:
    """One shared deadline, separately metered attempts, no partial reply delivery."""
    from app.model_metering import calls
    deadline = time.monotonic() + timeout
    available = _fallback_ready()
    identity = (settings.deepseek_base_url, settings.deepseek_api_key)
    fallback_identity = _fallback_identity()
    records = calls.get() or []
    # Continue on the last successful provider, unless its circuit is open.
    previous = next((r for r in reversed(records) if r['status'] == 'completed'), {})
    sticky = previous.get('provider') == settings.model_fallback_provider
    with _primary_lock:
        cooling = _primary_failures.get(identity, 0) > time.monotonic()
    reason = 'turn_continuation' if sticky else 'primary_cooldown' if cooling else None
    if available and (sticky or cooling):
        try:
            return _attempt_fallback(payload, deadline, identity, fallback_identity, reason)
        except Exception:
            if deadline <= time.monotonic():
                raise
        available = False
        reason = 'fallback_unavailable'
    else:
        reason = None

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('model_deadline_exceeded')
    primary_timeout = min(remaining * 2 / 3, settings.model_primary_probe_seconds) if available else remaining
    try:
        response = _metered_attempt(payload, primary_timeout, 'deepseek', reason)
    except Exception as exc:
        if available and _fallback_ready():
            reason = 'http_' + str(exc.response.status_code) if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
            with _primary_lock:
                _primary_failures[identity] = time.monotonic() + settings.model_primary_cooldown_seconds
            if deadline <= time.monotonic():
                raise
            try:
                return _attempt_fallback(payload, deadline, identity, fallback_identity, reason)
            except Exception:
                probe = _claim_probe(fallback_identity, exc, deadline)
                if probe is None:
                    raise
        else:
            probe = _claim_probe(fallback_identity, exc, deadline)
            if probe is None:
                raise
        return _attempt_fallback(payload, deadline, identity, fallback_identity, 'fallback_recovery_probe', probe)
    with _primary_lock:
        _primary_failures.pop(identity, None)
    return response


@dataclass
class _ResponseShape:
    """Only fixed categories and flags may reach the shared request ledger."""
    wire: str = 'json'
    finish_reason: str = 'missing'
    content: str = 'empty'
    has_tool_calls: bool = False
    has_reasoning_field: bool = False
    has_reasoning: bool = False

    def observe(self, part, finish):
        if finish is not None:
            self.finish_reason = finish if finish in ('stop', 'tool_calls', 'length') else 'other'
        if not isinstance(part, dict):
            return
        self.has_tool_calls |= bool(part.get('tool_calls'))
        self.has_reasoning_field |= 'reasoning_content' in part
        self.has_reasoning |= bool(part.get('reasoning_content'))
        value = part.get('content')
        if value is not None and not isinstance(value, str):
            self.content = 'non_string'
        elif value and self.content not in ('non_string', 'text'):
            self.content = 'text' if value.strip() else 'whitespace'


def _metered_attempt(payload, timeout, provider, fallback_reason=None):
    from app.model_metering import begin_request, end_request
    handle = begin_request(payload, provider=provider, fallback_reason=fallback_reason)
    body = None
    try:
        response = (_post_unmetered(payload, timeout) if provider == 'deepseek' else
                    _post_unmetered(payload, timeout, endpoint=gemini_endpoint(), api_key=settings.gemini_api_key))
        response.extensions['model_provider'] = provider
        response.extensions['fallback_reason'] = fallback_reason
        response.extensions.setdefault('call_timing', {}).update(provider=provider, fallback_reason=fallback_reason)
        shape = response.extensions.pop('_stream_shape', None)
        try:
            body = response.json()
            # Check transport/protocol usability, never business wording or facts.
            message = body['choices'][0]['message']
            finish = body['choices'][0].get('finish_reason')
            if not isinstance(shape, _ResponseShape):
                shape = _ResponseShape()
                shape.observe(message, finish)
            handle[0]['response_shape'] = vars(shape)
            if finish == 'length':
                raise ValueError('model_output_token_limit')
            if finish not in (None, 'stop', 'tool_calls'):
                raise ValueError('incomplete_model_response')
            tools = message.get('tool_calls')
            if tools:
                for tool in tools:
                    fn = tool['function']
                    if not tool.get('id') or not fn.get('name') or not isinstance(json.loads(fn['arguments']), dict):
                        raise ValueError('invalid_model_tool_call')
            elif not isinstance(message.get('content'), str) or not message['content'].strip():
                raise ValueError('empty_model_response')
            # Validate here only when this attempt can switch providers.
            # Otherwise leave content repair to the caller's existing bounded
            # protocol retry; an invalid draft is not a transport failure.
            if (provider == 'deepseek' and _fallback_ready()
                    and (payload.get('response_format') or {}).get('type') == 'json_object'):
                from app.model_gateway import _json_object
                message = body['choices'][0]['message']
                if not message.get('tool_calls'):
                    _json_object(message.get('content') or '')
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            error = httpx.ReadError('invalid_model_response_format', request=response.request)
            # A completed, blank answer can be retried as a formatting problem.
            # Never treat an incomplete stream or a broken tool call as one.
            if (str(exc) == 'empty_model_response' and isinstance(shape, _ResponseShape)
                    and shape.wire in ('json', 'sse_done') and shape.finish_reason == 'stop'
                    and shape.content in ('empty', 'whitespace') and not shape.has_tool_calls):
                error.blank_completion = True
            raise error from exc
        end_request(handle, body)
        return response
    except Exception as exc:
        stream_shape = getattr(exc, '_stream_shape', None)
        if isinstance(stream_shape, _ResponseShape):
            handle[0]['response_shape'] = vars(stream_shape)
        if body is None and hasattr(exc, 'stream_usage'):
            body = {'usage': exc.stream_usage}
        end_request(handle, body if isinstance(body, dict) else None, error=exc)
        raise


def _post_unmetered(payload: dict, timeout: float, *, endpoint=None, api_key=None) -> httpx.Response:
    # Each calling thread owns its loop and connection pool; API threads never share an asyncio client.
    if not hasattr(_transport, "runner"):
        _transport.runner = asyncio.Runner()
    async def send():
        started = time.monotonic()
        timing = {"phase": "connect", "headers_ms": None, "first_token_ms": None}
        url = endpoint or f"{settings.deepseek_base_url.rstrip('/')}/chat/completions"
        key = settings.deepseek_api_key if api_key is None else api_key
        identity = (endpoint or settings.deepseek_base_url, key)
        if getattr(_transport, "identity", None) != identity:
            if getattr(_transport, "client", None) is not None:
                await _transport.client.aclose()
            _transport.client = httpx.AsyncClient(verify=_model_ssl_context(), limits=httpx.Limits(max_connections=2, max_keepalive_connections=1, keepalive_expiry=60))
            _transport.identity = identity
        timing['initialization_ms'] = int((time.monotonic() - started) * 1000)
        stream_shape = None
        try:
            async with asyncio.timeout(max(0, timeout - (time.monotonic() - started))):
                async with _transport.client.stream("POST", url, json=payload,
                            timeout=httpx.Timeout(timeout, connect=min(5, timeout)),
                            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}) as response:
                        response.raise_for_status()
                        timing.update(phase="waiting_for_model", headers_ms=int((time.monotonic() - started) * 1000))
                        if "text/event-stream" not in response.headers.get("content-type", ""):
                            await response.aread()
                            response.extensions["call_timing"] = timing
                            return response
                        stream_shape = _ResponseShape(wire='sse_incomplete')
                        parts, reasoning, usage, finish, done = [], [], {}, None, False
                        tool_calls, model, fingerprint = {}, None, None
                        async for line in response.aiter_lines():
                            if not line.startswith("data:"):
                                continue  # SSE comments/keep-alives are not generated content.
                            data = line[5:].strip()
                            if data == "[DONE]":
                                done = True
                                stream_shape.wire = 'sse_done'
                                break
                            chunk = json.loads(data)
                            model = chunk.get('model') or model
                            fingerprint = chunk.get('system_fingerprint') or fingerprint
                            usage = chunk.get("usage") or usage
                            for choice in chunk.get("choices") or []:
                                delta = choice.get('delta') or {}
                                stream_shape.observe(delta, choice.get('finish_reason'))
                                text = delta.get("content") or ""
                                if delta.get('reasoning_content'):
                                    reasoning.append(delta['reasoning_content'])
                                for piece in delta.get('tool_calls') or []:
                                    index = piece.get('index', 0)
                                    call = tool_calls.setdefault(index, {'id':'', 'type':'function',
                                        'function':{'name':'','arguments':''}})
                                    if piece.get('id'): call['id'] = piece['id']
                                    for field in ('name','arguments'):
                                        call['function'][field] += (piece.get('function') or {}).get(field) or ''
                                if text:
                                    if timing["first_token_ms"] is None:
                                        timing["first_token_ms"] = int((time.monotonic() - started) * 1000)
                                    timing["phase"] = "generating"
                                    parts.append(text)
                                finish = choice.get("finish_reason") or finish
                        timing['finish_reason'] = finish
                        if done and finish == 'length':
                            # The final usage chunk can arrive after the length marker.
                            # Forward only token counts, never a truncated reply.
                            error = ValueError('deepseek_output_token_limit')
                            if isinstance(usage, dict):
                                error.stream_usage = {
                                    key: usage[key] for key in ('prompt_tokens', 'completion_tokens', 'prompt_cache_hit_tokens')
                                    if type(usage.get(key)) is int and usage[key] >= 0
                                }
                            raise error
                        if not done or finish not in {'stop', 'tool_calls'} or (finish == 'tool_calls' and not tool_calls):
                            raise httpx.ReadError("incomplete_model_stream")
                        timing["phase"] = "completed"
                        message = {'content': ''.join(parts)}
                        if reasoning:
                            message['reasoning_content'] = ''.join(reasoning)
                        if tool_calls:
                            if any(not c['id'] or not c['function']['name'] for c in tool_calls.values()):
                                raise httpx.ReadError('incomplete_model_tool_stream')
                            message['tool_calls'] = [tool_calls[i] for i in sorted(tool_calls)]
                        return httpx.Response(200, request=response.request,
                            extensions={"call_timing": timing, "_stream_shape": stream_shape},
                            json={"choices": [{"message": message, "finish_reason": finish}], "usage": usage,
                                  'model':model, 'system_fingerprint':fingerprint})
        except Exception as exc:
            if stream_shape is not None:
                exc._stream_shape = stream_shape
            exc.call_timing = timing
            raise
    return _transport.runner.run(send())


def close_deepseek_transport():
    runner = getattr(_transport, "runner", None)
    if runner is not None:
        if getattr(_transport, "client", None) is not None:
            runner.run(_transport.client.aclose())
        runner.close()
        _transport.__dict__.clear()


def _call_log(attempt: int, started: float, body: dict, status: str, error: str | None) -> dict:
    usage = body.get("usage") if isinstance(body, dict) and isinstance(body.get("usage"), dict) else {}
    return {"attempt": attempt, "duration_ms": int((time.monotonic() - started) * 1000), "input_tokens": usage.get("prompt_tokens"), "output_tokens": usage.get("completion_tokens"), "status": status, "error_code": error, "response_meta": {"model": body.get('model') if isinstance(body, dict) else None, "finish_reason": ((body.get("choices") or [{}])[0].get("finish_reason") if isinstance(body, dict) else None)}}
