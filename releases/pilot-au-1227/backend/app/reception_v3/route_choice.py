"""Keep an offered alternative separate from a customer's selected itinerary."""
import re

LINZHI = 'tibet_linzhi_8d'
EVEREST_ROUTES = frozenset(('peach_11d_2027', 'tibet_essence_8d', 'tibet_overview_10d'))
PEACH_ROUTES = frozenset(('peach_9d_2027', 'peach_11d_2027'))
ROUTE_DAYS = {'peach_9d_2027': 9, 'peach_11d_2027': 11, LINZHI: 8,
              'tibet_essence_8d': 8, 'tibet_overview_10d': 10, 'tibet_winter_8d': 8, 'tibet_ali_15d': 15}


def _customer_source(evidence, context, *, selection=False):
    """Bind a route to a public customer quote in the current merged turn."""
    from app.reception_v3.consultation import _short_reply, product_title_only, source
    from app.reception_v3.seasonal_quotes import mentions_departure_time, month_answer_window

    routes = context.get("skills", {}).get("routes", {})
    if not isinstance(evidence, dict) or evidence.get("route") not in routes:
        return None
    mid, quote = evidence.get("message_id"), evidence.get("quote")
    if not mid or not isinstance(quote, str) or not quote.strip():
        return None
    if not any(m.get("id") == mid for m in context.get("buffered_questions") or []):
        return None
    message = source(context.get("messages") or [], mid, "incoming")
    if not message or quote not in (message.get("content") or ""):
        return None
    # The persisted snapshot predates runtime's product_title_message_ids.
    if selection and (mid in context.get("product_title_message_ids", [])
                      or product_title_only(message["content"], routes)):
        return None
    if selection and context.get("now"):
        # A month alone answering an open departure question identifies
        # the window to check, including after a recommendation. Leave
        # explicit dates and selection controls to the model.
        reply, prior = _short_reply(context)
        if (reply.get("id") == mid and prior.get("direction") == "outgoing"
                and prior.get("question_topic") == "departure"
                and prior.get("content_type", "text") == "text"
                and not mentions_departure_time(prior.get("content") or "")
                and month_answer_window(message["content"], context["now"])):
            return None
    return mid


def selection_source(decision, context, verified):
    """Return the actual citation, even if a later merged message adds another detail."""
    if context.get("event") != "customer_message" or decision.get("route_choice") != "selected":
        return None
    route = decision.get("route_variant")
    if not route or route not in context.get("skills", {}).get("routes", {}):
        return None
    if verified and verified.get("evidence"):
        # A second model assertion must not override a verified comparison.
        if verified.get("intent") == "select" and verified.get("selected_route") == route:
            return verified["evidence"][0]["message_id"]
        return None
    evidence = decision.get("selection_evidence")
    if isinstance(evidence, dict) and evidence.get("route") == route:
        return _customer_source(evidence, context, selection=True)
    return None


def unconfirmed_switch(decision, context, verified):
    # Two successive inquiries can both be exploratory, even before a first
    # selection. Use the existing discussion only to detect a change of topic.
    current = context.get("route_variant") or (context.get("profile") or {}).get("discussion_route")
    target = decision.get("route_variant")
    routes = context.get("skills", {}).get("routes", {})
    if not target or target not in routes or selection_source(decision, context, verified):
        return False
    if context.get('route_variant') or current and current != target:
        return current != target and current in routes
    # A product-bound channel, an introduction or a price action needs
    # a working scope, never evidence of acceptance. A bare ID attached
    # to free text (even on a second mention) establishes only a topic.
    channel_product = context.get('skills', {}).get('market') and len(routes) == 1
    return (not channel_product and context.get('event') == 'customer_message'
            and decision.get('action') == 'reply' and bool(decision.get('messages'))
            and not decision.get('party_evidence') and not decision.get('start_introduction')
            and not any(m.get('script_id') or m.get('quote_options') or m.get('asset_keys')
                        or m.get('route') or m.get('material_rule_id') for m in decision['messages']))


