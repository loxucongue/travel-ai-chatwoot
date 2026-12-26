# A priced tool call, an offer composed for delivery, and a confirmed outbound
# amount are distinct. Only the last one can close an unanswered fare request.
def fare_amounts(text):
    from app.reception_v3.seasonal_quotes import trip_quote_amounts
    # Normalize only separators between digit groups. The legacy label matcher
    # can otherwise read "¥ 9,480 /人" as a 9 followed by punctuation.
    normalized = re.sub(r'(?<=\d)[,，](?=\d{3}(?!\d))', '', text or '').replace('／', '/')
    return {v for v in trip_quote_amounts(normalized) if v >= 1000}


def fare_lead(text):
    # Check the shape of an unfinished *outgoing* offer, never infer intent
    # from the customer's use of a word like "price".
    return bool(re.search(
        r'(?:以下|如下|先給您|先给您|先提供|參考|参考|每[人位]|[團团][費费]|[報报][價价])'
        r'[^。！？?\n]{0,60}[：:]\s*$', text or '') and re.search(
        r'(?:[團团][費费]|[費费]用|[報报優惠优][價价]|[價价]格|算[預预]算|每人[價价])'
        r'[^。！？?\n]{0,50}[：:]\s*$', text or '')
        and not re.search(r'房差|機票|机票|小費|小费|自費|自费|包含|不含|明細|明细|項目|项目', (text or '')[-58:]))


def fare_reference(text):
    return bool(re.search(r'(?:上述|上面|前面|剛才|剛剛|刚才|之前|先前).{0,14}(?:優惠價|优惠价|[報报][價价]|'
                          r'[價价]格|[團团][費费]|[金數数]額)|(?:已[經经]?|剛|刚)[報报]過?[價价]', text or ''))


def fare_route(context, decision=None):
    decision = decision or {}
    if decision.get('route_choice') == 'recommend':
        from app.reception_v3.route_choice import reply_route
        return reply_route(decision, context.get('profile'))
    return (decision.get('route_variant') or (decision.get('profile') or {}).get('discussion_route')
            or (context.get('route_understanding') or {}).get('selected_route')
            or (context.get('profile') or {}).get('discussion_route') or context.get('route_variant') or '')


def delivered_fare(messages, route, since=None):
    active = not since
    for m in messages:
        if m.get('id') == since:
            active = True
        if (not active or m.get('direction') != 'outgoing' or m.get('private') or m.get('status') not in DELIVERED
                or m.get('proactive') or not fare_amounts(m.get('content'))):
            continue
        if m.get('fare_route') == route or (not m.get('fare_route') and
                m.get('route_variant') == route and (m.get('post_quote_minutes') or m.get('is_trip_quote'))):
            return True
    return False


def outstanding_fare(context):
    state = context.get('state') or {}
    owed = state.get('pending_fare') or {}
    if not owed.get('route') or not owed.get('request_id') or state.get('handoff') or state.get('opt_out') or state.get('human_followup'):
        return None
    route = owed['route']
    if fare_route(context) != route or route not in context['skills']['routes']:
        return None
    u = context.get('route_understanding') or {}
    incoming = next((m.get('content') or '' for m in reversed(context['messages'])
                     if m.get('direction') == 'incoming' and not m.get('private')), '')
    if re.search(r'(?:先不|暫不|暂不|不用|不要|不必|無需|无需).{0,6}(?:[報报][價价]|[價价][格錢钱]|[團团][費费])', incoming):
        return None
    discussed = set(u.get('discussed_routes') or [])
    if u.get('intent') in ('decline', 'reject', 'switch') or (discussed and route not in discussed):
        return None
    if not any(m.get('id') == owed['request_id'] and m.get('direction') == 'incoming' for m in context['messages']):
        return None
    return owed


def fare_focus(context):
    if context.get('event') != 'customer_message' or not outstanding_fare(context):
        return ''
    return ('\n本對話有尚未送達的行程團費。核價成功、草稿、邀聯和「以下是報價」都不算已報。'
            '先回答新問題，再完成仍適用的詢價；補充偏好或致謝不等於取消。按最新需求重新核價，'
            '人數或時間不足時問一個缺項，不沿用舊金額。拒絕、改線、人工接管時尊重新意願。')


