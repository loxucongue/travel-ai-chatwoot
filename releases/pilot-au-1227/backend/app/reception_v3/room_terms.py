"""Bind a free-text single supplement to the same terms as a priced itinerary."""
import hashlib
import json
import re

from app.reception_v3 import party_quotes, party_windows, trip_budget
from app.reception_v3.contact_policy import fresh_questions
from app.reception_v3.markets import reply_locale
from app.reception_v3.route_choice import reply_route
from app.reception_v3.seasonal_quotes import departure_quote
from app.reception_v3.transport_sources import active_product


# This is the subject of a *charge* or a room assignment, never a signal of
# customer intent. In particular an unrelated fare earlier in the same reply
# is not a room price and a question about sharing is not a booking.
_ROOM = r'房差|[單单]人?(?:房|[間间]|住)|拼(?:到|成)?房|配房|single[ -](?:room|supplement)|room(?:mate| sharing)'
_SUBJECT = re.compile(_ROOM, re.I)
_ASSURANCE = re.compile(
    r'(?:保[證证]|一定|[確确][認认]|已[經经]?|肯定).{0,6}(?:拼|配|[訂订]|安排|留房)'
    r'|(?:拼房|配房|[訂订]房)(?:成功|[確确][認认]|有保[證证])|\b(?:guaranteed?|confirmed|booked)\b', re.I)
_NEGATIVE = re.compile(r'(?:(?:不|未|[沒没])(?:能|[會会]|有|是|一定)?|[無无]法|\b(?:not|cannot|no)|n.t)'
                       r'(?:保[證证])?\s*$', re.I)
_WAIVER = re.compile(
    r'免(?:收|付|[補补]|[費费])?|(?:不(?:用|需)|[無无]需|[無无]須).{0,5}(?:[補补付加交收]|房差)'
    r'|(?:已|有)包?[含括]|(?:已)?含[單单]?房差|(?:free|waiv(?:ed|e)|included|no (?:extra|single|charge))\b', re.I)
_ATTRIBUTION = re.compile(r'[預预]算|假[設设]|[您你](?:提到|[說说]|估)|\b(?:budget|assuming|you mentioned)\b', re.I)
_OTHER = r'[團团][費费]|[機机]票|小[費费]|(?:tour|flight) (?:price|fare)|airfare'
_PRICE_SUBJECT = re.compile(rf'(?P<room>{_ROOM})|{_OTHER}', re.I)
_NUMBER = re.compile(r'(?<!\d)\d{2,}(?:\.\d+)?(?!\d|\s*[年月日天位])')
_BOUNDARY = re.compile(
    r'(?:[。；;！？!?\n，]|,(?!\d{3}(?!\d))|\.(?=\s|$))[ \t]*|'
    rf'(?<=[元圓\d])(?=\s*(?:另[加補补收]?|含|[+＋]|(?:and|plus) (?:the |a )?)?\s*(?:{_ROOM}|{_OTHER}))', re.I)
_ROOM_CONDITION = re.compile(r'(?:[一1][位人])?(?:如果|若|如)?(?:未能?|[沒没]有?|[無无]法)拼(?:到|成)?房')


def _affirmed(pattern, text):
    return any(not _NEGATIVE.search(text[:m.start()]) for m in pattern.finditer(text))


def _charge(text):
    if not _SUBJECT.search(text):
        return False
    if _affirmed(_WAIVER, text):
        return True
    normalized = party_quotes._monetary_text(text)
    amount = _NUMBER.search(normalized)
    if not amount:
        return party_quotes.service_amount(text)
    # "Two sharing a room, tour fare ..." does not assert a supplement.
    subjects = list(_PRICE_SUBJECT.finditer(normalized[:amount.start()]))
    return not subjects or bool(subjects[-1].group('room'))


def requires_source(text):
    """For unmarked legacy free text, never for a structured card or a budget."""
    return isinstance(text, str) and any(
        _SUBJECT.search(unit) and (_affirmed(_ASSURANCE, unit) or _affirmed(_WAIVER, unit)
                                  or (_charge(unit) and not _ATTRIBUTION.search(unit)))
        for unit in _BOUNDARY.split(text))


def _quoted_by_customer(context, unit):
    if not _ATTRIBUTION.search(unit) or _WAIVER.search(unit) or _ASSURANCE.search(unit):
        return False
    figures = set(trip_budget._figures(unit))
    return bool(figures) and any(_SUBJECT.search(part) and figures <= set(trip_budget._figures(part))
                                 for m in fresh_questions(context)
                                 for part in _BOUNDARY.split(m.get('content') or ''))


