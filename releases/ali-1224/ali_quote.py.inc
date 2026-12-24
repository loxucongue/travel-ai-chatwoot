# Structured Ali quotes. The model chooses a reference, never the fare or entitlements.
_ALI_ID = 'tibet_ali_15d'
_ALI_FROM = 'price_ali_from'


def _ali_collect(checked, check):
    """Keep *each* checked month of a comparison, only for this generation."""
    if check.get('route') == _ALI_ID:
        checked[(check['start'], check['end'])] = check


def _ali_relevant(context):
    if context.get('event') != 'customer_message':
        return False
    u = context.get('route_understanding') or {}
    routes = context['skills']['routes']
    return (_ALI_ID in routes and (routes[_ALI_ID].get('seasonal_pricing') or {}).get('schedule_mode') == 'fixed_dates'
            and (_ALI_ID in (u.get('selected_route'), context.get('route_variant'),
                             (context.get('profile') or {}).get('discussion_route'))
                 or _ALI_ID in (u.get('discussed_routes') or [])))


def _ali_pricing_hint(context, checked):
    if not _ali_relevant(context):
        return ''
    evidence = [v['result']['script_id'] for v in checked.values() if v['result'].get('status') == 'quoted']
    return ('\n阿里15天僅當客人問團費或補齊待報價條件才報價。廣告標題不是選月。'
            '未定月問費用，按阿里專屬規則用單條script_id="price_ali_from"，text留空，is_trip_quote=true，'
            '卡片會自帶適用月份、每月出發日、拼團起價、含與不含，初次詢價時也會追問月份。單問費用只用卡片，不另列團期或追問。'
            '已知月份先核價，quoted用返回的price_XX；客人明確比較月份時逐月核價，再用一條quote_options列已核實的ID。'
            '這些引用會按月顯示價目和含不含，勿在text手寫金額或逐日列價。'
            '只問團期不報價；一般說明用每月規律，明確問某日、列日期或問幾號才另答日期。未公布的特殊日請顧問核實。'
            '獨團、訂製、超額、未開放不套用起價。保留單房差及5、10月條件。已介紹車房不用重播。'
            'profile.departure_window只填客人原話字串，勿填物件。'
            + (f'已核准引用 {", ".join(evidence)}。單問月價或比較月價時，只送引用即可，'
               '不另加某月某日出發的開頭、說明或結尾。明確問幾號才另答日期。' if evidence else ''))


def _ali_quote_rows(context, checked, decision, reference):
    """Bound a reference to eligible departures, never turn ask_date into a final quote."""
    from datetime import date
    profile = context.get('profile') or {}
    updates = decision.get('profile') or {}
    travel = (context.get('route_understanding') or {}).get('travel_time') or {}
    count = profile.get('party_size') or profile.get('party_size_min')
    if (profile.get('group_type') == 'private' or travel.get('group_type') == 'private'
            or updates.get('group_type') == 'private' or (updates.get('guest_segment') or profile.get('guest_segment')) == 'custom'
            or any(c.get('group_type') == 'private' for c in checked.values())
            or any(type(n) is int and n > 6 for n in (count, updates.get('party_size'), updates.get('party_size_min')))):
        raise ValueError('非本線拼團條件，請顧問核實，不引用拼團價。')
    # A checked price is not proof of a chosen month. In particular, the tool may
    # have looked up an example from the advertising title on an open price question.
    button_only_dates = (context.get('product_title_message_ids') and not travel.get('start')
                         and not profile.get('departure_date_start')
                         and not profile.get('departure_window') and not profile.get('_departure_check')
                         and not any(mentions_departure_time(m.get('content') or '')
                                     for m in context.get('messages', []) if m.get('direction') == 'incoming'
                                     and not m.get('private') and m.get('id') not in context['product_title_message_ids']))
    if not reference:
        if button_only_dates:
            raise ValueError('不能把廣告月份當作已選團期。客人只問費用時用price_ali_from。')
        return {a['script_id']: a for check in checked.values()
                if (a := check['result']).get('status') == 'quoted' and a.get('script_id')}
    if travel.get('start') or profile.get('departure_date_start') or profile.get('departure_window') or (not button_only_dates and any(
            c['result'].get('status') != 'ask_date' or len(c['result'].get('departure_examples', [])) < 2
            for c in checked.values())):
        raise ValueError('有明確日期或已有核價結果，不套通用起價。核完月份用quoted返回的ID，不能報價則只說待確認。')
    rows = {}
    policy = context['skills']['routes'][_ALI_ID]['seasonal_pricing']
    for entry in policy['departures']:
        day = date.fromisoformat(entry['date'])
        if not 6 <= day.month <= 9:
            continue
        result = departure_quote(context['skills'], _ALI_ID, entry['date'], entry['date'], context['now'],
                                 party_size=count, group_type='shared', traveler_profile=profile)
        if result.get('status') == 'quoted':
            rows[result['script_id']] = result
    return rows