_FARE_NOTES = {'price_policy', 'price_reference', 'price_deferral'}


def _fare_identifiers(message):
    key = message.get('script_id') or ''
    return ([key] if key.startswith('price') and key not in _FARE_NOTES else []) + (message.get('quote_options') or [])


def _fare_catalog(spec):
    return {m['id']: m for m in spec.get('scripts', []) if m.get('status') == 'active'}


def _fare_evidence(context, route, checks, prepared):
    """Recheck only the date window of a recommendation with no selected route yet."""
    current = (checks.get(route) or {}).get('result')
    if current or prepared:
        return current or {}
    prior = (context.get('profile') or {}).get('_offered_departure_check') or {}
    when = (context.get('route_understanding') or {}).get('travel_time') or {}
    if (when.get('start') or prior.get('route') != route or not prior.get('start')
            or not prior.get('end') or (prior.get('result') or {}).get('status') != 'quoted'):
        return {}
    from app.reception_v3.seasonal_quotes import departure_quote
    return departure_quote(context['skills'], route, prior['start'], prior['end'], context['now'],
        party_size=prior.get('party_size'), group_type=prior.get('group_type') or 'undecided',
        traveler_profile=context.get('profile'))


def _fare_group_error(spec, ids, text, result, prepared=None):
    """Bind each amount to its own headcount and mode, not just the set of all prices."""
    catalog = _fare_catalog(spec)
    amounts = fare_amounts(text)
    if amounts and ids and all(k in catalog for k in ids):
        expected = set().union(*(fare_amounts(catalog[k].get('answer_text')) for k in ids))
        if expected and expected != amounts:
            return '文字團費與引用價格不同。請重新核價並使用對應報價引用，text留空。'
    policy = (spec.get('seasonal_pricing') or {}).get('group_pricing')
    if not policy:
        return ''
    rows = [catalog[k] for k in ids if k in catalog and k.startswith('price_group_')]
    valid = {opt['quote_script_id'] for opt in result.get('options') or []}
    ranges = (prepared or {}).get('periods') or []
    if ranges and not result:
        valid = {opt['quote_script_id'] for period in ranges for opt in period.get('options', [])}
    if result.get('status') == 'quoted' and result.get('price_kind') == 'reference':
        prefix = f"price_group_{result['price_cny']}_"
        valid = {k for k in catalog if k.startswith(prefix)}
    if rows and (valid or ranges or result.get('status')) and not set(ids).issubset(valid):
        return '引用與本次核價人數、團型或季節不符，請按本次options重新核對。'
    if not ids and amounts and valid:
        if len(amounts) > 1 or re.search(r'\d+\s*[人位]\s*(?:拼[團团]|[獨独]立成[團团]|[獨独][團团]|包[團团])', text):
            return '分人數或團型報價請用本次核價的quote_script_id引用，勿在文字中手寫多個報價；條件另用文字。'
        if not amounts.issubset({catalog[k]['price_cny'] for k in valid if k in catalog}):
            return '金額與核定團費不同，請重新核價後引用核價結果。'
    if not ids and amounts and re.search(r'(?:[6６六]\s*[位人]\s*拼[團团]|[4-6四五六]\s*[位人]\s*(?:[獨独]立|包[團团]))', text):
        return '請用核定的團型與人數引用，不把拼團價與獨團價寫在自由文字中。'
    if not rows:
        return ''
    if len(rows) != len(ids) or len(set(ids)) != len(ids):
        return '不可混合或重複團型報價引用。'
    mode = {'shared': '拼團', 'private': '獨團'}
    for row in rows:
        count, group = row['party_size_min'], row['quote_group_type']
        if group not in mode or (count >= policy['private_from'] and group != 'private'):
            return '請重新核對人數和團型。'
    if not text or (len(rows) == 1 and text.strip() == rows[0]['answer_text'].strip()):
        return ''
    if not amounts and fare_lead(text):
        return ''
    if amounts:
        from app.reception_v3.party_quotes import comparison_text
        if text.strip() == comparison_text(spec, ids).strip():
            return ''
    return '每種人數與團型都由系統按核價引用輸出。日期及包含項另放一條，報價引用的text留空。'


