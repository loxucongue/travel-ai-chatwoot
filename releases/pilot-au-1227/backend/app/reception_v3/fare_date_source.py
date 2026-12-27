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


def needs_scope(text, *, separate_transport=False):
    entries = _calendar(text)
    if not entries:
        return False
    # Single, positive ISO and Chinese dates keep the existing direct path.
    return (len(entries) != 1 or entries[0][0].re is not _PART
            or separate_transport and bool(_TRANSIT_ITEM.match(text[entries[0][0].end():]))
            or _revoked(text, entries[0][0], None))


def current(context):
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
        for i, (match, part) in enumerate(entries):
            following = entries[i + 1][0] if i + 1 < len(entries) else None
            if part is None:
                unresolved = True
            elif context['skills'].get('market') and _TRANSIT_ITEM.match(text[match.end():]):
                # A dated flight is neither authority for a tour quote nor
                # a withdrawal of the same date mentioned for the tour.
                transit = True
                continue
            elif _revoked(text, match, following):
                withdrawn.append(part)
            else:
                parts.append(part)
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
