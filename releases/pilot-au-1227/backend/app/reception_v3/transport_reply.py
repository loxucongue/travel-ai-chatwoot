"""Evidence for a customer-facing service answer is independent of advisor work.

A reply selects the subjects to cover. Only an active source may make a
positive service or inclusion statement. There is no live ticketing tool.
"""
import re

from app.reception_v3 import extension_plan, markets, transport_sources

TOPICS = ('booking', 'inclusion', 'connection', 'fare', 'seat')
CHECKS = {'rail_booking': 'booking', 'connection': 'connection', 'ticket_fare': 'fare'}


def _answered_stay(context, route, basis, knowledge):
    """The same customer request can span several messages and topic combinations."""
    if not basis or not basis.get('stay'):
        return False
    messages = context.get('messages') or []
    for message in reversed(messages):
        if message.get('id') == basis['stay']['source']:
            break
        proof = extension_plan.delivered(message, route)
        if ('stay' in proof.get('topics', []) and isinstance(proof.get('extension'), dict)
                and proof['extension'].get('stay') == basis['stay']
                and current(proof, message.get('content'), route, context['skills'], knowledge, messages=messages)):
            return True
    return False


def _answered_rail(context, route, knowledge, *, include_terms=False):
    """A prior verified notice shortens a status update, never closes a check."""
    messages = context.get('messages') or []
    if not route or context.get('route_variant') != route:
        return set()
    wanted = {'connection', 'booking', 'seat'}
    if include_terms:
        wanted.add('inclusion')
    answered = set()
    for message in reversed(messages):
        proof = extension_plan.delivered(message, route)
        topics = {t for t in proof.get('topics', ()) if isinstance(t, str) and t in wanted and t not in answered}
        if topics and current(proof, message.get('content'), route, context['skills'], knowledge, messages=messages):
            # A connection-only update cannot erase the earlier booking answer.
            answered.update(topics)
    return answered


def attach(task, schema, context, knowledge):
    if 'pending_checks' not in schema['properties']:
        return
    route = context.get('route_variant') or (context.get('profile') or {}).get('discussion_route', '')
    if basis := extension_plan.scope(context, route):
        extension_plan.attach(task, schema, context, route, basis,
                              answered=_answered_stay(context, route, basis, knowledge))
    answered = _answered_rail(context, route, knowledge)
    schema['properties']['rail_reply'] = {'type': 'array', 'items': {'enum': list(TOPICS)}}
    task['rail'] = {
        'route': route, 'delivered': sorted(answered),
        'verified': transport_sources.capabilities(knowledge, context['skills'], route),
        'use': ('铁路问题用顶层 rail_reply 列出客户所问项：booking 代订、seat 余票及指定席铺、inclusion 团费是否含票、'
                'connection 车次或衔接、fare 票价。只选本轮所问，区分行程内铁路、接送站和进出藏车票。'
                '无实时库存和出票回执。选了席铺偏好仍要单独核实能否购票。已知含费范围不因班次待查而改变。'
                '其他答疑、备选交通及团费另放 messages。'
                '班次和到站衔接只由 connection 说明，已公布团期单独写 messages，不能倒推抵达窗口。'
                'delivered 已送达，后续只选新的问题或明确复问。待办用 pending_checks 单独更新，不代表出票或接驳确认。'),
    }


def render(capabilities, topics, *, brief=False, departure=None):
    """Shared by composition and last-mile validation. No customer text is interpolated."""
    lines = []
    itinerary = capabilities.get('rail_itinerary')
    transfer = capabilities.get('rail_transfer')
    compact = brief and 'connection' in topics and not itinerary
    combined = compact and 'booking' in topics and not capabilities.get('rail_assistance')
    if departure:
        from datetime import date
        day = date.fromisoformat(departure)
        lines.append(f'{day.year}年{day.month}月{day.day}日是已公布的團期，不能據此推算列車抵達時段。')
    if itinerary and not brief and ('connection' in topics or 'inclusion' in topics):
        lines.append(itinerary)
    if (brief and not compact and not itinerary and 'inclusion' in topics and 'booking' in topics
            and not (capabilities.get('rail_inclusion') or capabilities.get('rail_assistance'))):
        lines.append('這段能否代訂、團費是否含票，都還要按路段和日期核對。')
    else:
        if 'inclusion' in topics:
            unknown = ('送站不代表含票。行程內和進出藏的火車票是否包含在團費裡，要分段核對。'
                       if itinerary else '火車票是否包含在團費裡，還需要按您要搭的路段核對。')
            lines.append(capabilities.get('rail_inclusion') or unknown)
        if 'booking' in topics and not combined:
            lines.append(capabilities.get('rail_assistance') or '這段火車票能否協助代訂，還需要按搭乘區間和日期確認。')
    if compact:
        target = transfer or '行程'
        if departure:
            subjects = '車次、代訂' if combined else '車次'
            lines.append(f'{subjects}和{target}的銜接時間還要分別核對。')
        else:
            lines.append(f'目前還沒有確認能配合{target}的車次' + ('，代訂也還沒確認。' if combined else '。'))
    elif 'connection' in topics:
        lines.append('送站時間要和當天的列車時刻一起核對，現在還不能確定能否趕上。'
                     if itinerary else '目前沒有已核實的車次或班表，還不能指定哪一班。要先查乘車區間、日期和抵達時間，再核對能否接上行程。')
    if 'fare' in topics:
        lines.append('火車票價還要看乘車日期、車次和座席，目前沒有確認金額。')
    if 'seat' in topics:
        lines.append('車票和指定席位都還沒確認。' if brief else
                     '能否買到票、能否指定座位或鋪位，還要分別看當時的餘票和該班車的選位規則。')
    return ''.join(lines)


