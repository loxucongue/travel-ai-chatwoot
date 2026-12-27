"""Non-exclusive work for an advisor, independent of the conversation owner.

Only a customer source and a service type cross the model boundary. The
advisor queue owns status. No amount, assurance or confirmation is accepted.
"""
from app.reception_v3.contact_policy import fresh_questions


LABELS = {
    'rail_booking': '火車票代訂',
    'ticket_fare': '交通票價',
    'connection': '轉乘銜接',
    'extra_fare': '延伸行程費用',
    'tour_fare': '團費條件',
    'lodging': '住宿安排',
    'service': '額外服務',
}
SCHEMA = {'type': 'array', 'items': {'type': 'object', 'properties': {
    'kind': {'enum': list(LABELS)}, 'message_id': {'type': 'string'}}}}


# The customer may ask about a service without commissioning any work.
# These subjects have no fulfilment action, price, supplier or status field.
SERVICE_TOPICS = {
    'staffing': '接送地點、人員配置及陪同範圍',
    'meals': '哪些餐能安排、餐標和是否含在團費內',
    'lodging': '指定住宿的房況和更換條件',
    'flight': '這段航班能否代訂及當時的機位',
    'partnership': '同業合作方式和當地接待條件',
    'entity': '是否與您提到的旅行社為同一家公司',
    'contact_proof': '您提到的聯絡資料是否確實屬於本公司',
    'payment': '這次團費適用的付款方式及手續費',
    'arrangement': '這項安排能否落實',
}


def _service_scope(context):
    """Expose what the current sources can attest to, independently of the queue."""
    from app.reception_v3.advisor_method import discussion_route
    from app.reception_v3.transport_sources import active_product

    route = discussion_route(context)
    product = active_product(context['skills'], route)
    return {
        'product': route if product else None,
        'supplier_confirmations': [],
        'use': ('通用能力按 service_knowledge 的适用范围回答。区分可协助和已受托、拼团条件和独团拟案。'
                '目录外或改动部分先给规划取舍。客户意向、同业背景、我方旧答和待办均不能证明供应商已同意。'
                '本次仍待核的项目用 service_reply 选主题，铁路问题用 rail_reply。'
                '建议、已知事实和独立问题写 messages，避免两处重复。'),
        'topics': SERVICE_TOPICS,
    }


def attach(task, schema, context):
    """Keep check-only tasks out of the public transcript and customer facts."""
    from app.reception_v3.markets import reply_locale
    if context['skills'].get('market') or reply_locale(context['skills'], context.get('profile')) != 'zh-Hant':
        return
    schema['properties']['pending_checks'] = SCHEMA
    schema['properties']['service_reply'] = {'type': 'array', 'items': {'enum': list(SERVICE_TOPICS)}}
    task['service_scope'] = _service_scope(context)
    task['verification'] = (
        '需落实的具体服务或分项询价可随 reply 提交 pending_checks（kind、客户 message_id），只建待办。'
        '送站不能证明订票或赶得上车。'
        '缺班次的衔接用 connection，group_fare_review 需要另核的团费用 tour_fare。独立问题写 messages；'
        '只有待核实项可留空，系统会说明待核状态。')
    if pending := context.get('open_checks'):
        task['outstanding'] = pending
        task['continuation'] = (
            '同一项目的历史条件以最后更正为准。客户催报价时，对相关项复用原 kind 和 message_id，'
            '分别交代已有团费和未确认的交通、延伸段。客户补充条件时用新消息更新原待办，'
            '只说明变化，不重复邀联或承诺后续联系。不相关时不提。')