def _replacement_presentation(decision, context, verified):
    # Rule #657 permits introducing an alternative when the original is not
    # suitable. It does not authorize switching a price or recording acceptance.
    return (decision.get('route_choice') == 'selected' and decision.get('start_introduction')
            and decision.get('interrupt') and (decision.get('answer_before_introduction')
                or verified['intent'] in ('decline', 'other')
                or rejects_current_route(context.get('route_variant'), {
                    **context.get('profile', {}), **decision.get('profile', {})})))


def selection_scope(decision, context, verified):
    """Return only this turn's selection and separately evidenced alternatives."""
    if verified and verified.get('evidence'):
        if verified.get('intent') == 'select':
            return verified['selected_route'], set(verified.get('discussed_routes', []))
    elif selection_source(decision, context, verified):
        return decision['route_variant'], {e['route'] for e in decision.get('comparison_evidence') or []
                                           if _customer_source(e, context)}
    return '', set()


def validate_selection_scope(decision, context, verified):
    """Check structured product references against this turn's verified selection.

    Both the generator and replay must surface conflicts before any template is
    rendered. Never copy a quote ID onto a different product to 'repair' it.
    """
    if context.get('event') != 'customer_message' or decision.get('action') == 'handoff':
        return
    from app.reception_v3.message_references import message_route
    from app.reception_v3.party_quotes import structured_quote
    from app.reception_v3.route_understanding import DecisionContractError

    selected, discussed = selection_scope(decision, context, verified)
    if not selected:
        return
    current = context.get('route_variant', '')
    target = decision.get('route_variant') or current
    replacement = verified and _replacement_presentation(decision, context, verified)
    if (target != selected and not replacement and (decision.get('route_choice') == 'selected'
            or decision.get('start_introduction') or target and target != current)):
        raise DecisionContractError(
            f'selection_route_conflict: 本輪客戶選擇 {selected}，不能選定或介紹 {target}。'
            '核對所選產品及適用條件後重新回答。')
    default = reply_route(decision, context.get('profile'), current)
    materials = {m['key']: m.get('routes', []) for m in context.get('available_materials', [])}
    for message in decision.get('messages', []):
        # These actions have a product now but no catalog script until the
        # customer's dates and party evidence have been reconciled. Validate
        # the product here, and the expanded price references as usual later.
        quote = message.get('budget') or structured_quote(message)
        assets = message.get('asset_keys') or []
        if not (quote or assets or message.get('script_id') and not message.get('text')):
            continue
        route = message_route(context['skills'], message, default, before_pricing=True)
        # A second product needs explicit scope and a customer request. An
        # alternative introduction may present its own materials, never its price.
        if (route != selected and not (replacement and not quote and route == target)
                and not (message.get('route') and route in discussed)):
            code = 'selection_quote_conflict' if quote else 'selection_material_conflict'
            raise DecisionContractError(
                f'{code}: 本輪客戶選擇 {selected}，引用指向 {route}。'
                '請核對所選產品。另問其他產品時單獨填 messages.route，'
                '沒有前置理解時用 comparison_evidence 引用本輪客戶原話。')
        if any(materials.get(key) and route not in materials[key] for key in assets):
            raise DecisionContractError('selection_material_conflict: 圖片與本條消息的產品不匹配，請核對素材和 messages.route。')


def selection_status(decision, context, verified):
    """A newly discussed route or an alternative is not a customer acceptance."""
    route = decision.get('route_variant')
    if selection_source(decision, context, verified):
        return 'accepted'
    prior = context.get('profile', {}).get('_route_offer') or {}
    if prior.get('status') == 'accepted' and prior.get('route') == route == context.get('route_variant'):
        return 'accepted'
    return 'offered'


def preserve_selection(decision, context, verified):
    """Keep the answer and its pricing scope separate from the customer's route."""
    if decision.get('route_choice') == 'recommend' or not unconfirmed_switch(decision, context, verified):
        return decision
    if verified and _replacement_presentation(decision, context, verified):
        return decision
    if decision.get('action') != 'reply' or context.get("event") != "customer_message":
        # No alternative was presented. Do not create a fictitious new offer.
        return {**decision, 'route_choice': 'unchanged', 'route_variant': context.get('route_variant') or '',
                'start_introduction': False}
    target = decision['route_variant']
    profile = {**decision.get('profile', {}), 'discussion_route': target}
    if isinstance(profile.get('_departure_check'), dict) and profile['_departure_check'].get('route') == target:
        profile['_offered_departure_check'] = profile.pop('_departure_check')
    return {**decision, 'route_choice': 'recommend', 'route_variant': context.get('route_variant') or '',
            'start_introduction': False, 'profile': profile}