# Fallback for a model that submits a fulfillment claim in place of a
# service action. These patterns inspect outgoing claims only. A mention
# of trains, a suggested route or an open question is not a confirmation.
_RAIL = re.compile(r'火車|鐵路|列車|車票|高鐵|臥[鋪舖]')
_ASSERTIONS = {
    'seat': re.compile(r'(?:可以|能|保證)(?:買|訂|搶)到(?:[上中下臥][鋪舖]|火車票|高鐵票|車票)'),
    'fare': re.compile(r'(?:火車票|車票|票價|臥鋪).{0,10}?(?:[¥￥]|人民幣|台幣|CNY)?\s*\d[\d,]*(?:\.\d+)?\s*(?:元|塊)|(?:火車票|車票|票價|臥鋪).{0,8}(?:[¥￥]|人民幣|台幣|CNY)\s*\d'),
    'booking': re.compile(r'(?:可以|能夠|能幫|能協助|已經|已幫|已為|會幫|可由我們|我們可|提供).{0,12}?(?:代[訂購]|[訂買]票|訂.{0,4}?車票)|(?:訂好|已出票)'),
    'inclusion': re.compile(r'(?:票.{0,8}(?:已含|包含在|不在團費|另(?:外)?(?:計費|付費|收費))|團費.{0,8}(?:[包含]|另計).{0,10}票|票[不也都]?含在|^(?:也|並|都)?不?包含在團費)'),
    'connection': re.compile(r'接得上|(?:剛好|保證|肯定|一定|可以|能|會|完全)(?:能|可以|順利|準時)?(?:接上|銜接上|趕上|趕得上)|(?:銜接|轉乘|趕車)沒問題'),
}


def conflicting_claims(text, requested, checks):
    """Never use a draft's words to authorize a service, charge or task."""
    scope = set(requested) | {CHECKS.get(item['kind']) for item in checks}
    if _RAIL.search(text):
        scope.update(_ASSERTIONS)
    elif not requested and not scope.intersection(('booking', 'connection')):
        return set()
    # A separately qualified airline or hotel booking is not rail fulfillment.
    result = set()
    for segment in re.finditer(r'[^。！？，；\n]+', text):
        clause = segment[0]
        if not _RAIL.search(clause) and re.search(r'機票|航班|班機|飯店|酒店|住宿|小費|門票|接機', clause):
            continue
        for topic, pattern in _ASSERTIONS.items():
            if topic not in scope:
                continue
            for match in pattern.finditer(clause):
                if topic == 'booking' and 'seat' in scope and _ASSERTIONS['seat'].fullmatch(match[0]):
                    continue
                if re.search(r'是否|能否|可否|有沒有|還未|尚未', match[0]):
                    continue
                prefix = clause[:match.start()]
                if topic == 'seat' and (re.search(r'若|如果|假設|不確定|沒把握', prefix)
                                        or text.startswith('？', segment.end()) or clause.endswith('?')):
                    continue
                if re.search(r'(?:尚未|未必|不|能否|是否|還要看|待核|無法確認|不能確定|您說的|您估的|您的預算).{0,5}$', prefix):
                    continue
                if re.match(r'(?:團費)?(?:內|裡)?(?:嗎|呢)', clause[match.end():]):
                    continue
                result.add(topic)
    return result


