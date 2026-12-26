def _month_fare_check(run, bundle, route, check):
    """A final holiday lookup can follow a valid regular fare in the same turn."""
    if check.get('route') != route or (check.get('result') or {}).get('status') != 'holiday':
        return check
    import json
    from app.reception_v3.seasonal_quotes import departure_quote
    x = run.input_snapshot
    for log in reversed((run.trace or {}).get('logs') or []):
        if log.get('status') != 'completed':
            continue
        for call in reversed(log.get('tool_calls') or []):
            if call.get('name') != 'get_departure_quote' or call.get('error'):
                continue
            try:
                args = json.loads(call['arguments'])
                if (args.get('route') != route or args.get('start') == check.get('start') and
                        args.get('end') == check.get('end')):
                    continue
                # Use only a call made for this same party, without mutating
                # the selected tool result, fare contract, or customer profile.
                profile = x.get('profile') or {}
                size = args.get('party_size', profile.get('party_size') or profile.get('party_size_min'))
                group = args.get('group_type', profile.get('group_type', 'undecided'))
                if size != check.get('party_size') or group != check.get('group_type'):
                    continue
                result = departure_quote(bundle, route, args['start'], args['end'], x['now'],
                    party_size=size, group_type=group, traveler_profile=profile)
                if result.get('status') == 'quoted':
                    return dict(route=route,start=args['start'],end=args['end'],result=result)
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
    return check


def _add_month_highlight(row, value, run, bundle, decision, parts):
    """Optionally enrich this confirmed product's fare plan. No campaign or new timer."""
    x = run.input_snapshot
    route = decision.get('route_variant') or x.get('route_variant')
    if (x.get('event') != 'customer_message' or decision.get('action') != 'reply'
            or route not in consultation._MONTH_ROUTES or route != x.get('route_variant')
            or decision.get('route_choice') in ('recommend', 'switch') or decision.get('start_introduction')
            or decision.get('company_inquiry') or decision.get('notify_contact') or decision.get('opt_out')
            or value.get('handoff_after_plan') or value.get('appointment_pending')
            or not interaction_followup.eligible(value, row.memory or {})):
        return
    candidates = [i for i,p in enumerate(parts) if p.get('fare_route')]
    if len(candidates) != 1 or any(p.get('month_highlight') for p in parts):
        return
    idx, = candidates
    price = parts[idx]
    if price.get('fare_route') != route or price.get('contact_invitation'):
        return
    incoming = next((m for m in reversed(row.messages) if m.get('direction')=='incoming' and not m.get('private')), {})
    if (not incoming.get('id') or price.get('fare_request_id') not in (None, incoming['id'])
            or consultation.product_title_only(incoming.get('content') or '', bundle['routes'])):
        return
    dialogue = (row.memory or {}).get('_route_dialogue') or {}
    if (dialogue.get('run_id') != run.id or dialogue.get('generation') != row.generation or
            dialogue.get('has_question') or
            dialogue.get('selected_route') not in (None, '', route) or
            set(dialogue.get('discussed_routes') or []) - {route}):
        return
    travel = dialogue.get('travel_time') or {}
    check = (decision.get('profile') or {}).get('_departure_check') or {}
    check = _month_fare_check(run, bundle, route, check)
    highlight = consultation.month_highlight(route, bundle['routes'][route], travel, incoming, check,
        consultation.fare_amounts(price.get('content')), row.messages, parts)
    if not highlight:
        return
    # Keep all cost details together. Do not insert sales copy after a question.
    position = next((i for i,p in enumerate(parts) if p.get('question_topic')
                     or p.get('contact_invitation') or '?' in (p.get('content') or '')
                     or '？' in (p.get('content') or '')), len(parts))
    if position < idx:
        return
    if position == len(parts) or parts[position].get('contact_invitation'):
        parts.insert(position, highlight)
        return
    import re
    tail = parts[position]
    text = tail.get('content') or ''
    def simple_question(line):
        if re.fullmatch(r'(?:請問)?(?:您|你)們?的?(?:日期|時間|行程)(?:可以|能否|能)避開五一連假嗎?[?？]',line):
            return True
        return (line.endswith(('？','?')) and len(line) <= 55 and not consultation.fare_amounts(line)
                and not re.search(r'長假|假期|連假|五一|另[核計计]|差[額额]|[房補补]差|限定|[僅仅]限'
                                  r'|[價价費费含元¥￥]|[優优]惠|[條条]件|[適适]用|[門门]票|保險',line))
    if tail.get('asset_key'):
        return
    if position == idx or re.search(r'[。！]', text):
        # Only detach a single, clearly delimited closing question. Never split
        # a price/condition or copy fare metadata onto an interaction.
        match = re.fullmatch(r'([^?？]+[。！])\s*([^。！？!?\n]{2,55}[？?])\s*', text)
        if (not match or position != len(parts)-1 or not simple_question(match[2])
                or (position == idx and not consultation.fare_amounts(match[1]))):
            return
        tail['content'] = match[1]
        question = dict(content=match[2], content_type='text', month_question_round=incoming['id'])
        if tail.get('question_topic'):
            question['question_topic'] = tail.pop('question_topic')
        parts.extend([highlight,question])
        return
    if simple_question(text):
        tail['month_question_round'] = incoming['id']
    parts.insert(position, highlight)


def _cancel_unsent_highlight(row, value):
    def pending(m):
        return m.get('status') == 'draft' and (m.get('month_highlight') or m.get('month_question_round'))
    if not any(pending(m) for m in row.messages):
        return
    row.messages = [{**m, 'status':'cancelled'} if pending(m) else m for m in row.messages]
    if not any(m.get('status')=='draft' for m in row.messages):
        value.update(delivery_kind=None, delivery_due_at=None)
