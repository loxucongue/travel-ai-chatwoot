"""Scope a requested extension to customer evidence, never to a proposed timetable.

The customer can ask for N days/M nights after a tour without knowing the
arrival date. A rail transfer, a connection request or an agent's earlier
answer is not proof of arrival. Keep this calculation outside the profile.
"""
from hashlib import sha256
import re
from unicodedata import normalize

TOPICS = ('schedule', 'stay', 'extras', 'withdraw_stay')
_TRANSFER = ('rail_booking', 'ticket_fare', 'connection')
_DELIVERED = ('read', 'delivered', 'simulated_delivered')
_NUMBER = r'(?<![第\d])(\d{1,2}|[一二兩两三四五六七八九十])'
_DURATION = re.compile(_NUMBER + r'\s*([天日夜晚])')
_PAIR = re.compile(_NUMBER + r'\s*天\s*' + _NUMBER + r'\s*[夜晚]')
_DATE = re.compile(r'(?<!\d)(\d{1,2})\s*[月/-]\s*(\d{1,2})(?!\d)')
# Schedule availability (positive or negative) needs a live lookup. This
# validator only inspects a published claim within an open transfer.
_SCHEDULE = re.compile(r'(?:均|都)?(?:沒有|有|提供|可搭乘)(?:直達|直飛|直通)?(?:航班|班機|直飛|直達車)')


def _number(value):
    return int(value) if value.isdecimal() else ' 一二三四五六七八九十'.index(value.replace('兩', '二').replace('两', '二'))


def _public_customer(message):
    from app.reception_v3.consultation import UNSENT
    return (message.get('id') and message.get('direction') == 'incoming' and not message.get('private')
            and message.get('status') not in UNSENT and message.get('status') not in ('deleted', 'withdrawn'))


def _citation(message):
    # IDs may survive edits. The destination can change even when N days/M
    # nights stay the same. Keep raw customer content out of the receipt.
    return dict(source=message['id'], digest=sha256((message.get('content') or '').encode()).hexdigest())


def delivered(message, route):
    """Only this selected product's public, delivered card can anchor a leg."""
    proof = message.get('rail_source')
    if (isinstance(proof, dict) and message.get('id') and message.get('direction') == 'outgoing'
            and not message.get('private') and message.get('status') in _DELIVERED
            and proof.get('selected') == route == proof.get('route') and not proof.get('discussion')
            and proof.get('text') == message.get('content') and message.get('content')
            and isinstance(proof.get('topics'), list)):
        return proof
    return {}


def _stay(messages, anchor, route):
    """Accept one explicit, internally consistent duration from a customer.

    A later standalone change can invalidate, never invent, the other axis.
    Origin messages can contain private notes or automated attachments.
    """
    active = False
    result = latest = None
    for m in messages:
        if m.get('id') == anchor:
            active = True
        if not active or m.get('attachments'):
            continue
        if not _public_customer(m):
            # A closed check may move the transfer anchor to a later card.
            # The customer citations still identify the same withdrawn plan.
            proof = delivered(m, route)
            evidence = proof.get('extension')
            if (result and latest and 'withdraw_stay' in proof.get('topics', []) and isinstance(evidence, dict)
                    and evidence.get('stay') == result and evidence.get('withdrawn_by') == _citation(latest)):
                result = None
            continue
        latest = m
        text = normalize('NFKC', m.get('content') or '')
        # Calendar dates such as 4月7日 are not a change to a stay length.
        units = _DURATION.findall(_DATE.sub(' ', text))
        if not units:
            continue
        pairs = _PAIR.findall(text)
        if len(pairs) == 1 and len(units) == 2:
            days, nights = map(_number, pairs[0])
            result = (dict(_citation(m), days=days, nights=nights)
                      if 1 <= nights < days <= 31 and days == nights + 1 else None)
        elif result and any(_number(n) != result['days' if unit in '天日' else 'nights'] for n, unit in units):
            result = None
    return result


def scope(context, route):
    """The current route and customer request, not a prior price, anchor the leg."""
    if (not route or context.get('event') != 'customer_message' or context['skills'].get('market')
            or route != context.get('route_variant')):
        return None
    messages = context.get('messages') or []
    pending = {x.get('message_id') for x in context.get('open_checks') or []
               if x.get('route') == route and x.get('kind') in _TRANSFER}
    for m in messages:
        proof = delivered(m, route)
        if ((m.get('id') in pending and _public_customer(m))
                or any(t in ('booking', 'connection', 'fare') for t in proof.get('topics', []))):
            return dict(anchor=m['id'], stay=_stay(messages, m['id'], route))
    return None


