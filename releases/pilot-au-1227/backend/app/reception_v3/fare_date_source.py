"""Customer calendar constraints for fares, independent of exploratory lookups.

An incomplete or multi-leg date can narrow a quote. It cannot select a trip,
turn a flight date into a tour date or change the customer's saved profile.
"""
from datetime import date
import re

KEY = '_fare_date_source'
_MONTHS = '一 二 三 四 五 六 七 八 九 十 十一 十二'.split()
# Preserve the span of a written day for corrections and transport clauses.
# A day unit distinguishes a calendar day from party size and tour length.
_DAY_NAMES = {name: day for day, name in enumerate((
    '一 二 三 四 五 六 七 八 九 十 十一 十二 十三 十四 十五 十六 十七 十八 十九 二十 '
    '二十一 二十二 二十三 二十四 二十五 二十六 二十七 二十八 二十九 三十 三十一'
).split(), 1)}
_DAY_NAMES.update({name.replace('二十', '廿'): day for name, day in _DAY_NAMES.items() if 20 <= day < 30})
_PART = re.compile(
    r'(?<!\d)(?:(20\d{2})[年/-])?'
    r'(?:(1[0-2]|0?[1-9])[/.-](0?[1-9]|[12]\d|3[01])(?!\d|[人位名万萬元歲岁天晚座折成%])'
    r'|(1[0-2]|0?[1-9]|十[一二]?|[一二三四五六七八九])\s*月'
    r'(?:\s*(?:(0?[1-9]|[12]\d|3[01])(?!\d|[人位名万萬元歲岁天晚座折%]|日[游遊])'
    r'|([一二三四五六七八九十廿]{1,3})(?=\s*(?:[号號]|日(?![游遊])))))?)'
)


# A date can restrict a tariff without becoming a committed trip. Read the
# calendar alone. No language, residency or departure airport is inferred.
_ENGLISH_MONTHS = 'january february march april may june july august september october november december'.split()
_MONTH_NO = {name[:3]: n for n, name in enumerate(_ENGLISH_MONTHS, 1)}
_NAME = '|'.join([*_ENGLISH_MONTHS, 'sept', *_MONTH_NO])
_DAY = r'(?:0?[1-9]|[12]\d|3[01])'
_NAME_DATE = re.compile(
    rf"(?<!\w)(?:(?P<before>{_DAY})(?:st|nd|rd|th)?(?:\s+of)?[\s-]+)?"
    rf"(?P<name>{_NAME})(?![a-z])\.?"
    rf"(?(before)|(?:[\s-]+(?P<after>{_DAY})(?:st|nd|rd|th)?(?!\w))?)"
    rf"(?:[,\s-]+(?P<year>20\d{{2}})(?!\d))?", re.I)
_LOCAL_DATE = re.compile(r'(?<![\d./-])(\d{1,2})([./-])(\d{1,2})\2(20\d{2})(?!\d)')
_MAY = re.compile(r'(?:^|\b(?:in|by|to|for|during|around|from|late|early|mid|this|next|of|until|through))'
                  r'[\s-]*$', re.I)


def _international(text):
    for match in _NAME_DATE.finditer(text):
        month = _MONTH_NO[match['name'][:3].lower()]
        year = int(match['year'] or 0)
        day = int(match['before'] or match['after'] or 0)
        if month == 5 and not (day or year):
            # Do not price "May I ask?" or "we may need a guide" as a May departure.
            before, after = text[:match.start()], text[match.end():]
            if not _MAY.search(before) or not before.strip() and after.strip(' .,?!'):
                continue
        try:
            date(year or 2000, month, day or 1)
        except ValueError:
            yield match, None
        else:
            yield match, [year, month, day]
    for match in _LOCAL_DATE.finditer(text):
        left, right, year = map(int, match.group(1, 3, 4))
        dates = set()
        for month, day in ((left, right), (right, left)):
            try:
                dates.add(date(year, month, day))
            except ValueError:
                pass
        # The same page receives DD/MM and MM/DD. Do not choose by locale.
        day = next(iter(dates)) if len(dates) == 1 else None
        yield match, [year, day.month, day.day] if day else None


def date_year_spans(text):
    """Positions of years in complete, unambiguous dates only."""
    for match, parts in _international(text):
        if parts and all(parts):
            yield match.span('year' if match.re is _NAME_DATE else 4)


def international_parts(text):
    """Validated month names and local-format dates. A mixed ambiguous date is not proof."""
    found = list(_international(text))
    if any(part is None for _, part in found):
        return []
    return [part for _, part in sorted(found, key=lambda entry: entry[0].start())]