def _fare_recover(context, decision, route, check, lead, messages):
    """Create one missing *reference* only for a single current verified period.

    Recheck all applicable alternatives using the same product, travel window,
    current traveler facts and price scripts. Never synthesize a final group size.
    """
    from app.reception_v3.seasonal_quotes import departure_quote
    result = check.get('result') or {}
    spec = context['skills']['routes'][route]
    policy = (spec.get('seasonal_pricing') or {}).get('group_pricing') or {}
    profile = {**context.get('profile', {}), **decision.get('profile', {})}
    when = (context.get('route_understanding') or {}).get('travel_time') or {}
    if (not policy or result.get('status') != 'quoted' or result.get('price_kind') != 'reference'
            or not result.get('price_cny') or not check.get('start') or not check.get('end')
            or when.get('quote_party_sizes') or when.get('group_type') in ('private','shared')
            or profile.get('group_type') in ('private','shared') or any(profile.get(k) for k in PARTY_FIELDS)
            or check.get('group_type') not in ('undecided', None) or check.get('party_size')
            or decision.get('start_introduction') or decision.get('party_evidence')
            or lead is None or lead.get('asset_keys') or lead.get('material_rule_id') or lead.get('script_id')):
        return False
    ids = []
    catalog = _fare_catalog(spec)
    counts = sorted(int(n) for n in policy['discounts_per_person'])
    if not counts:
        return False
    for count in counts:
        kind = 'private' if count >= policy['private_from'] else 'shared'
        verified = departure_quote(context['skills'], route, check['start'], check['end'], context['now'],
                                   party_size=count, group_type=kind, traveler_profile=profile)
        options = verified.get('options') or []
        if verified.get('status') != 'quoted' or len(options) != 1:
            return False
        option = options[0]
        key = option['quote_script_id']
        row = catalog.get(key) or {}
        if (row.get('price_cny') != option['price_cny'] or row.get('party_size_min') != count
                or row.get('quote_group_type') != kind or verified.get('base_price_cny') != result['price_cny']):
            return False
        ids.append(key)
    # A separate structural reference preserves the original lead and the customer's other answers.
    messages.insert(messages.index(lead)+1, {**lead, 'text':'', 'route':route, 'script_id':'',
                    'quote_options':ids, 'purpose':'reply', 'is_trip_quote':True, 'question_topic':'',
                    'include_itinerary':False, 'alternative_offer_route':'','alternative_source_message_id':''})
    return True