def scope_recommendation(decision, context, log, inquiry_route=None):
    """Remove a duplicated product ID from a generated reply before execution.

    A recommendation already resolves content against discussion_route. Never
    infer that field from a proposed selection or repair a raw replay.
    """
    if (decision.get('route_choice') != 'recommend' or decision.get('action') != 'reply'
            or context.get('event') != 'customer_message' or decision.get('selection_evidence')
            or (context.get('route_understanding') or {}).get('intent') == 'select'):
        return decision
    target = decision.get('profile', {}).get('discussion_route')
    current = context.get('route_variant') or ''
    routes = context.get('skills', {}).get('routes', {})
    reference = decision.get('reference_introduction_route')
    if (not target or target != decision.get('route_variant') or target not in routes
            or target == current or (current and current not in routes) or (reference and reference != target)):
        return decision
    # Only the existing presentation resolver may turn an empty card request
    # into a reference. Do not drop a promised introduction from a text reply.
    if decision.get('start_introduction'):
        if (target != inquiry_route or decision.get('messages') or reference or context.get('route_understanding')
                or any(decision.get(k) for k in ('opt_out', 'notify_contact', 'await_customer'))):
            return decision
    elif not (decision.get('messages') or reference):
        return decision
    log['recommendation_route_preserved'] = True
    return {**decision, 'route_variant': current, 'start_introduction': False}


def recommendation_contract_error(decision, context):
    """Validate the references required to persist a recommendation safely."""
    if decision.get('route_choice') != 'recommend':
        return None
    target = reply_route(decision, context.get('profile'))
    if not isinstance(target, str) or target not in context.get('skills', {}).get('routes', {}):
        return 'recommend_target_missing: 仅在 profile.discussion_route 填写已启用的推荐线路 ID，保留原 route_variant。'
    if decision.get('start_introduction'):
        hint = ('如需完整参考介绍，仅在该线路支持时用 reference_introduction_route 指向讨论线路。'
                if not context.get('skills', {}).get('market') else '')
        return ('recommend_introduction_conflict: 推荐时设置 start_introduction=false，route_variant 保留原值（无主线时填空字符串）。'
                '单项答复放在 messages。' + hint)
    if decision.get('route_variant') and decision['route_variant'] != context.get('route_variant'):
        return ('recommend_route_conflict: 推荐时保留原 route_variant（无主线时填空字符串），目标只填 profile.discussion_route。'
                '按产品分别填写 messages.route，不改变报价或选线依据。')
    return None


def reply_route(decision, previous=None, selected_route=''):
    """Resolve this reply's product without accepting a recommendation for the customer."""
    if decision.get('route_choice') == 'recommend':
        return decision.get('profile', {}).get('discussion_route', (previous or {}).get('discussion_route', ''))
    return decision.get('route_variant') or selected_route


def advertising_title_key(text):
    """Match an approved heading, retaining the actual advertised month range."""
    from app.engagement_labels import normalized
    value = re.sub(r'^(?:20\d{2}年?)?0?([1-9]|1[0-2])月?[~–—至到-]0?([1-9]|1[0-2])月',
                   r'\1~\2月', normalized(text))
    value = re.sub(r'[【】「」+]', '', value)
    return re.sub(r'(?<=\d)天$', '日', value)


def advertisement_route(text, routes, *, include_campaigns=False):
    """Match whole configured product titles, with the same punctuation as labels.

    Short intent aliases such as '不上珠峰' are not advertisement cards.
    Supplementary campaign headings may identify a topic, but cannot
    automatically start intake or a two-product presentation.
    """
    from app.engagement_labels import normalized, route_title_key
    heading = advertising_title_key(text) if include_campaigns else ''
    text = re.sub(r'^\d{1,2}[~～–-]\d{1,2}月[|｜]', '', normalized(text))
    matched = []
    for key, spec in routes.items():
        titles = [key, spec['name'], *[a for a in spec.get('aliases', [])
                  if re.search(r'(?:\d+|[一二三四五六七八九十]+)\s*(?:天|日|[dD]|-day)', a)]]
        if (route_title_key(text) in {route_title_key(a) for a in titles}
                or heading and any(heading == advertising_title_key(a) for a in spec.get('advertising_titles', []))):
            matched.append(key)
    return matched[0] if len(matched) == 1 else ''