def _owned_topics(text, selected, basis, capabilities):
    """One public answer per service, even when two drafts disagree.

    A typed answer owns that subject. Resolve overlap by message, not by
    interpreting the polarity of every booking/inclusion clause. Unrelated
    advice, questions, and independently priced parts retain their own path.
    """
    owned = set()
    if not text:
        return owned
    # A typed connection owns its timetable, including an uncertain answer.
    # Keep standalone questions, other transport and independent trip facts.
    if 'connection' in selected and not any(q in text for q in ('?', '？')):
        units = [s for s in re.split(r'[。！；\n]', text) if s.strip()]
        if (units and re.search(r'車次|班[表期次]|抵達時間', text)
                and all(_RAIL.search(s) or '車次' in s or '發車' in s for s in units)):
            owned.add('connection')
    if not (selected or basis or capabilities.get('rail_inclusion')) or not _RAIL.search(text):
        return owned
    for unit in re.split(r'[。！\n]', text):
        if not _RAIL.search(unit) or unit.rstrip().endswith(('?', '？')):
            continue
        if '團費' in unit and re.search(r'包含|不含|含票|另計|不在', unit):
            owned.add('inclusion')
        if 'booking' in selected and re.search(r'代[訂購]', unit) and not re.search(r'機票|住宿|飯店|酒店', unit):
            owned.add('booking')
        if 'fare' in selected and '票價' in unit and '機票' not in unit:
            owned.add('fare')
        if 'rail_itinerary' in capabilities and '鐵路' in unit and '第' in unit:
            owned.update(selected.intersection(('inclusion', 'connection')))
    return owned


