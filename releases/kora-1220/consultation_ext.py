
# Exact replies to a delivered party question, including a burst of messages
# ending with the count. Never infer the party from a product or an estimate.
def answered_party(context):
    if context.get('event') != 'customer_message':
        return None
    pending = context.get('buffered_questions') or []
    if not pending or not isinstance(pending[-1], dict):
        return None
    last = pending[-1]
    messages = [m for m in context.get('messages', []) if not m.get('private')]
    if not messages or not last.get('id') or messages[-1].get('id') != last['id']:
        return None
    m = messages[-1]
    quote = (m.get('content') or '').strip()
    if m.get('direction') != 'incoming' or quote != (last.get('content') or '').strip():
        return None
    if not re.fullmatch(r'(?:[1-9１-９][0-9０-９]?|[一二兩两三四五六七八九十])\s*(?:位|人)[。！!~～]*', quote):
        return None
    count = explicit_size(quote)
    if not count:
        return None
    # Do not collapse separate subgroups, estimates, or conditional enquiries.
    for prior in reversed(messages[:-1]):
        if prior.get('direction') == 'outgoing':
            if prior.get('status') not in DELIVERED:
                continue
            if re.search(r'長輩|长辈|兒童|儿童|歲|岁|小孩|單房|单房|素食|護照|护照', prior.get('content') or ''):
                break
            if prior.get('question_topic') == 'party' or (
                    prior.get('content_type') == 'input_select' and
                    re.search(r'幾位|幾人|几位|几人', prior.get('content') or '')):
                return count, {'quote': quote, 'message_id': m['id']}
            break
        if re.search(r'如果|假[如設设]|例如|比方|不確定|不确定|未定|大人|小孩|[位人]|分開|分开|可能|大概|假若|要是|比如|長輩|长辈|朋友|還有|还有', prior.get('content') or ''):
            break
    return None


def party_contract(decision, context):
    profile = context.get('profile') or {}
    fresh = answered_party(context)
    known = profile.get('party_size') and (profile.get('_party_evidence') or {}).get('kind') == 'actual'
    if fresh and decision.get('action') == 'reply':
        count, citation = fresh
        changes = decision.setdefault('profile', {})
        if changes.get('party_size') not in (None, count) or any(changes.get(k) for k in PARTY_FIELDS[1:]):
            return '請依客人最新的人數回答更新同行人數，勿沿用舊人數或預估範圍。'
        changes['party_size'] = count
        decision['party_evidence'] = dict(kind='actual', **citation)
        others = [n for n in decision.get('need_evidence', []) if n['topic'] != 'party']
        if len(others) < 8:
            decision['need_evidence'] = others + [dict(topic='party', status='known', **citation)]
    elif not known or context.get('event') not in ('interaction_due', 'customer_message'):
        return
    elif any(k in decision.get('profile', {}) for k in PARTY_FIELDS) or any(
            n['topic']=='party' and n['status']!='known' for n in decision.get('need_evidence', [])):
        return
    for part in decision.get('messages', []):
        if not fresh and part.get('question_topic') != 'party':
            continue
        if re.search(r'(?:這次|这次|這趟|这趟|您們|你們|你们|您们|預計|预计|總共|总共|請問|请问|大概|一共|會有|会有|有)\s*(?:是|有|會有|会有)?\s*(?:幾位|幾人|几位|几人|多少人)(?:一起|同行|出發|出发|參加|参加|去|來|来|呢|呀|嗎|吗|[？?])', part.get('text') or ''):
            return '客戶已明確回答同行總人數，保留本輪答疑，不要再追問總人數。需要互動時另選未知話題。'



def ali_intro(context):
    """True only for an ordinary, unsolicited wrap-up of the Ali introduction."""
    route = 'tibet_ali_15d'
    if (context.get('event') != 'introduction_completed' or context.get('route_variant') != route
            or context.get('buffered_questions')):
        return False
    state, profile = context.get('state') or {}, context.get('profile') or {}
    product = (context.get('skills') or {}).get('routes', {}).get(route, {})
    if not product or (state.get('introduction_route') or route) != route:
        return False
    if any(state.get(k) for k in ('human_followup','handoff','opt_out','lead_assist','post_quote_pending',
                                  'handoff_after_plan','appointment_pending','route_checkpoint')):
        return False
    if (profile.get('group_type') == 'private' or profile.get('guest_segment') in ('custom','experienced')
            or profile.get('fitness_review') == 'needed' or profile.get('contact_value')
            or profile.get('contact_status') in ('captured','provided','self_reported_added','attachment_pending_verification')):
        return False
    size = profile.get('party_size') or profile.get('party_size_min')
    minimum = (product.get('large_party') or {}).get('minimum', 6)
    return not isinstance(size, int) or size < minimum


def ali_intake(context):
    """Only the successfully delivered party selector for this route counts."""
    spec = context['skills']['routes']['tibet_ali_15d'].get('intake') or {}
    if spec.get('field') != 'party_size' or not spec.get('question'):
        return None
    return next((m['id'] for m in reversed(context.get('messages', []))
        if m.get('direction') == 'outgoing' and m.get('status') in DELIVERED
        and not m.get('private') and m.get('content_type') == 'input_select'
        and m.get('id') and m.get('content') == spec['question']), None)


def ali_intro_contract(decision, context):
    # A nonessential wrap-up must not generate an early fitness timer.
    # Use the existing one-repair protocol. If repair fails the optional
    # wrap-up can be skipped, without retrying a real customer request.
    if not ali_intro(context) or decision.get('action') not in ('reply','wait'):
        return
    if any(decision.get(k) for k in ('handoff_reason','opt_out','stop_followup','notify_contact','start_introduction')):
        return
    parts = decision.get('messages', [])
    if (decision.get('followup_checkpoint') in ('quote_wait','contact_wait')
            or any(m.get('is_trip_quote') or m.get('purpose')=='contact_invitation' for m in parts)):
        return
    from app.reception_v3.route_understanding import DecisionContractError
    if (decision.get('followup_checkpoint','').startswith('fitness_')
            or any(re.search(r'(?:體能|体能|65\s*[歲岁]|幾歲|几岁|年齡|年龄)[^。！？?\n]{0,28}[?？嗎吗呢]|(?:平時|平时|平常|有沒有|有没有|習慣|习惯).{0,8}(?:健走|爬山|運動|运动|登山)|(?:健走|爬山|運動|运动|登山).{0,6}(?:習慣|习惯|經驗|经验)', m.get('text') or '') for m in parts)):
        raise DecisionContractError('普通拼團剛介紹完，接著聊興趣或出行意向，別做體能年齡調查。用month_wait；無合適話題可wait。')
    if ali_intake(context) and any(m.get('question_topic')=='party' or re.search(
            r'(?:預計|预计|總共|总共|這次|这次|這趟|这趟|請問|请问|有)\s*(?:幾位|几位|幾人|几人|多少人)(?:一起|同行|去|出發|出发|呢|嗎|吗|[？?])',
            m.get('text') or '') for m in parts):
        raise DecisionContractError('已成功送出同行人數選單，請換一個感興趣的話題，不要再問總人數。')

