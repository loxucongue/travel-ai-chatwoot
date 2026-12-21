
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