def _local(text):
    """Calendar tokens only. No inference about which leg starts the tour."""
    for match in _PART.finditer(text):
        year, numeric, day, word, numbered, written = match.groups()
        month = int(numeric or word) if (numeric or word).isdigit() else _MONTHS.index(word) + 1
        day = _DAY_NAMES.get(written) if written else int(day or numbered or 0)
        if day is None:
            yield match, None
            continue
        # A bare "6-8" can describe a party. A dash without a year has no
        # independent calendar meaning in a fare restriction.
        if not year and '-' in match[0]:
            continue
        if day:
            try:
                date(int(year or '2000'), month, day)
            except ValueError:
                yield match, None
                continue
        yield match, [int(year or 0), month, day]


def only_calendar_text(text):
    """A date can support a departure claim but not an unrelated headcount."""
    value = text.strip(' \t\n\r,，。.!！?？')
    if not value:
        return False
    return any(part is not None and token.start() == 0
               and value[token.end():].strip() in ('', '日', '號', '号')
               for token, part in (*_local(value), *_international(value)))


def _parts(text):
    return [part for _, part in _local(text) if part is not None]


# A cancelled date is not a source of price authority. This does not choose
# another date, cancel a reservation, or change the traveler profile.
_BEFORE = re.compile(
    r'(?:(?P<action>取消|放[弃棄]|改掉|\b(?:cancel(?:l?ed)?|drop|skip))|不要|不[选選去走]|'
    r'\b(?:not|no longer|(?:cannot|can[’\x27]t|no longer) (?:go|travel|leave)))'
    r'(?: (?:the|on|in|for|our|my))*\s*$', re.I)
_NEGATED = re.compile(
    r'(?:(?:不[想要能用]?|[别別勿未]|[没沒]有?)\s*[把将將]?|'
    r'(?:\b(?:not|cannot|never)|n[’\x27]t)(?:\s+want\s+to)?)\s*$', re.I)
_AFTER = re.compile(
    r'^\s*(?:[日号號]|出[发發]|那[天期])*\s*'
    r'(?:(?:的?(?:[团團]期?|行程))?(?:我[们們])?(?:要|已[经經]?)?'
    r'(?:不去|不走|取消|不行|不要|不[选選]|去不了)(?:了|啦)?(?=$|[，。！？,.;!?\s])|'
    r'(?:(?:departure|tour)\s+)?(?:(?:is|was|has been)\s+)?'
    r'(?:cancell?ed|no longer possible|no longer works|(?:will not|won[’\x27]t) work)\b)', re.I)
_CHANGE = re.compile(r'(?:[日号號]?\s*(?:改|[换換]|[调調]整)(?:[为為成到至去])?|'
                     r'(?:changed|moved|switched|rescheduled)\s+to)', re.I)
_FROM = re.compile(r'\b(?:move|change|switch|reschedule)\b[^.!?,;]*\bfrom\s*$', re.I)
_TRANSIT_ITEM = re.compile(r'^\s*(?:[日号號]?的?(?:航班|[机機]票|火[车車])|(?:flights?|train)\b)', re.I)


# Shared with supplier review. A date attached to a connecting leg can
# constrain a lookup, but cannot authorize the tour's tariff.
TRANSPORT = re.compile(r'[飞飛]|航班|[机機]票|火[车車]|\b(?:flights?|fly(?:ing)?|train)\b', re.I)


# Separate dates by clause and distinguish an explicit local tour from
# dates for flights, documents and the full trip. A partial second day
# cannot silently disappear when only the first has a month and year.
_BOUNDARY = re.compile(r'[。!?！？;；\n]|(?<!\d)\.|\.(?!\d)|\b(?:and|but|then)\b', re.I)
_MORE_DAYS = re.compile(
    rf'^\s*(?:日|号|號)?\s*[,，\[(（]?\s*(?:or|and|to|through|[–—-]|或|至|到|、)\s*'
    rf'(?:on\s+)?(?:the\s+)?(?:later\b|earlier\b|{_DAY}(?:st\b|nd\b|rd\b|th\b|[日号號]|(?=\s*(?:$|[.!?,;？。，）)]))))',
    re.I)
_TOUR_START = re.compile(
    r'\b(?:tour|group)\s+(?:(?:start(?:s|ing)?|begin(?:s|ning)?|depart(?:s|ing)?)\s+)?(?:(?:on|for)\s+)?$'
    r'|(?:[参參][团團]|[团團]期)(?:日|定在|是)?\s*$', re.I)
_TOUR_END = re.compile(r'^\s*(?:(?:tour|group)\b|[日号號]?(?:[参參][团團]|的?[团團]期))', re.I)
_OTHER_CALENDAR = re.compile(
    r'[放休]假|[学學]校|到期|失效|不是[参參][团團]|'
    r'\b(?:school holidays?|expir\w+|(?:trip|journey) starts? (?:in|from))\b', re.I)