def entry_comparison(messages, routes):
    """Only consecutive exact advertisement entries, never free-text preferences.

    The caller restricts this to intake before any itinerary has started.
    Product pairing and customer wording belong to the editable route package.
    """
    from datetime import datetime
    incoming = [m for m in messages if m.get('direction') == 'incoming']
    if len(incoming) < 2 or any(m.get('attachments') for m in incoming):
        return None
    try:
        elapsed = (datetime.fromisoformat(incoming[-1]['created_at'].replace('Z', '+00:00')) -
                   datetime.fromisoformat(incoming[0]['created_at'].replace('Z', '+00:00'))).total_seconds()
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if not 0 <= elapsed <= 120:
        return None
    selected = set()
    for message in incoming:
        route = advertisement_route(message.get('content') or '', routes)
        if not route:
            return None
        selected.add(route)
    if len(selected) != 2:
        return None
    first, second = sorted(selected)
    rule = routes[first].get('entry_comparison') or {}
    reverse = routes[second].get('entry_comparison') or {}
    if (rule.get('other_route') != second or reverse.get('other_route') != first
            or rule.get('preferred_route') != reverse.get('preferred_route')
            or rule.get('summary') != reverse.get('summary')
            or rule.get('preferred_route') not in selected or not rule.get('summary')):
        return None
    return {'routes': sorted(selected), 'preferred_route': rule['preferred_route'], 'summary': rule['summary']}


def rejects_current_route(route, profile):
    return ((profile.get('everest_preference') == 'avoid' and route in EVEREST_ROUTES)
            or (profile.get('peach_preference') == 'avoid' and route in PEACH_ROUTES))


def rejected_asset(key, materials, profile):
    routes = next((m.get('routes', []) for m in materials if m['key'] == key), [])
    return bool(routes) and all(rejects_current_route(r, profile) for r in routes)