def fare_contract(context, decision, checks, log, prepared=None):
    """Quality retry on a broken offer; leave unpriced calendar and advice turns alone."""
    if (context.get('event') not in ('customer_message','introduction_completed') or
            decision.get('action') != 'reply' or decision.get('opt_out') or decision.get('company_inquiry')):
        return ''
    from app.reception_v3.message_references import message_route
    route = fare_route(context, decision)
    routes = context['skills']['routes']
    messages = decision.get('messages') or []
    u = context.get('route_understanding') or {}
    asks = 'price' in (u.get('answer_topics') or [])
    owed = outstanding_fare(context)
    pending = bool(owed and owed['route'] == route)
    scoped = set()
    lead = None
    for m in messages:
        ids, text = _fare_identifiers(m), m.get('text') or ''
        key = m.get('script_id') or ''
        if key in _FARE_NOTES and not text:
            spec = routes.get(message_route(context['skills'], m, route)) or {}
            source = ((spec.get('groups') or {}).get(key) or {}).get('text', '')
            if key == 'price_policy' or 'pricing_evidence' in source or 'quote_options' in source:
                return '內部核價說明不可直接傳給客戶。請用對客文字答覆，報價用實際團費引用。'
        if ids or fare_amounts(text):
            actual = message_route(context['skills'], m, route)
            spec = routes.get(actual) or {}
            if m.get('quote_options'):
                catalog = _fare_catalog(spec)
                if any(k not in catalog or not catalog[k].get('quote_group_type') for k in ids):
                    return 'quote_options 只能引用本線已核對的人數與團型方案。'
            evidence = prepared if (prepared or {}).get('route') == actual else None
            current = (_fare_evidence(context, actual, checks, evidence) if
                       (spec.get('seasonal_pricing') or {}).get('group_pricing') else {})
            error = _fare_group_error(spec, ids, text, current, evidence)
            if error:
                return error
        if ids:
            if m.get('quote_options') and m.get('script_id'):
                return '報價引用請在script_id與quote_options中擇一。'
            if text and not fare_amounts(text) and not fare_lead(text):
                return '分開列出說明與報價。引用價格的那條text留空，避免文字蓋住金額。'
            scoped.add(actual)
        if fare_amounts(text) and (asks or pending or lead or m.get('is_trip_quote') or '團費' in text or '優惠價' in text):
            scoped.add(m.get('route') or route)
        if not fare_amounts(text) and fare_lead(text):
            if lead:
                return '一次只用一個報價前言，與相應的金額一起提供。'
            lead = m
    if route not in routes:
        return '請選明確線路並引用實際團費，或先詢問缺少的條件。' if lead and not scoped else ''
    parts = [m.get('text') or '' for m in messages]
    if lead and not scoped:
        check = checks.get(route) or {}
        if (lead.get('route') or route) == route and _fare_recover(context, decision, route, check, lead, messages):
            log['fare_recovery'] = 'verified_size_options'
            scoped.add(route)
        else:
            return '報價有開頭卻缺金額。請按當次核價引用完整報價。無法核價時直接問缺項或說明待確認，不輸出報價前言。'
    if lead and not _fare_identifiers(lead):
        after = next((m for m in messages[messages.index(lead)+1:] if m.get('text') or m.get('script_id') or m.get('quote_options')), {})
        if (not (_fare_identifiers(after) or fare_amounts(after.get('text')))
                or (lead.get('route') or route) != (after.get('route') or route)):
            return '請把報價前言和同一條線路的實際金額放在一起。'
    already = delivered_fare(context['messages'], route)
    # Legacy confirmed bubbles didn't always store a route. Don't force a correction on
    # ambiguous history. This evidence cannot settle a new or interrupted fare.
    legacy = not pending and any(m.get('direction') == 'outgoing' and not m.get('private')
        and not (m.get('fare_route') or m.get('route_variant')) and m.get('status') in DELIVERED
        and m.get('post_quote_minutes') and fare_amounts(m.get('content')) for m in context['messages'])
    already = (already and not pending) or legacy
    if not scoped and (asks or pending) and not already and any(fare_reference(text) for text in parts):
        return '尚無本線已送達的報價。不可說已報或沿用上方金額；請核價後補報或問缺項。'
    clarification = any(m.get('question_topic') in ('party','departure') or
        re.search(r'(?:幾月|哪個月|幾位|幾人|哪一年|出發日|何時出發|出發時間|想幾月|哪一個月|拼團還是包團)[^。！？?]{0,32}[？?]', t)
        for m,t in zip(messages, parts))
    result = (checks.get(route) or {}).get('result') or {}
    incoming = next((m for m in reversed(context['messages']) if m.get('direction')=='incoming'
                    and not m.get('private')), {})
    question = incoming.get('content') or ''
    ancillary = re.search(r'房差|[機机]票|小[費费]|自[費费]|背夫|[馬马]匹|[車车]票|升[級级]|[賠赔][償偿]|有包含', question)
    needs_price = asks and not ancillary and re.search(
        r'多少[錢钱]|[費费]用多少|算出[價价]格|請[報报][價价]|每[人位]多少|算[預预]算|[團团][費费]多少', question)
    if not scoped and not already and not clarification and result.get('status') in (None,'quoted'):
        invitation = any(m.get('purpose') == 'contact_invitation' for m in messages)
        if (pending and invitation and not u.get('has_question')) or (
                needs_price and result.get('status') == 'quoted' and not decision.get('start_introduction')):
            return '請先處理未完成的團費詢問，按最新情況重新核價、補報或確認缺項。不要用邀聯取代答覆。'
    if route in scoped:
        log['fare_offer_route'] = route
    if scoped or asks or pending:
        if (incoming.get('id') and (not scoped or route in scoped) and (not already or scoped or pending)
                and (scoped or (pending and result.get('status') in (None, 'quoted')) or (needs_price and clarification))):
            log['fare_request'] = dict(route=route, request_id=owed['request_id'] if pending else incoming['id'])
    return ''