def _clause(text, token, previous=None, following=None):
    left = text[previous.end() if previous else 0:token.start()]
    right = text[token.end():following.start() if following else None]
    # A comma after a previous date separates the two legs. A comma
    # before the only date is still part of that date's own subject.
    if previous:
        left = re.split('[,，]', left)[-1]
    if following:
        right = re.split('[,，]', right, maxsplit=1)[0]
    return _BOUNDARY.split(left)[-1], _BOUNDARY.split(right, maxsplit=1)[0]


def _market_leg(text, token, previous=None, following=None):
    """Identify price authority only. Never update identity or choose a route."""
    left, right = _clause(text, token, previous, following)
    if not following and not previous and _MORE_DAYS.match(text[token.end():]):
        return 'unresolved'
    if _TRANSIT_ITEM.match(right) or TRANSPORT.search(left):
        return 'other'
    tour = _TOUR_START.search(left) or _TOUR_END.match(right)
    if tour:
        return 'tour'
    if TRANSPORT.search(right) or _OTHER_CALENDAR.search(left + ' ' + right):
        return 'other'
    return 'unassigned'


def compatible_scope(context, start, end):
    """The local tour day cannot come from an entire holiday or a connection."""
    travel = (context.get('route_understanding') or {}).get('travel_time') or {}
    return (travel.get('date_scope') != 'whole_trip'
            and travel.get('task') not in ('clarify_scope', 'check_actual_connections', 'explain_connections')
            and travel.get('start') in ('', None, start) and travel.get('end') in ('', None, end))


def quoted_tour_window(context, text):
    """One customer-bound, complete tour day. Not a commitment or a handoff."""
    from app.reception_v3.requested_handoff import _CONDITION, _DECLINE, _QUOTED, _text

    entries = _calendar(text)
    if len(entries) != 1:
        return None
    token, parts = entries[0]
    if token.re is _PART or not parts or not all(parts):
        return None
    left, right = _clause(text, token)
    value = date(*parts).isoformat()
    leg = _market_leg(text, token)
    if leg != 'tour':
        # A standalone date can restate a known tour day. A clause assigning
        # that same day to something else cannot borrow the existing tariff.
        known = context.get('profile') or {}
        if (leg != 'unassigned' or left.strip() or right.strip()
                or known.get('departure_date_start') != value or known.get('departure_date_end') != value):
            return None
    source = current(context) or {}
    if source.get('parts') != [parts] or len(source.get('sources', [])) != 1:
        return None
    if (_CONDITION.search(_text(text)) or _DECLINE.search(_text(left + ' ' + right))
            or _QUOTED.search(text)):
        return None
    return dict(start=value, end=value, customer_month=value, year_inferred=False)


def _calendar(text):
    # Preserve the offsets of other dates, including in a bilingual message.
    masked = _LOCAL_DATE.sub(lambda m: ' ' * len(m[0]), text)
    return sorted([*_international(text), *_local(masked)], key=lambda entry: entry[0].start())


def _revoked(text, token, following):
    before, after = text[:token.start()], text[token.end():]
    # A negator attached to the action ("don't cancel") does not withdraw
    # the date. An independent negation elsewhere does not protect it.
    prefix = _BEFORE.search(before)
    if prefix and not (prefix['action'] and _NEGATED.search(before[:prefix.start()])):
        return True
    if _AFTER.search(after):
        return True
    if not following:
        return False
    between = text[token.end():following.start()].strip()
    if _CHANGE.fullmatch(between):
        return not _NEGATED.search(before)
    move = _FROM.search(before) if between.lower() == 'to' else None
    return bool(move and not _NEGATED.search(before[:move.start()]))


_CORRECTED_LEG = re.compile(
    r"\b(?:that|this|it)(?:['’]s| (?:is|was)) (?:our |the |my )?(?:flight|train)\b"
    r"|(?:那天|那个日期|这个日期|该日|那日)(?:才?是|指).{0,6}(?:机票|飞机|航班|火车)"
    r"|\bcancell?ed (?:it|the tour)\b", re.I)


def _reassigned(text):
    from app.reception_v3.requested_handoff import _text

    for match in _CORRECTED_LEG.finditer(_text(text)):
        if not _NEGATED.search(match.string[:match.start()]):
            return True
    return False