def project(context, decision, requested, knowledge, log, *, extension=None):
    """Return the public text and its read-time proof. No profile/ownership changes."""
    from app.reception_v3.party_quotes import structured_quote
    from app.reception_v3.route_choice import reply_route
    from app.reception_v3.route_understanding import DecisionContractError
    bundle = context['skills']
    if (bundle.get('market') or context.get('event') != 'customer_message'
            or markets.reply_locale(bundle, context.get('profile'), decision['profile']) != 'zh-Hant'
            or decision['action'] != 'reply' or decision['company_inquiry'] or decision['opt_out']
            or decision['start_introduction'] or decision.get('reference_introduction_route')):
        return None
    topics = {t for t in requested if t in TOPICS} if isinstance(requested, list) else set()
    selected_inclusion = 'inclusion' in topics
    route = reply_route(decision, context.get('profile') or {},
                        decision.get('route_variant') or context.get('route_variant', ''))
    basis = extension_plan.scope(context, route)
    extension = extension if isinstance(extension, list) and basis else []
    repeat = bool(basis and basis['stay'] and 'repeat_stay' in extension)
    if repeat:
        topics.add('stay')
    topics.update(t for t in extension if t in extension_plan.TOPICS and (t != 'stay' or basis['stay']))
    if 'withdraw_stay' in topics:
        if source := extension_plan.withdrawal_source(context, basis):
            basis = dict(basis, withdrawn_by=source)
        else:
            topics.remove('withdraw_stay')
    checks = decision.get('pending_checks') or []
    keep = []
    conflicts = set()
    departure_days = set()
    capabilities = transport_sources.capabilities(knowledge, bundle, route)
    dependencies = extension_plan.dependencies(decision['messages'], basis)
    for index, message in enumerate(decision['messages']):
        draft = message.get('text') or ''
        unsupported = conflicting_claims(draft, topics, checks)
        unsupported.update(dependencies.get(index, ()))
        unsupported.update(_owned_topics(draft, topics, basis, capabilities))
        if not unsupported:
            keep.append(message)
            continue
        if (structured_quote(message) or message.get('budget') or message.get('script_id')
                or message.get('asset_keys') or message.get('material_rule_id')
                or message.get('purpose') != 'reply' or message.get('question_topic')):
            # Never erase a price or let incompatible side effects ride on a
            # discarded claim. Use the existing bounded repair for mixed actions.
            if unsupported.intersection(extension_plan.TOPICS):
                raise DecisionContractError('未核实的续程时间用 extension_reply，保留独立报价和其他答疑。')
            raise DecisionContractError('请把铁路项目放入 rail_reply，独立的报价、素材或问题保留在 messages。')
        if 'connection' in unsupported:
            # The draft is only a selector. Rebuild a matching tour departure
            # from the active catalogue, never a train time from customer text.
            for y, m, d in re.findall(r'(?<!\d)(\d{4})[年/-](\d{1,2})[月/-](\d{1,2})(?!\d)', draft):
                departure_days.add(f'{y}-{int(m):02}-{int(d):02}')
        conflicts.update(unsupported)
    topics.update(conflicts)
    if 'inclusion' in conflicts and basis and any(
            x.get('kind') == 'rail_booking' and x.get('route') == route for x in context.get('open_checks', [])):
        topics.add('booking')
    # Cost coverage belongs to the actual itinerary and quoted product.
    # Whether the draft selected a ticket question has no bearing on scope.
    if 'withdraw_stay' in topics:
        topics.discard('stay')
    elif basis and basis['stay']:
        from app.reception_v3.party_quotes import fare_view
        priced = fare_view(dict(decision, messages=keep))['messages']
        # The normalized draft has an explicit product or inherits the reply
        # route. Actual reference validation / price repair follows projection.
        if any((m.get('route') or route) == route
               and (structured_quote(m) or m.get('budget') == 'tour_with_airfare') for m in priced):
            topics.add('extras')
    brief_stay = ('stay' in topics and not repeat and _answered_stay(context, route, basis, knowledge))
    if brief_stay and (keep or topics != {'stay'}):
        # A new question, answer or fare is sufficient on its own. Suppress
        # just the redundant calculation, never the new subject or the draft.
        topics.remove('stay')
        log['stay_already_delivered'] = True
        brief_stay = False
    if not topics:
        decision['messages'] = keep
        return None
    previous = next((m for m in reversed(context.get('messages') or [])
                     if m.get('direction') == 'outgoing' and not m.get('private')), {})
    prior = extension_plan.delivered(previous, route)
    brief = bool(prior.get('topics') == sorted(topics)
                 and current(prior, previous.get('content'), route, bundle, knowledge,
                             messages=context.get('messages')))
    # A subset can be a follow-up even if the previous card also carried fees.
    # Do not shorten a newly requested booking on the strength of a train notice.
    if 'connection' in topics and not capabilities.get('rail_itinerary'):
        delivered = _answered_rail(context, route, knowledge, include_terms=True)
        if topics.intersection(('connection', 'booking', 'seat')) <= delivered:
            brief = True
            # A volunteered recap should not bury a connection update. The
            # first answer and an explicit repeat still get verified terms.
            if (not selected_inclusion and 'inclusion' in conflicts and 'inclusion' in delivered
                    and capabilities.get('rail_inclusion')):
                topics.discard('inclusion')
    day = next(iter(departure_days)) if len(departure_days) == 1 else None
    if not transport_sources.published_date(bundle, route, day):
        day = None
    text = render(capabilities, topics, brief=brief, departure=day)
    text += extension_plan.render(topics, basis, brief_stay=brief_stay)
    if conflicts:
        log['rail_unverified'] = sorted(conflicts)
    log['rail_topics'] = sorted(topics)
    decision['messages'] = keep
    decision['_rail_reply'] = dict(route=route, topics=sorted(topics), text=text,
                                   route_version=(transport_sources.active_product(bundle, route) or {}).get('version'),
                                   selected=decision.get('route_variant') or context.get('route_variant', ''),
                                   discussion=decision.get('route_choice') == 'recommend',
                                   assistance='booking' in topics and 'rail_assistance' in capabilities)
    if day:
        decision['_rail_reply']['departure'] = day
    if brief:
        decision['_rail_reply']['brief'] = True
    if brief_stay:
        decision['_rail_reply']['brief_stay'] = True
    if topics.intersection(extension_plan.TOPICS):
        decision['_rail_reply']['extension'] = basis
    return text


def current(marker, text, route, bundle, knowledge=None, *, messages=None):
    spec = transport_sources.active_product(bundle, route)
    if (not isinstance(marker, dict) or spec is None or marker.get('route') != route
            or marker.get('route_version') != spec.get('version')
            or marker.get('text') != text or not text or not isinstance(marker.get('topics'), list)
            or not marker['topics'] or not all(t in TOPICS + extension_plan.TOPICS for t in marker['topics'])):
        return False
    topics, basis = marker['topics'], marker.get('extension')
    if set(topics).intersection(extension_plan.TOPICS):
        if (not extension_plan.current(basis, messages, route) or ('stay' in topics and not basis.get('stay'))
                or ('withdraw_stay' in topics) != ('withdrawn_by' in basis)
                or ('withdraw_stay' in topics and 'stay' in topics)):
            return False
    day = marker.get('departure')
    if day and ('connection' not in topics or not transport_sources.published_date(bundle, route, day)):
        return False
    expected = render(transport_sources.capabilities(knowledge, bundle, route), topics,
                      brief=marker.get('brief') is True, departure=day)
    return text == expected + extension_plan.render(topics, basis, brief_stay=marker.get('brief_stay') is True)