def _ali_render(context, rows, keys, reference):
    from datetime import date
    spec = context['skills']['routes'][_ALI_ID]
    catalog = {s['id']: s['answer_text'] for s in spec['scripts'] if s.get('status') == 'active'}
    chosen = list(rows) if reference else list(dict.fromkeys(keys))
    if not chosen or any(k not in rows or k not in catalog for k in chosen):
        raise ValueError('缺少適用的已核價資料。請逐月查get_departure_quote，只有quoted才用返回的ID，月份未知可用price_ali_from。')
    components = set()
    prices = []
    for key in chosen:
        row = rows[key]
        day = date.fromisoformat(row['departure_start'])
        amount = row['price_cny']
        lines = [line.strip() for line in catalog[key].splitlines() if line.strip()]
        if (len(lines) != 5 or lines[1] != f'出發日：{day.year}/{day.month}/{day.day}'
                or not lines[2].startswith(f'4–6人精緻小團：人民幣¥{amount:,}/人（')
                or not lines[3].startswith('包含：') or not lines[4].startswith('不含：')):
            raise ValueError('阿里核價與模板不一致，請交顧問確認。')
        components.add((lines[0], lines[2].split('/人', 1)[1], lines[3], lines[4]))
        prices.append((day, amount))
    prices.sort()
    if len(components) != 1:
        raise ValueError('不同條件不可合併，請分開核對。')
    title, room, includes, excludes = components.pop()
    includes = includes.replace('、轉山接駁車、', '、轉山兩段接駁車、')
    if reference:
        first = prices[0][0]
        if any(d.year != first.year or d.day != first.day or d.month != first.month+i
               for i, (d, _) in enumerate(prices)):
            raise ValueError('目前無可合併的連續參考團期，請先問月份。')
        label = f'{first.year}年{first.month}～{prices[-1][0].month}月，每月{first.day}號出發'
        if len(prices) == 1:
            label = f'{first.year}年{first.month}月拼團參考'
        fee = min(v for _, v in prices)
        body = f'{label}\n4～6人拼團，人民幣¥{fee:,}起／人{room}'
    else:
        # Near-season dates have separate attendance and weather conditions; retain them.
        def label(d):
            return f'{d.year}年{d.month}月' + (f'{d.day}日' if d.month not in range(6, 10) else '')
        body = '4～6人拼團' + room + '\n' + '\n'.join(
            f'{label(d)}　人民幣¥{v:,}／人' for d, v in prices)
    return '\n'.join((title, body, includes, excludes))


def _ali_month_prompt(context, decision):
    """Optional closing line for a stand-alone reference card, only on first enquiry."""
    if (len(decision['messages']) != 1 or decision.get('opt_out') or decision.get('stop_followup')
            or decision.get('notify_contact') or decision.get('handoff_reason')):
        return False
    profile = context.get('profile') or {}
    if (profile.get('contact_capture_declined') or profile.get('contact_value')
            or 'departure' in (profile.get('_consultation_asked') or {})):
        return False
    for item in context.get('messages', []):
        if (item.get('direction') == 'outgoing' and not item.get('private')
                and item.get('status') in consultation.DELIVERED
                and (item.get('question_topic') == 'departure' or item.get('post_quote_minutes')
                     or item.get('contact_invitation'))):
            return False
    import re
    latest = '\n'.join(str(m.get('content') or '') for m in context.get('buffered_questions', []))
    return bool(latest and not re.search(r'只想|只要|只需|別問|别问|不(?:要|用|想|必|需要).{0,6}(?:問|问|聯絡|联系|介紹|介绍)', latest))