def withdrawal_source(context, basis):
    if not basis or not basis.get('stay'):
        return None
    pending = {q.get('id') for q in context.get('buffered_questions') or []}
    latest = next((m for m in reversed(context['messages']) if _public_customer(m)), {})
    if latest.get('id') in pending and not latest.get('attachments') and latest.get('content'):
        return _citation(latest)


def attach(task, schema, context, route, basis, *, answered):
    from app.reception_v3.transport_sources import checked_tour_span
    options = ['schedule', 'extras']
    task['extension'] = dict(
        schedule='unverified', arrival=None,
        stay_option={k: v for k, v in basis['stay'].items() if k != 'digest'} if basis['stay'] else None,
        use='仅续程用 extension_reply 选 schedule 说明班次待核、extras 说明延伸报价缺项。'
            '用 messages 承接新地点、离团时点或其他答疑。')
    if answered:
        options.append('repeat_stay')
        task['extension']['delivered'] = ['stay']
        task['extension']['use'] += '停留计算已送达，仅客户主动要求重算时选 repeat_stay。'
    elif basis['stay']:
        options.append('stay')
        task['extension']['use'] += '用 stay 按实际抵达后推算相对日程。'
    if withdrawal_source(context, basis):
        options.append('withdraw_stay')
        task['extension']['use'] += '客户撤回停留计划用 withdraw_stay，仅停止沿用该天数。'
    schema['properties']['extension_reply'] = {'type': 'array', 'items': {'enum': options}}
    if span := checked_tour_span(context, route):
        task['extension']['tour'] = span


def conflicts(text, basis):
    """Reject an unverified timetable or arithmetic, not an interest or enquiry."""
    if not basis or not text:
        return set()
    value = normalize('NFKC', text)
    result = set()
    if any(_SCHEDULE.search(s) and not re.search(r'能否|是否|有沒有|待核|還要確認|尚未|不確定|嗎|[?？]|[若如]果?有', s)
           for s in re.split(r'[。！\n]', value)):
        result.add('schedule')
    stay = basis['stay']
    if stay:
        nights = [_number(n) for n, unit in _DURATION.findall(value) if unit in '晚夜']
        # A concrete second leg derived only from an unverified arrival is
        # not executable. The duration still supports an independent answer.
        if (len(set(nights)) > 1 and _PAIR.search(value)) or (nights and _DATE.search(value)):
            result.add('stay')
    return result


def dependencies(messages, basis):
    """A rejected computed date cannot survive as a premise in a sibling offer.

    Only dates in a contradicted stay calculation have dependents. A
    standalone answer about a different date keeps its own validation.
    """
    if not basis:
        return {}
    drafts = [m.get('text') or '' for m in messages]
    issues = {i: conflicts(text, basis) for i, text in enumerate(drafts)}
    dates = [{(int(m), int(d)) for m, d in _DATE.findall(normalize('NFKC', text))} for text in drafts]
    invalid = set().union(*(dates[i] for i in issues if 'stay' in issues[i]))
    for i, refs in enumerate(dates):
        if invalid & refs:
            issues[i].add('stay')
    return issues


def render(topics, basis, *, brief_stay=False):
    lines = []
    if 'withdraw_stay' in topics:
        lines.append('後段日期先不按原來的停留天數推算。')
    if 'schedule' in topics:
        lines.append('這一段還沒有核實的班次，是否有直達、能否當天抵達，要按實際出發地和日期查。')
    if 'stay' in topics:
        stay = basis['stay']
        if brief_stay:
            lines.append(f"先按抵達後的第{stay['days']}天接續，確切日期要看實際抵達時間。")
        else:
            lines.append(f"若按您提的{stay['days']}天{stay['nights']}夜，實際抵達當天算第1天，"
                         f"住{stay['nights']}晚，第{stay['days']}天再出發。若途中過夜，後段日期也要順延。")
    if 'extras' in topics:
        lines.append('延伸段的住宿、當地安排和後續交通費還要分別核價，目前沒有整趟合計。')
    return ''.join(lines)


def current(basis, messages, route):
    if not isinstance(basis, dict) or not basis.get('anchor') or not messages:
        return False
    anchor = basis['anchor']
    if 'withdrawn_by' in basis:
        latest = next((i for i in reversed(range(len(messages))) if _public_customer(messages[i])), None)
        if (latest is None or _citation(messages[latest]) != basis['withdrawn_by']
                or messages[latest].get('attachments') or not isinstance(basis.get('stay'), dict)):
            return False
        messages = messages[:latest + 1]
    return (any(m.get('id') == anchor and (_public_customer(m) or delivered(m, route)) for m in messages)
            and basis.get('stay') == _stay(messages, anchor, route))