def _tour_retracted(text, token):
    left, right = _clause(text, token)
    before = _TOUR_START.sub('', left)
    prefix = _BEFORE.search(before.rstrip())
    if prefix and not (prefix['action'] and _NEGATED.search(before[:prefix.start()])):
        return True
    return bool(re.search(r"\bnot (?:taking|joining|going on) (?:the )?$", before, re.I)
                or re.search(r'(?:不是[参參][团團]|[参參][团團]已取消)', right)
                or _reassigned(text[token.end():]))


def needs_scope(text, *, separate_transport=False):
    entries = _calendar(text)
    if not entries:
        return False
    # Single, positive ISO and Chinese dates keep the existing direct path.
    return (len(entries) != 1 or entries[0][0].re is not _PART
            or separate_transport and (_market_leg(text, entries[0][0]) in ('other', 'unresolved')
                                       or _tour_retracted(text, entries[0][0]))
            or _revoked(text, entries[0][0], None))


def current(context, *, for_commission=False):
    from app.reception_v3.consultation import product_title_only
    from app.reception_v3.contact_policy import fresh_questions

    titles = context.get('product_title_message_ids') or []
    parts, ids, withdrawn, unresolved = [], [], [], False
    transit = False
    incoming = {m['id']: m for m in context.get('messages', []) if m.get('id')
                and m.get('direction') == 'incoming' and not m.get('private')
                and m.get('status') not in ('withdrawn', 'deleted', 'cancelled', 'failed')}
    for message in fresh_questions(context):
        key = message.get('id')
        text = incoming.get(key, {}).get('content')
        if message.get('content', text) != text:
            continue
        if (not key or key in titles or not isinstance(text, str)
                or product_title_only(text, context['skills']['routes'])):
            continue
        entries = _calendar(text)
        if entries:
            ids.append(key)
        elif ids and context['skills'].get('market') and _reassigned(text):
            # Later corrections in the same input batch can assign the
            # previous date to another leg without repeating its digits.
            ids.append(key)
            unresolved = True
        for i, (match, part) in enumerate(entries):
            following = entries[i + 1][0] if i + 1 < len(entries) else None
            leg = None
            if context['skills'].get('market'):
                leg = _market_leg(text, match, entries[i - 1][0] if i else None, following)
            if part is None or leg == 'unresolved':
                unresolved = True
            elif leg == 'other' and (not for_commission or _TRANSIT_ITEM.match(text[match.end():])):
                # A dated flight is neither authority for a tour quote nor
                # a withdrawal of the same date mentioned for the tour.
                transit = True
                continue
            elif (_revoked(text, match, following) or leg and len(entries) == 1
                  and _tour_retracted(text, match)):
                withdrawn.append(part)
            else:
                parts.append(part)
    if context['skills'].get('market') and len(parts) == 1 and all(parts[0]):
        day = date(*parts[0]).isoformat()
        if not compatible_scope(context, day, day):
            unresolved = True
    if unresolved:
        return dict(sources=ids, parts=[], ambiguous=True)
    if withdrawn:
        return dict(sources=ids, parts=parts, withdrawn=withdrawn)
    if transit and parts:
        return dict(sources=ids, parts=parts, separate_transport=True)
    return dict(sources=ids, parts=parts) if ids else None


def restriction(context, fresh, profile):
    if fresh == {}:
        return current(context)
    if fresh is None:
        return profile.get(KEY)
    return None


def remember(memory, context):
    """Only a new customer calendar or a sourced withdrawal supersedes the hold."""
    from app.reception_v3.party_quotes import current_period
    from app.reception_v3.party_windows import calendar_for
    if context.get('event') != 'customer_message' or not any(
            calendar_for(r) for r in context.get('skills', {}).get('routes', {}).values()):
        return
    if not context.get('messages'):
        return
    period = current_period(context, context.get('profile') or {})
    if period is None:
        return
    if not period:
        if constraint := current(context):
            memory[KEY] = constraint
        return
    if context['skills'].get('market'):
        # A dated enquiry can be fully calculable before a traveller chooses it.
        # Keep that scope across draft replay and later questions. Store neither
        # a rate nor a grant of availability. Both must be checked again.
        source = current(context)
        if source:
            if fits(source, period):
                source['window'] = {k: period[k] for k in ('start', 'end')}
            memory[KEY] = source
        return
    memory.pop(KEY, None)


def fits(constraint, window):
    """A lookup for another season never satisfies the customer's dated enquiry."""
    def matches(key):
        try:
            target = date.fromisoformat(window[key])
        except (KeyError, TypeError, ValueError):
            return False
        def includes(parts):
            return any((not y or y == target.year) and m == target.month and (not d or d == target.day)
                       for y, m, d in parts)
        return includes(constraint['parts']) and not includes(constraint.get('withdrawn', ()))

    return bool(window and matches('start') and matches('end'))