def service_reply(context, decision, raw, log):
    """Render only the selected unknowns. Never turn a reply into a task or a receipt."""
    from app.reception_v3.markets import reply_locale

    if (not isinstance(raw, list) or decision['action'] != 'reply' or decision.get('opt_out')
            or context['skills'].get('market') or context.get('state', {}).get('handoff')
            or reply_locale(context['skills'], context.get('profile'), decision.get('profile')) != 'zh-Hant'
            or not fresh_questions(context)):
        return None
    topics = list(dict.fromkeys(t for t in raw if isinstance(t, str) and t in SERVICE_TOPICS))
    if len(topics) > 1 and 'arrangement' in topics:
        topics.remove('arrangement')
    if not topics:
        return None
    log['service_topics'] = topics
    subjects = '、'.join(SERVICE_TOPICS[t] for t in topics)
    answer = subjects + ('，都還要另外核對。' if len(topics) > 1 else '，還要另外核對。')
    if any(m.get('text') == answer for m in decision['messages']):
        return None
    # Only shorten a status-only follow-up to the same unresolved request.
    # A new enquiry about the same type of service still gets the full scope.
    existing = {(x['kind'], x['message_id']) for x in context.get('open_checks', [])}
    if not decision['messages'] and any((x['kind'], x['message_id']) in existing
                                        for x in decision.get('pending_checks', [])):
        from app.reception_v3.consultation import _short_reply
        _, previous = _short_reply(context)
        if (previous.get('direction') == 'outgoing' and previous.get('content') == answer
                and previous.get('status') in ('read', 'delivered', 'simulated_delivered')):
            return '我這裡還沒有新的確認資料。'
    return answer


def eligible(context, raw):
    """Ignore malformed secondary actions without replaying a valid reply."""
    if (not isinstance(raw, list) or context.get('event') != 'customer_message'
            or context.get('skills', {}).get('market') or context.get('state', {}).get('handoff')):
        return []
    incoming = [m['id'] for m in fresh_questions(context) if m.get('id')
                and m.get('content') and not m.get('attachments')]
    if not incoming:
        return []
    existing = {(x['kind'], x['message_id']) for x in context.get('open_checks', [])}
    accepted = []
    for candidate in raw[:12]:
        if not isinstance(candidate, dict) or candidate.keys() - {'kind', 'message_id'}:
            continue
        kind = candidate.get('kind')
        key = candidate.get('message_id', incoming[0] if len(incoming) == 1 else None)
        if not isinstance(kind, str) or kind not in LABELS or not isinstance(key, str):
            continue
        item = {'kind': kind, 'message_id': key}
        if (key in incoming or (kind, key) in existing) and item not in accepted:
            accepted.append(item)
    return accepted


def notice(items):
    labels = '、'.join(dict.fromkeys(LABELS[x['kind']] for x in items))
    return f'{labels}還需要顧問核實，目前尚未確認。'


def retain_after_review(context, decision, raw, log):
    """An unsupported ownership change does not invalidate a separate service check.

    Reuse only the currently authorized question. A refusal, a conditional
    mandate or a stale citation cannot create work. Never splice model text.
    """
    from app.reception_v3.markets import reply_locale
    from app.reception_v3.runtime import Message

    if (log.get('requested_evidence') != 'unsubstantiated' or decision['action'] != 'reply'
            or decision.get('opt_out') or context.get('state', {}).get('opt_out')
            or reply_locale(context['skills'], context.get('profile'), decision.get('profile')) != 'zh-Hant'):
        return
    current = {m.get('id') for m in fresh_questions(context)}
    checks = [c for c in eligible(context, raw) if c['message_id'] in current]
    if not checks:
        return
    if decision['reason'] == 'requested_pending_check':
        # This came from our generic recovery, not the customer's independent answer.
        decision['messages'] = [Message(text=notice(checks), include_itinerary=False).model_dump()]
    elif decision['reason'] == 'requested_independent_answer':
        if needs_notice(decision, checks, context):
            decision['messages'].append(Message(text=notice(checks), include_itinerary=False).model_dump())
    else:
        return
    decision['pending_checks'] = checks
    log['pending_checks_retained'] = len(checks)


def needs_notice(decision, items, context, *, service_topics=()):
    """Retain an explicit scope boundary for a quote or a status-only reply.

    A colleague's pending assignment is not a customer-facing message.
    Do not attach a repeated queue receipt to every change of dates.
    """
    # The selected service answer already describes these unknowns. Retain
    # a separate notice if the quote has other, uncovered price conditions.
    covered = {'lodging' if t == 'lodging' else 'service' for t in service_topics}
    if covered and all(x['kind'] in covered for x in items):
        return False
    messages = decision['messages']
    if any(m.get('budget') or m.get('is_trip_quote') or m.get('quote_options') or m.get('script_id')
           for m in messages):
        return True
    if not any(m.get('purpose') == 'reply' and m.get('text', '').strip() for m in messages):
        return True
    existing = {(x['kind'], x['message_id']) for x in context.get('open_checks', [])}
    return any((x['kind'], x['message_id']) in existing for x in items)
