"""Check an actual winter recommendation without opening a new pricing task."""
from calendar import monthrange
import re
from datetime import date

from app.reception_v3.seasonal_quotes import departure_quote, mentions_departure_time, month_answer_window


ROUTE = 'tibet_winter_8d'
_MISSING = '客人已有出發時間，推薦冬遊前須用get_departure_quote按原時段核對本線；日期不明可先釐清。'


def _matches(check, start, end, *, full_month=False):
    """Match normalized customer bounds only. Free-form dates remain with the agent."""
    for field, value in (('start', start), ('end', end or start)):
        if not isinstance(value, str) or len(value) not in (7, 10):
            continue
        try:
            day = date.fromisoformat(value + '-01' if len(value) == 7 else value)
        except ValueError:
            continue
        if full_month and len(value) == 7:
            value = day.isoformat() if field == 'start' else day.replace(day=monthrange(day.year, day.month)[1]).isoformat()
        if not str(check.get(field) or '').startswith(value):
            return False
    return True


def _early_planning(context, decision, travel):
    # A traveler answering our timing question about a future winter without
    # selecting a route can discuss seasonal ideas. No availability is implied.
    from app.reception_v3 import consultation
    when = travel.get('start') or ''
    if (context.get('route_variant') or context.get('event') != 'customer_message'
            or travel.get('date_scope') != 'departure_window' or travel.get('task') != 'none'
            or not re.fullmatch(r'\d{4}-(?:12|01|02)', when)
            or when <= str(context.get('now', ''))[:7] or travel.get('end') not in ('', None, when)
            or not consultation.reply_focus(context) or consultation.fare_focus(context)
            or decision.get('start_introduction') or decision.get('reference_introduction_route')
            or len(decision['messages']) != 1):
        return False
    spec = context['skills']['routes'][ROUTE]
    periods = (spec.get('seasonal_pricing') or {}).get('operating_periods') or []
    if periods and when <= max(end[:7] for _, end in periods):
        return False
    last = next((m for m in reversed(context['messages']) if m.get('direction') == 'outgoing'
                 and not m.get('private') and m.get('status') in consultation.DELIVERED), {})
    msg, = decision['messages']
    text = msg.get('text') or ''
    return (last.get('question_topic') == 'departure' and text and not consultation.fare_amounts(text)
            and not any(msg.get(k) for k in ('script_id', 'quote_options', 'is_trip_quote', 'material_rule_id', 'asset_keys'))
            and not re.search(r'[0-9]|[價价費费]|[團团期]|名[額额]|出[發发]|[報报]名|保[證证]|確定|确定|有位', text))


def review(context, latest, window, evidence, checks, decision):
    """Only runtime tool results can be persisted as evidence for the offered route."""
    profile = context.get('profile') or {}
    travel = (context.get('route_understanding') or {}).get('travel_time') or {}
    # Interest in winter scenery alone is not a dated trip.
    text = (latest.get('content') or '').replace('冬季', '').replace('冬天', '')
    new_time = (latest.get('id') not in context.get('product_title_message_ids', [])
                and mentions_departure_time(text))
    # Current customer input supersedes old checks. A holiday including transport
    # is not a departure range; the agent must use the existing window tools.
    if window:
        bounds = window['start'], window['end']
    elif travel.get('start') and travel.get('date_scope') == 'departure_window':
        bounds = travel['start'], travel.get('end')
    elif new_time or travel.get('start'):
        bounds = None
        evidence = {}
    else:
        start = profile.get('departure_date_start') or profile.get('departure_window')
        bounds = (start, profile.get('departure_date_end')) if start else None
        if isinstance(start, str) and not profile.get('departure_date_end') and context.get('now'):
            month = month_answer_window(start, context['now'], evidence.get('start') or '')
            if month:
                bounds = (month['start'][:7], month['end'][:7])

    check = checks.get(ROUTE)
    if check and new_time and not bounds and context.get('now'):
        # A question such as "改成五月，怎麼去？" isn't a bare month
        # answer. Reject a stale tool month without promoting the question
        # into a booking date. Leave comparisons and exclusions to the agent.
        mentioned = re.findall(
            r'(?<![\d一二三四五六七八九十])(?:(?:20\d{2}年|明年|今年)\s*)?'
            r'(?:1[0-2]|0?[1-9]|十一|十二|[一二三四五六七八九十])\s*月', text)
        if len(mentioned) == 1 and not re.search(
                r'不要|不去|不是|不行|排除|避[開开]|[之以][前後后]|至少|[~～至到、或-]\s*' + re.escape(mentioned[0]), text):
            asked = month_answer_window(mentioned[0], context['now'], profile.get('departure_window', ''))
            if asked and not _matches(check, asked['start'][:7], asked['end'][:7]):
                return _MISSING
    dated = evidence.get('start') and evidence.get('end')
    if check:
        if bounds and not _matches(check, *bounds, full_month=not dated):
            return _MISSING
        if dated and (not bounds or _matches(evidence, *bounds)):
            if not _matches(check, evidence['start'], evidence['end']):
                return _MISSING
    if not check:
        if not dated and _early_planning(context, decision, travel):
            return None
        if not dated:
            if bounds or new_time or travel.get('start') or profile.get('holiday_window'):
                return _MISSING
            return None  # No date supplied. A general introduction needs no quote.
        if bounds and not _matches(evidence, *bounds):
            return _MISSING
        # Reuse only the checked dates, never another route's availability,
        # price or outdated traveler details. Do not expose an unsolicited fare.
        size = profile.get('party_size') or profile.get('party_size_min')
        group = profile.get('group_type')
        if group not in ('shared', 'private'):
            group = 'undecided'
        result = departure_quote(context['skills'], ROUTE, evidence['start'], evidence['end'],
                                 context['now'], party_size=size, group_type=group, traveler_profile=profile)
        check = {'route': ROUTE, 'start': evidence['start'], 'end': evidence['end'],
                 'party_size': size, 'group_type': group, 'result': result}
    result = check['result']
    if (result.get('status') not in ('quoted', 'private_departure', 'shared_departure_request', 'special_options')
            and not (result.get('reason_code') == 'partial_window' and result.get('has_available_departures'))):
        return '冬遊推薦尚不適用。' + result.get('reason', '尚無相符的可用團期。')
    checks[ROUTE] = check
    return None
