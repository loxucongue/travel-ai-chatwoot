"""Build a single read-only 1.0 overlay against the reviewed 12/25 production runtime."""
from pathlib import Path
import hashlib
import inspect
import json
import sys


HERE = Path(__file__).resolve().parent
RUNTIME = 'reception_v3/runtime.py'
BASE = 'bddfce25b9fa1f3ac5060a922e68330c51e5e8981014cfc3027036eaa384251a'


def _broad_check(check):
    """A rolling quarter (up to 93 days) and narrower queries keep their normal path."""
    from datetime import date
    try:
        return (date.fromisoformat(check['end']) - date.fromisoformat(check['start'])).days >= 93
    except (KeyError, TypeError, ValueError):
        return False


def _quote_scope(context):
    """Distinguish an actual calendar task from an automatic completion or a factual answer."""
    import re
    u = context.get('route_understanding') or {}
    when = u.get('travel_time') or {}
    if (when.get('start') or when.get('quote_party_sizes') or when.get('available_days')
            or when.get('task', 'none') not in ('none', '')
            or set(u.get('answer_topics') or []) & {'price', 'departure', 'availability', 'quote'}):
        return True
    incoming = [m for m in context.get('messages', [])
                if m.get('direction') == 'incoming' and not m.get('private')]
    buffered = [m for m in context.get('buffered_questions') or [] if isinstance(m, dict)
                and not m.get('private') and m.get('direction', 'incoming') == 'incoming']
    latest = buffered or incoming[-1:]
    size_answer = False
    for m in latest:
        if m.get('id') in context.get('product_title_message_ids', []):
            continue
        text = m.get('content') or ''
        # Advertised group capacity is not a date such as April 6.
        text = re.sub(r'\d+\s*[-–~～]\s*\d+\s*[人位]', '', text)
        size_answer |= bool(re.search(r'(?:\d+|[一二三四五六七八九十兩两]+)\s*(?:個|个)?[人位]|[拼包獨独][團团]', text)
                            or re.fullmatch(r'\s*\d{1,2}\s*', text))
        if (mentions_departure_time(text) or re.search(
                r'[價价費费錢钱]|[團团]期|出[團团發发]|日期|[幾几]號|20\d{2}|全年|明年|'
                r'price|cost|how much|depart|availability|when|報名|报价', text, re.I)):
            return True
    if context.get('event') == 'introduction_completed' and not buffered:
        return False
    if context.get('event') == 'customer_message' and u:
        if not u.get('has_question') and u.get('intent') in ('other', 'acknowledge', 'decline', 'select'):
            # A party-size answer may be completing an open quotation.
            return size_answer or when.get('group_type') in ('shared', 'private')
        if set(u.get('answer_topics') or []) and set(u['answer_topics']) <= {
                'hotel', 'meals', 'contact', 'documents', 'permit'}:
            return False
    # An ambiguous or degraded interpretation is not a reason to deny a real query.
    return True


def _calendar_view(context, requested):
    """Filter stale tool state for this request only. Do not rewrite customer history."""
    import re
    profile = context.get('profile') or {}
    large = [k for k in ('_departure_check', '_offered_departure_check')
             if _broad_check(profile.get(k) or {})]
    if not large:
        return context
    # A previously calculated span by itself is not a customer preference.
    history = [m for m in context.get('messages', []) if m.get('direction') == 'incoming'
               and not m.get('private') and m.get('id') not in context.get('product_title_message_ids', [])]
    has_dates = any(profile.get(k) for k in ('departure_window', 'departure_date_start', 'holiday_window'))
    if requested and (has_dates or not history or any(
            re.search(r'20\d{2}|全[年季]|明年|今年|整年|每[個个]?月|[幾几]月|[團团]期|'
                      r'哪[些幾几]?[個个]?月|[價价費费錢钱]|price|depart|calendar|all year', m.get('content') or '', re.I)
            or mentions_departure_time(re.sub(r'\d+\s*[-–~～]\s*\d+\s*[人位]', '', m.get('content') or ''))
            for m in history)):
        return context
    return {**context, 'profile': {k: v for k, v in profile.items() if k not in large}}


def _count_request(messages):
    text_only = [{**m, 'content': [p for p in m['content'] if p.get('type') != 'image_url']}
                 if isinstance(m.get('content'), list) else m for m in messages]
    return text_only, len(json.dumps(text_only, ensure_ascii=False))