def _ali_resolve_quotes(decision, context, checked):
    """Render only selected empty price slots; never overwrite free-form answers."""
    if decision.get('action') != 'reply' or context.get('event') != 'customer_message':
        return
    import re
    from app.reception_v3.route_choice import reply_route
    from app.reception_v3.message_references import message_route
    from app.reception_v3.route_understanding import DecisionContractError
    route = reply_route(decision, context.get('profile'), context.get('route_variant', ''))
    spec = context['skills']['routes'].get(_ALI_ID) or {}
    policy = spec.get('seasonal_pricing') or {}
    if policy.get('schedule_mode') != 'fixed_dates':
        return
    if route == _ALI_ID:
        for key in ('departure_window', 'departure_date_start', 'departure_date_end'):
            value = (decision.get('profile') or {}).get(key)
            if value is not None and not isinstance(value, str):
                raise ValueError(f'profile.{key} 請用字串，未確定就省略，不填物件或陣列。')
    monthly = False
    has_floor = False
    prose = []
    for m in decision.get('messages', []):
        keys = m.get('quote_options') or ([m['script_id']] if m.get('script_id') else [])
        has_ref = any(k == _ALI_FROM or re.fullmatch(r'price_\d\d', k) for k in keys)
        effective = m.get('route') or route
        if effective != _ALI_ID and has_ref and not m.get('route'):
            try:
                effective = message_route(context['skills'], m, route)
            except DecisionContractError:
                continue  # Standard catalog validation will reject an unresolved reference.
        if effective != _ALI_ID:
            continue
        raw = m.get('text') or ''
        # Single-item costs such as tips and room supplements remain ordinary answers.
        amount = re.search(r'(?<!\d)\d{2,3}[,，]?\d{3}(?!\d)', raw)
        if not has_ref and not (m.get('is_trip_quote') or
                (amount and (int(amount[0].replace(',', '').replace('，', '')) in
                             {e['price_cny'] for e in policy['departures']} or
                             re.search(r'¥|￥|元|[幣币]|[／/]人|團費|团费|每人|CNY|RMB', raw, re.I)))):
            prose.append(raw)
            continue
        if not has_ref or raw.strip() or (m.get('quote_options') and m.get('script_id')):
            raise ValueError('阿里團費不可自行填寫。請單獨用空text與price_ali_from（未知月份）或已核對的price_XX，其他答覆另寫。')
        reference = keys == [_ALI_FROM]
        has_floor |= reference
        rows = _ali_quote_rows(context, checked, decision, reference)
        text = _ali_render(context, rows, keys, reference)
        if reference and _ali_month_prompt(context, decision):
            text += '\n\n您想先看看哪個月份的安排呢？'
            m['question_topic'] = 'departure'
        monthly |= not reference and all(k in ('price_06', 'price_07', 'price_08', 'price_09') for k in keys)
        m.update(text=text, route=_ALI_ID, script_id='', quote_options=[], is_trip_quote=True)
    topics = (context.get('route_understanding') or {}).get('answer_topics') or []
    if has_floor and 'departure' not in topics and any(
            re.search(r'每[個个]?月\s*(?:10|十)[號号日]|[5-9]月?\s*(?:到|至|[～~\-])\s*10月|(?<!\d)(?:0?[5-9]|10)\s*(?:[/／]|月)\s*10(?!\d)', t)
            for t in prose):
        raise ValueError('起價卡片已列適用團期，單問費用只用空text的price_ali_from，不另列出發日期。')
    if monthly and set(topics) == {'price'} and any(
            re.search(r'(?<!\d)0?[6-9]\s*(?:[/／]|月)\s*10(?!\d)', t) for t in prose):
        raise ValueError('此輪只問月份團費，保留核價引用和其他必要說明，不要在text重列日曆日期。')