def _dated(context, route, profile, checks, window):
    """A stored lookup identifies a window. Only the live catalog can supply its price."""
    if profile.get('party_size_range'):
        return None
    saved = profile.get('_departure_check') or {}
    if not isinstance(saved, dict):
        return None
    receipt = (checks or {}).get(route, saved)
    fresh = party_quotes.current_period(context, profile)
    known = party_windows._known_dates(profile, context['now'])
    if window is None:
        if not isinstance(receipt, dict) or receipt.get('route') != route:
            return None
        if not fresh and not known and receipt.get('origin') != 'customer':
            return None
        window = {k: receipt.get(k) for k in ('start', 'end')}
    if (not isinstance(window, dict) or set(window) != {'start', 'end'}
            or not all(isinstance(x, str) and x for x in window.values())):
        return None
    for scope in (fresh, known, saved if saved.get('route') == route else None):
        if scope is not None and any(scope.get(k) != v for k, v in window.items()):
            return None
    party = dict(party_size=profile.get('party_size') or profile.get('party_size_min'),
                 group_type=profile.get('group_type') or 'undecided')
    result = departure_quote(context['skills'], route, **window, now=context['now'],
                             traveler_profile=profile, **party)
    amount = result.get('single_supplement_cny')
    if result.get('status') != 'quoted' or type(amount) is not int or amount <= 0:
        return None
    if isinstance(receipt, dict) and receipt.get('route') == route:
        checked = receipt.get('result') or {}
        if (not isinstance(checked, dict) or any(receipt.get(k) != v for k, v in party.items())
                or any(checked.get(k) != result.get(k) for k in ('status', 'single_supplement_cny', 'script_id'))):
            return None
    return amount, window, result


def _evidence(context, route, selected, profile, *, checks=None, window=None):
    bundle = context['skills']
    spec = active_product(bundle, route)
    if not spec or not context.get('now') or profile.get('guest_segment') == 'custom':
        return None
    if spec.get('seasonal_pricing'):
        dated = _dated(context, route, profile, checks, window)
        if not dated:
            return None
        supplement, window, source = dated
    else:
        if window is not None or not party_windows.available(party_windows.review(context, route, profile, checks=checks)):
            return None
        source = party_quotes._basis(bundle, route, selected, profile, [], False, itemize=True)
        if not source or not source.get('solo_terms'):
            return None
        supplement = source['solo_terms']['supplement']
    scope = party_quotes.seasonal_context(selected, profile, route, False)
    return dict(route=route, window=window, supplement=supplement,
                source=[scope, source, reply_locale(bundle, profile)])


def _marker(evidence, text):
    proof = json.dumps([evidence, text], sort_keys=True, ensure_ascii=False).encode()
    return dict(evidence, source=hashlib.sha256(proof).hexdigest(), text=text)


def current(marker, text, selected, profile, bundle, now):
    """Recheck price, personal scope and exact delivery text, including mixed messages."""
    if not isinstance(marker, dict) or not text or marker.get('text') != text or not isinstance(profile, dict):
        return False
    try:
        evidence = _evidence(dict(skills=bundle, now=now), marker.get('route'), selected, profile,
                             window=marker.get('window'))
    except (TypeError, ValueError, KeyError):
        return False
    return bool(evidence and marker == _marker(evidence, text))


def _render(locale, evidence):
    if not evidence:
        if locale == 'zh-Hant':
            return '能否拼房及單房差金額還要按團期和房型核實'
        if locale == 'zh-Hans':
            return '能否拼房及单房差金额还要按团期和房型核实'
        return 'Room sharing and any single supplement still need checking for the departure and room type'
    amount = f"{evidence['supplement']:,}"
    if locale == 'zh-Hant':
        return f'單房差為人民幣 {amount} 元（選擇單住或未拼成房時適用）'
    if locale == 'zh-Hans':
        return f'单房差为人民币 {amount} 元（选择单住或未拼成房时适用）'
    return f'The single supplement is CNY {amount} if you choose a single room or no roommate is available'


def project(context, decision, m, *, checks=None):
    """Return replacement text or None to keep the original. Only the private receipt is mutated."""
    m.pop('_room_source', None)
    text = m.get('text')
    if not text or not _SUBJECT.search(text):
        return None
    # Project just the standalone charge. The remaining text (including a
    # marked tour fare) still goes through the usual fare contract as written.
    spans, has_charge, assignment = [], False, False
    start, condition = 0, None
    for boundary in [*_BOUNDARY.finditer(text), None]:
        end = boundary.start() if boundary else len(text)
        unit = text[start:end]
        assured = bool(_SUBJECT.search(unit) and _affirmed(_ASSURANCE, unit))
        charge = _charge(unit) and not _quoted_by_customer(context, unit)
        if assured or charge:
            has_charge |= charge
            assignment |= assured
            spans.append((condition if condition is not None and charge else start, end))
        condition = start if _ROOM_CONDITION.fullmatch(unit.strip()) else None
        start = boundary.end() if boundary else end
    if not spans:
        return None
    selected = decision.get('route_variant') or context.get('route_variant') or ''
    previous = context.get('profile') or {}
    route = m.get('route') or reply_route(decision, previous, selected)
    profile = party_quotes._quote_profile(previous, decision)
    evidence = _evidence(context, route, selected, profile, checks=checks) if has_charge else None
    locale = reply_locale(context['skills'], profile)
    label = _render(locale, evidence) if has_charge else ''
    stop = '。' if locale.startswith('zh-') else '. '
    if assignment and (evidence or not has_charge):
        status = {'zh-Hant': '拼房和房型尚未確認', 'zh-Hans': '拼房和房型尚未确认'}.get(
            locale, 'Room sharing and the room type are still unconfirmed')
        label = status + (stop + label if label else '')
    prefix = text[:spans[0][0]]
    output = prefix + (stop if re.search(r'[元圓\d]$', prefix) else '') + label
    end = spans[0][1]
    for begin, finish in spans[1:]:
        output += text[end:begin].rstrip('。；;！？!?\n，,. \t')
        end = finish
    suffix = text[end:]
    output += (stop if re.match(_OTHER, suffix, re.I) else '') + suffix
    if evidence:
        m['_room_source'] = _marker(evidence, output)
    return output if output != text else None