def _fit_request(messages, task_count, current, preloaded, priced_routes, limit):
    """One preflight recovery. Keep the canonical task, all dialogue, media and tool results."""
    text_only, size = _count_request(messages)
    if size <= limit:
        return messages, text_only, size, {}
    result = list(messages)
    task = task_count - 1
    steps = []
    def compact(data):
        return json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    # Only program-owned slots, never a customer's JSON or a tool/assistant pair.
    if result[task]['content'] == json.dumps(current, ensure_ascii=False):
        result[task] = {**result[task], 'content': compact(current)}
        steps.append('pack_task')
        if len(result) > task_count and result[task_count]['role'] == 'user':
            try:
                review = json.loads(result[task_count]['content'])
            except (TypeError, ValueError):
                review = None
            if isinstance(review, dict) and review.get('kind') == 'delivery_review':
                duplicate = [k for k in ('pricing_evidence', 'profile', 'conversation_focus')
                             if k in review and k in current and review[k] == current[k]]
                for key in duplicate:
                    del review[key]
                if duplicate:
                    review['use_task_fields'] = duplicate
                    steps.extend('reuse_' + key for key in duplicate)
                result[task_count] = {**result[task_count], 'content': compact(review)}
        system = result[0]['content']
        if priced_routes:
            prices = {r: current['pricing_evidence'].get(r) for r in priced_routes}
            repeated = json.dumps(prices, ensure_ascii=False)
            if system.count(repeated) == 1:
                system = system.replace(repeated, '見本輪任務 pricing_evidence 中對應線路的完整資料。')
                steps.append('reuse_group_prices')
        if preloaded:
            exact = json.dumps(preloaded, ensure_ascii=False)
            if system.count(exact) == 1:
                system = system.replace(exact, compact(preloaded))
                steps.append('pack_loaded_skills')
        result[0] = {**result[0], 'content': system}
    text_only, final = _count_request(result)
    details = {'original_characters': size, 'recovery_steps': steps, 'recovered': final <= limit}
    return result, text_only, final, details


def patch(src):
    def change(anchor, replacement):
        nonlocal src
        if src.count(anchor) != 1:
            raise ValueError('Unexpected 1.0 anchor: ' + anchor[:64])
        src = src.replace(anchor, replacement)

    line = '    from app.reception_v3.seasonal_quotes import apply_group_price_scripts'
    change(line, """    quote_requested = _quote_scope(context)
    calendar_context = _calendar_view(context, quote_requested)
    skipped_calendar = calendar_context is not context
    context = calendar_context
""" + line)
    line = "    messages.append({'role': 'user', 'content': json.dumps(current, ensure_ascii=False)})"
    change(line, """    if not quote_requested and (skipped_calendar or
            context['skills']['routes'].get(context.get('route_variant'), {}).get('seasonal_pricing')):
        reply_focus += ('\\n本輪沒有待核對的團期或費用。請直接承接問題，不自選時間試算全年報價。'
                        '確認旅客身分或證件時，不需要先查全年團期。若客人另有明確日期或詢價仍按實際需求核實。')
""" + line)
    change("                    'pricing_evidence': current['pricing_evidence'],",
           """                    **({'pricing_evidence_ref': '本輪任務 pricing_evidence，含完整期間與報價依據'}
                       if large_prices else {'pricing_evidence': current['pricing_evidence']}),""")
    change('    task_message_count = len(messages)', """    large_prices = len(json.dumps(current['pricing_evidence'], ensure_ascii=False)) > 16384
    task_message_count = len(messages)""")
    line = "                        elif function['name'] == 'get_departure_quote':"
    change(line, line + """
                            if not quote_requested and _broad_check(args):
                                raise ValueError('unrequested_departure_range')""")
    line = "                        result = {'error': str(exc)}"
    change(line, line + """
                        if str(exc) == 'unrequested_departure_range':
                            result['instruction'] = ('未指定此日期範圍，不虛構月份、不重試全年核價。'
                                                     '回到客人本輪需求，若確實需核價再詢問未提供的出發時間。')""")
    start = "            hashes.append(_request_hash(payload))\n            text_only = "
    end = "                         'limit': settings.deepseek_max_input_characters,"
    block = src[src.index(start):src.index(end, src.index(start))]
    change(block, """            request_messages, text_only, input_characters, recovery = _fit_request(
                request_messages, task_message_count, current, preloaded, group_priced_routes,
                settings.deepseek_max_input_characters)
            payload['messages'] = request_messages
            hashes.append(_request_hash(payload))
            logs.append({'node': 'context_budget', 'input_characters': input_characters, **recovery,
                         'skipped_prior_calendar': skipped_calendar, 'reused_pricing': large_prices,
""")
    helpers = (_broad_check, _quote_scope, _calendar_view, _count_request, _fit_request)
    return src.rstrip() + '\n\n\n' + '\n\n'.join(inspect.getsource(f) for f in helpers)


def build(source, target):
    data = (Path(source)/RUNTIME).read_bytes()
    if hashlib.sha256(data).hexdigest() != BASE:
        raise RuntimeError('Unexpected 1.0 baseline')
    text = patch(data.decode('utf-8'))
    compile(text, RUNTIME, 'exec')
    dest = Path(target)/RUNTIME
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(text.encode('utf-8'))
    return {RUNTIME: hashlib.sha256(dest.read_bytes()).hexdigest()}


if __name__ == '__main__':
    print(json.dumps(build(*sys.argv[1:])))