def choice_error(decision, context):
    routes = context['skills']['routes']
    understanding = context.get('route_understanding')
    old = context.get('route_variant', '')
    selected = decision['route_variant'] or old
    changing = bool(selected and selected != old)
    if (understanding and understanding['intent'] == 'select' and decision['action'] != 'handoff'
            and selected != understanding['selected_route'] and decision['start_introduction']):
        return '本輪已選擇route_understanding.selected_route，不能開始其他線路介紹；若日期等客觀條件不符，先答明限制，不播放舊線介紹。'
    if understanding and decision['action'] != 'handoff' and changing:
        if (understanding['intent'] != 'select' or understanding['selected_route'] != selected):
            return '本輪語義是詢問、比較或尚未選定，不能變更已選線路；依route_understanding承接問題，討論其他線可用recommend，不開始整套介紹。'
    # A delivered reference map is evidence of a preview, not a product choice.
    # Validate this transition independently of product IDs or script wording.
    if (not context.get('route_variant') and decision['route_variant']
            and decision['action'] != 'handoff' and not context.get('state', {}).get('human_followup')):
        from app.reception_v3.material_rules import itinerary_previews
        maps = itinerary_previews(context['skills'], context.get('available_materials', []),
                                  context.get('messages', []))
        if any(a['already_delivered'] for r in maps.values() for a in r['assets']):
            if (context.get('event') != 'customer_message'
                    or decision.get('route_choice') != 'selected'):
                return '上方只是參考行程圖；詢問詳情或價錢不等於正式選線。保留空route_variant，不開始整套介紹；需討論此線時用recommend及discussion_route。'
    if (not (PEACH_ROUTES & routes.keys() or LINZHI in routes) or decision['action'] == 'handoff'
            or context.get('state', {}).get('human_followup')):
        return None
    profile = {**context.get('profile', {}), **decision.get('profile', {})}
    choice = decision.get('route_choice', 'unchanged')
    if choice == 'selected' and not decision['route_variant']:
        return '確認選線時route_variant必須填明確的已啟用線路ID。'
    if selected and selected not in routes:
        return '只能選擇本輪已啟用的線路。'
    if ('everest_preference' in decision.get('profile', {})
            and decision['profile']['everest_preference'] not in ('avoid', 'want', 'undecided')):
        return 'everest_preference只用avoid、want或undecided；僅擔心高反不等於拒絕珠峰。'
    if 'altitude_concern' in decision.get('profile', {}) and type(decision['profile']['altitude_concern']) is not bool:
        return 'altitude_concern必須是布林值。'
    if ('peach_preference' in decision.get('profile', {})
            and decision['profile']['peach_preference'] not in ('avoid', 'want', 'undecided')):
        return 'peach_preference只用avoid、want或undecided；想去珠峰不等於拒絕桃花。'
    from app.reception_v3.route_followup import reference_preview_allowed
    reference_preview = reference_preview_allowed(context, decision)
    if context.get('event') != 'customer_message' and (
            (choice != 'unchanged' and not reference_preview) or (old and selected != old)
            or any(k in decision.get('profile', {}) and decision['profile'][k] != context.get('profile',{}).get(
                       k, 'undecided' if k in ('everest_preference','peach_preference') else None)
                   for k in ('everest_preference', 'peach_preference', 'altitude_concern', 'discussion_route')
                   if not (reference_preview and k == 'discussion_route'))):
        return '沉默或介紹完成事件不能替客人選線、改偏好或建立新的轉薦；保留已確認選擇。'
    if choice == 'recommend':
        suggested = profile.get('discussion_route')
        error = recommendation_contract_error(decision, context)
        if error:
            return error
        if suggested == old:
            return '推薦時profile.discussion_route填已啟用的替代線路，route_variant保留原選擇。'
        if rejects_current_route(suggested, profile):
            return '不能再次推薦客人已明確拒絕的桃花或珠峰產品；除非客人本輪主動改變偏好。'
        if context.get('state', {}).get('delivery_kind') in ('intake', 'introduction') and not decision['interrupt']:
            return '正在推薦替代線，interrupt=true暫停原線未發送圖文，不能一邊比較一邊繼續舊介紹。'
    target = profile.get('discussion_route') if choice == 'recommend' else selected
    days = profile.get('trip_days')
    if (target in PEACH_ROUTES and isinstance(days, (int, float)) and not isinstance(days, bool)
            and days < ROUTE_DAYS[target] and (choice in ('recommend', 'selected') or decision['start_introduction'])):
        return '客人可用天數不足，不能直接推薦或開始較長的桃花行程；先確認是否可延長，不能把8天當9天或11天。'
    if old and selected != old:
        if choice != 'selected':
            return '客人明確接受或要求改線才route_choice=selected；月份回答、單問高反或詢問替代方案用recommend，不直接換線。'
    if old and selected != old and context.get('state', {}).get('delivery_kind') in ('intake', 'introduction') and not decision['interrupt']:
        return '切線時interrupt=true，先取消原線尚未發送的圖文。'
    if rejects_current_route(selected, profile):
        if decision['start_introduction'] or decision['action'] == 'queue':
            return '客人已拒絕當前產品的桃花或珠峰安排，停止原介紹；先推薦匹配產品，不queue、不開始舊線介紹。'
        if context.get('state', {}).get('delivery_kind') in ('intake', 'introduction') and not decision['interrupt']:
            return '已拒絕當前線但尚未選定替代線，仍須interrupt=true停止原圖文。'
        if (choice != 'recommend' and
                any(m.get('quote_options') or (m.get('script_id') or '').startswith('price') for m in decision['messages'])):
            return '已拒絕當前線，不能引用原線價格；推薦後等客人確認替代產品。'
        if context.get('event') == 'silence_due' and decision['messages']:
            return '客人已拒絕當前線且尚未選定替代線，本輪wait，不繼續舊線推廣或替客人改線。'
    for message in decision['messages']:
        if any(rejected_asset(k, context.get('available_materials', []), profile) for k in message['asset_keys']):
            return '不發僅適用於客人已拒絕產品的照片或行程圖；使用符合最新偏好的資料。'
    return None
