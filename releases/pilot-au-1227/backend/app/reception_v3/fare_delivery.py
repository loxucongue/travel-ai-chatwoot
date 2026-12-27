"""A fare preface and its verified amount travel in one outbound message."""
import re


def plain_note(m, route, *, priced=False):
    from app.reception_v3.contact_policy import is_invitation, mentions_channel
    from app.reception_v3.party_quotes import repair_amount, structured_quote

    return (bool(m.get('text')) and (priced or not repair_amount(m['text']))
            and m.get('purpose') == 'reply' and (m.get('route') or route) == route
            and not any(m.get(k) for k in ('script_id', 'question_topic', 'question_traveler', 'budget',
                                            'air_month', 'air_scope', 'asset_keys', 'material_rule_id',
                                            'alternative_offer_route', 'alternative_source_message_id'))
            and not (structured_quote(m) or is_invitation(m) or mentions_channel(m['text'])))


def price_part(decision, route):
    from app.reception_v3.party_quotes import structured_quote
    cards = [m for m in decision['messages'] if structured_quote(m)]
    if len(cards) == 1 and (cards[0].get('route') or route) == route and not cards[0].get('budget'):
        return cards[0]
    return None


def comparison_repair(context, task, decision, conflict):
    """Restore both choices after an unscoped monetary draft, without choosing a route."""
    from app.reception_v3.party_quotes import _quote_profile, repair_amount
    from app.reception_v3.reference_cards import public_terms

    offer = task.get('pending_route_offer') or {}
    index = conflict.get('message_index')
    if (index is None or not offer.get('message') or not offer.get('delivered_id')
            or decision.get('route_choice') != 'unchanged'
            or conflict.get('product') == offer.get('route')
            or conflict.get('reason') in ('unbound_air_budget', 'traveler_price_unavailable')):
        return None
    m = decision['messages'][index]
    if (m.get('route') or m.get('budget') or m.get('script_id') or m.get('quote_options')
            or not repair_amount(m.get('text') or '')):
        return None
    profile = _quote_profile(context.get('profile') or {}, decision)
    available = public_terms(context['skills'], offer['route'], profile)
    if available and available['message'] == offer['message']:
        return dict(route=offer['route'], delivered_id=offer['delivered_id'], **available)
    return None


def checked_reply(decision, context, content_route, conflict, log, **kwargs):
    """Keep a selected card when only its separate, unbound note failed.

    The validator identifies the offending action. Removing that one action
    is only a proposal. The surviving reply must pass the original checks.
    Never edit text or choose a product, date or price.
    """
    from app.reception_v3.message_references import message_route
    from app.reception_v3.party_quotes import scoped_quote_error

    bundle = context['skills']

    def check(candidate, issues):
        return scoped_quote_error(candidate, bundle, context.get('profile', {}), content_route,
                                  conflict=issues, context=context, **kwargs)

    error = check(decision, conflict)
    index = conflict.get('message_index')
    # A validated market card may have a separate currency note. Asking
    # us to wait after answering or just choosing this product does not
    # invalidate the card. Never use this to change a choice or lift a pause.
    exchange = bool(bundle.get('market') and conflict.get('reason') == 'no_exchange_rate')
    market_note = bool(bundle.get('market') and conflict.get('reason') == 'market_fare_unbound')
    if (not error or index is None or context.get('event') != 'customer_message'
            or decision['action'] != 'reply'
            or (not (exchange or market_note) and (decision.get('route_choice') != 'unchanged' or decision.get('await_customer')))
            or any(decision.get(k) for k in ('start_introduction', 'company_inquiry', 'opt_out', 'notify_contact'))):
        return decision, error
    parts = decision['messages']
    route = conflict['product']
    card = price_part(decision, route)
    if (route and route == content_route and conflict.get('reason') in ('no_exchange_rate', 'market_fare_unbound')
            and decision.get('route_choice') == 'unchanged' and bundle.get('market')
            and len(parts) == (2 if card else 1) and plain_note(parts[index], route, priced=True)):
        from app.reception_v3.market_terms import independent_service_terms
        from app.reception_v3.runtime import Message

        # An independent service comparison can be authorized even when the
        # draft volunteered an amount from an old budget. Never commit that
        # amount. Revalidate every surviving action, including the exact card.
        terms = independent_service_terms(context, route, conflict.get('locale'), parts[index].get('text'))
        if terms and (not card or (card.get('script_id') and not card.get('text')
                                  and not card.get('quote_options'))):
            kept = [card] if card else []
            kept.append(Message(route=route, text=terms).model_dump())
            proposal = dict(decision, messages=kept)
            if not check(proposal, {}):
                log.update(quote_issue=conflict['reason'], service_terms='guide', excluded_fare_notes=1)
                conflict.clear()
                return proposal, None
    # Service comparisons above have their own verified answer. Otherwise
    # keep the explicit, self-contained tariff, even before the main route
    # is chosen. An unrelated text price cannot authorize or revoke a card.
    # The selection, pause and other independently valid messages survive.
    if market_note:
        from app.reception_v3.party_quotes import structured_quote
        cards = [m for m in parts if structured_quote(m)]
        if len(cards) == 1 and cards[0] is not parts[index]:
            chosen = cards[0]
            product = message_route(bundle, chosen, content_route)
            if (bundle['routes'].get(product, {}).get('rate_service') == 'chinese_guide'
                    and not chosen.get('text') and not chosen.get('budget')
                    and (chosen.get('quote_options') or (chosen.get('script_id') or '').startswith('price_'))
                    and plain_note(parts[index], product, priced=True)):
                remaining = dict(decision, messages=parts[:index] + parts[index + 1:])
                if not check(remaining, {}):
                    log.update(quote_issue=conflict['reason'], excluded_fare_notes=1)
                    conflict.clear()
                    return remaining, None
        if decision.get('route_choice') != 'unchanged' or decision.get('await_customer'):
            return decision, error
    # A multi-tier comparison can depend on prose to tell the customer
    # which option applies. Only one explicitly selected card stands alone.
    if (not route or not card or card.get('text') or card.get('quote_options') or not card.get('script_id')
            or not plain_note(parts[index], route, priced=True)
            or any(message_route(bundle, part, content_route) != route for part in (card, parts[index]))):
        return decision, error
    retained = parts[:index] + parts[index + 1:]
    if exchange:
        from app.reception_v3.decision_recovery import price_notice
        from app.reception_v3.runtime import Message

        if (decision.get('route_choice') != 'unchanged' and route != content_route
                or not bundle['routes'].get(route, {}).get('family')):
            return decision, error
        notice = price_notice(conflict.get('locale'), 'exchange')
        if notice and not any(m.get('text') == notice for m in retained):
            retained.insert(retained.index(card) + 1, Message(route=route, text=notice).model_dump())
    remaining = dict(decision, messages=retained)
    if check(remaining, {}):
        return decision, error
    log.update(excluded_fare_notes=1, quote_issue=conflict['reason'])
    conflict.clear()
    return remaining, None


# Same outgoing presentation shape as the Dec 26 incumbent, independent of intent.
def fare_lead(text):
    # Check the shape of an unfinished *outgoing* offer, never infer intent
    # from the customer's use of a word like "price".
    # A separate sentence about airfare or rooms cannot qualify the heading.
    heading = re.split(r'[。！？!?；;\n]', (text or '').rstrip())[-1]
    return bool(re.search(
        r'(?:以下|如下|先給您|先给您|先提供|參考|参考|每[人位]|[團团][費费]|[報报][價价])'
        r'.{0,60}[：:]$', heading) and re.search(
        r'(?:[團团][費费]|[費费]用|[報报優惠优][價价]|[價价]格|算[預预]算|每人[價价])'
        r'.{0,50}[：:]$', heading)
        and not re.search(r'房差|機票|机票|小費|小费|自費|自费|包含|不含|明細|明细|項目|项目', heading))


def plain_lead(message):
    from app.reception_v3.party_quotes import repair_amount
    return (fare_lead(message.get('text')) and not repair_amount(message['text'])
            and message.get('purpose', 'reply') == 'reply'
            and not any(message.get(k) for k in ('asset_keys', 'material_rule_id', 'alternative_offer_route',
                                                 'alternative_source_message_id', 'question_topic', 'budget')))


def complete_offer(context, decision, content_route, offers, checks):
    """Fill one missing reference, never choose among fares, dates, parties or products."""
    from app.reception_v3.party_quotes import _quote_profile, seasonal_applicable
    from app.reception_v3.runtime import Message

    messages = decision['messages']
    if (context.get('event') != 'customer_message' or decision['action'] != 'reply'
            or decision.get('route_choice') != 'unchanged' or decision.get('start_introduction')
            or not offers or len(checks) != 1 or content_route != context.get('route_variant')
            or any(decision.get(k) for k in ('opt_out', 'await_customer', 'company_inquiry'))):
        return False
    offer = offers[0]
    check = checks.get(content_route) or {}
    profile = _quote_profile(context.get('profile') or {}, decision)
    result = check.get('result') or {}
    if (offer.get('route') != content_route or offer.get('reference_window')
            or result.get('status') != 'quoted' or any(offer.get(k) != check.get(k) for k in ('start', 'end'))):
        return False
    if offer.get('party_reference'):
        if (result.get('price_kind') != 'reference' or check.get('party_size') or decision.get('party_evidence')
                or check.get('group_type') not in (None, 'undecided')):
            return False
        action = dict(quote_options=[o['script_id'] for o in offers])
    else:
        if (len(offers) != 1 or not profile.get('party_size') or profile.get('party_size_range')
                or profile.get('group_type') not in ('shared', 'private')
                or any(offer.get(k) != check.get(k) or offer.get(k) != profile.get(k)
                       for k in ('party_size', 'group_type'))):
            return False
        action = dict(script_id=offer['script_id'])
    leads = [i for i, m in enumerate(messages) if fare_lead(m.get('text'))]
    if len(leads) != 1:
        return False
    index = leads[0]
    lead = messages[index]
    if (not plain_lead(lead) or lead.get('quote_options')
            or lead.get('script_id') not in ('', None, action.get('script_id'))
            or any(m.get('route') and m['route'] != content_route for m in messages)
            or any(i != index and (m.get('is_trip_quote') or m.get('quote_options')
                   or (m.get('script_id') or '').startswith('price') or m.get('budget'))
                   for i, m in enumerate(messages))
            or not seasonal_applicable(offers, context['skills'], context['now'], profile)):
        return False
    messages[index:index+1] = [
        dict(lead, script_id='', is_trip_quote=False),
        Message(route=content_route, **action, include_itinerary=False, is_trip_quote=True).model_dump(),
    ]
    return True


def incomplete_route(messages, default):
    """A saved draft must carry the matching action too, even if a prior lookup succeeded."""
    from app.reception_v3.party_quotes import repair_amount, structured_quote

    for i, lead in enumerate(messages):
        if not fare_lead(lead.get('text')):
            continue
        route = lead.get('route') or default
        after = messages[i + 1] if i + 1 < len(messages) else {}
        if (not plain_lead(lead) or lead.get('script_id') or lead.get('quote_options') or lead.get('is_trip_quote')
                or (after.get('route') or default) != route or not structured_quote(after)
                or after.get('budget') == 'airfare_only'
                or (after.get('text') and not repair_amount(after['text']))):
            return route or ''
    return None


def price_reply_target(context):
    """Identify one public message that can own a direct, conditional quote action."""
    from app.reception_v3.markets import reply_locale
    from app.reception_v3.party_quotes import customer_period

    route = context.get('route_variant')
    bundle, state, profile = context['skills'], context.get('state') or {}, context.get('profile') or {}
    questions = context.get('buffered_questions') or []
    if (context.get('event') != 'customer_message' or len(questions) != 1
            or context.get('route_understanding') or context.get('open_checks')
            or profile.get('party_size_range') or profile.get('guest_segment') == 'custom'
            or any(state.get(k) for k in ('opt_out', 'handoff', 'await_customer', 'human_followup'))):
        return None
    incoming = next((m for m in reversed(context.get('messages') or []) if m.get('direction') == 'incoming'), {})
    key = incoming.get('id')
    if (not isinstance(key, str) or not key or incoming.get('private') or incoming.get('attachments')
            or incoming.get('content_type', 'text') != 'text' or not incoming.get('content')
            or key in context.get('product_title_message_ids', [])
            or key != (questions[0].get('id') if isinstance(questions[0], dict) else questions[0])):
        return None
    if bundle.get('market'):
        from app.reception_v3 import requested_handoff
        from app.reception_v3.contact_policy import fresh_questions
        from app.reception_v3.party_windows import calendar_for
        from app.reception_v3.traveler_refs import needs_other_guide
        if (not isinstance(questions[0], dict) or needs_other_guide(profile)
                or not any(calendar_for(s) and s.get('shared_notice') and s.get('rate_service') == 'chinese_guide'
                           for s in bundle['routes'].values())):
            return None
        status, current = requested_handoff.evidence(context, fresh_questions(context), key)
        if status != 'unsubstantiated' or len(current) != 1:
            return None
        return dict(message_id=key, market=True)
    if (not state.get('opening_started') or not route or profile.get('discussion_route') not in (None, '', route)
            or not (bundle['routes'].get(route, {}).get('seasonal_pricing') or {}).get('group_pricing')
            or reply_locale(bundle, profile) != 'zh-Hant'):
        return None
    # A tool-selected sample date never becomes the customer's own date.
    period = customer_period(context, route, profile)
    if period:
        return dict(message_id=key, route=route, start=period['start'], end=period['end'])


def _fare_message(route, keys):
    selection = dict(script_id=keys[0]) if len(keys) == 1 else dict(quote_options=keys)
    return dict(route=route, include_itinerary=False, is_trip_quote=True, **selection)


def party_delivery(route, terms, profile=None):
    """Give the model a ready, product-scoped action, never a free-text amount."""
    keys = list((terms.get('reference_scripts') or {}).values())
    if not keys:
        return {}
    card = _fare_message(route, keys)
    if profile is not None and len(keys) == 1 and (
            profile.get('party_size_range') or profile.get('party_size') not in (None, terms['party_size'])
            or (profile.get('group_type') in ('private', 'shared')
                and profile['group_type'] not in terms['reference_scripts'])):
        card.pop('script_id')
        card['quote_options'] = keys
    return {'message': dict(card, text='')}


def _checked_party_ids(lookups):
    """Fold repeated checks of one exact window into group -> reference ID."""
    options = {}
    for (_, day, _, size, group), value in lookups.items():
        terms = value.get('party_terms') or {}
        ids = terms.get('reference_scripts') or {}
        if (value.get('status') != 'not_seasonal' or not value.get('availability_checked')
                or value.get('departure_examples') != [day] or terms.get('party_size') != size
                or group not in ('shared', 'private', 'undecided') or terms.get('requested_group') != group
                or not ids or not set(ids) <= {'shared', 'private'}
                or (group != 'undecided' and set(ids) != {group})):
            return {}
        for kind, key in ids.items():
            if not key or options.setdefault(kind, key) != key:
                return {}
    return options


def _catalog_comparison(context, decision, spec, card, route, log):
    """Bind explicit, already visible comparison IDs even without a new lookup."""
    from app.reception_v3 import party_windows
    from app.reception_v3.party_quotes import _listed_comparison, effective_profile

    choices = card.get('quote_options') or []
    if (not card.get('text') or not card.get('is_trip_quote') or not choices
            or len(set(choices)) != len(choices) or card.get('script_id')
            or not context['skills'].get('market') or not party_windows.calendar_for(spec)):
        return decision
    profile = effective_profile(context.get('profile') or {}, decision.get('profile') or {})
    scripts = {s['id']: s for s in spec.get('scripts', []) if s.get('quote_group_type')}
    if not all(key in scripts for key in choices):
        return decision
    selected = [scripts[key] for key in choices]
    if (not _listed_comparison(spec, selected, profile)
            or not party_windows.available(party_windows.review(context, route, profile))):
        return decision
    # Only the typed price action goes to the renderer. Extra answers are
    # separate actions, and all original amount and calendar gates still run.
    log['bound_catalog_comparison'] = len(selected)
    return dict(decision, messages=[dict(m, text='', include_itinerary=False) if m is card else m
                                    for m in decision['messages']])


def _alternative_size(context, spec, ids, group):
    """A different offer can explain a gap only for its own cited party size."""
    from app.reception_v3 import consultation, inbound_terms, requested_handoff
    from app.reception_v3.contact_policy import fresh_questions

    if len(ids) != 1:
        return None
    selected = next((s for s in spec.get('scripts', []) if s['id'] == ids[0]), {})
    count = selected.get('party_size_min')
    if type(count) is not int or count != selected.get('party_size_max'):
        return None
    terms = inbound_terms.reference_party(spec, count, 'undecided')
    if (not terms or group in terms['reference_scripts']
            or ids[0] not in terms['reference_scripts'].values()):
        return None
    status, pending = requested_handoff.evidence(context, fresh_questions(context), None)
    if (status == 'unsubstantiated' and len(pending) == 1
            and consultation.quote_size_matches(pending[0]['content'], count)):
        return count


def _missing_party_action(context, decision, spec, card, lookup, log):
    """Put the unavailable combination ahead of an explicitly offered alternative."""
    from app.reception_v3 import inbound_terms, markets, party_windows
    from app.reception_v3.runtime import Message

    (route, start, end, size, group), result = lookup
    if (not context['skills'].get('market') or group not in ('private', 'shared')
            or result.get('departure_examples') != [start] or not party_windows.calendar_for(spec)):
        return decision
    check = dict(route=route, start=start, end=end, party_size=size, group_type=group, result=result)
    terms = inbound_terms.requested_fare(check, spec)
    if not terms:
        return decision
    ids = card.get('quote_options') or ([card['script_id']] if card.get('script_id') else [])
    if terms['reference_scripts']:
        # A stale lookup may still price the original party. Neither that
        # amount nor that count can qualify a different comparison card.
        size = _alternative_size(context, spec, ids, group)
        if size is None:
            return decision
    previous = context.get('profile') or {}
    window = party_windows.review(context, route, previous, checks={route: check})
    locale = markets.reply_locale(context['skills'], previous, decision.get('profile'))
    notice = inbound_terms.missing_rate(locale, size, group)
    if not notice or not window or not party_windows.available(window) or window.get('departure_examples') != [start]:
        return decision
    # Neighbouring sizes cannot stand in for a missing fare. A same-size
    # alternative still needs an explicit model selection and normal validation.
    available = inbound_terms.reference_party(spec, size, 'undecided')['reference_scripts']
    keep = len(ids) == 1 and ids[0] in available.values()
    first = Message(route=route, text=notice, include_itinerary=False).model_dump()
    remainder = []
    for m in decision['messages']:
        if m is not card:
            remainder.append(m)
        elif keep:
            remainder.append(dict(m, route=route, script_id='', quote_options=ids, text='',
                                  include_itinerary=False, is_trip_quote=True))
    log.update(unpriced_party=dict(route=route, size=size, group=group), offered_alternative=keep)
    return dict(decision, messages=[first, *remainder])


def checked_party_action(context, decision, lookups, log):
    """Resolve only an explicit fare payload against one verified departure.

    A lookup is not an instruction to send a price. A trial and a single
    confirmed tariff have different semantics even when both use one ID.
    Keep the original party, the other replies and every delivery check.
    """
    from app.reception_v3.party_quotes import effective_profile, structured_quote

    if (context.get('event') != 'customer_message'
            or decision.get('action') != 'reply' or decision.get('opt_out')
            or len({key[:4] for key in lookups}) > 1):
        return decision
    flagged = [m for m in decision['messages'] if structured_quote(m)]
    if len(flagged) != 1:
        return decision
    m = flagged[0]
    routes = context['skills']['routes']
    route = (m.get('route') or decision.get('route_variant') or context.get('route_variant')
             or (next(iter(routes)) if len(routes) == 1 else None))
    spec = routes.get(route, {})
    ref = m.get('script_id')
    opts = m.get('quote_options') or []
    if (spec.get('rate_service') != 'chinese_guide' or not spec.get('shared_notice')
            or m.get('purpose') != 'reply' or (ref and opts)
            or any(m.get(k) for k in ('budget', 'air_scope', 'air_month', 'asset_keys', 'material_rule_id',
                                        'question_topic', 'alternative_offer_route', 'alternative_source_message_id',
                                        'question_traveler'))):
        return decision
    from app.reception_v3.contact_policy import mentions_channel
    if mentions_channel(m.get('text') or ''):
        return decision
    if not lookups:
        return _catalog_comparison(context, decision, spec, m, route, log)
    product, start, end, size, _ = next(iter(lookups))
    if product != route or start != end or type(size) is not int or size < 1:
        return decision
    options = _checked_party_ids(lookups)
    keys = [ref] if ref else opts or list(options.values())
    if not options or not set(keys) <= set(options.values()):
        if len(lookups) == 1:
            return _missing_party_action(context, decision, spec, m, next(iter(lookups.items())), log)
        return decision
    if len(keys) != len(set(keys)):
        return decision
    profile = effective_profile(context.get('profile') or {}, decision.get('profile') or {})
    group = profile.get('group_type') or 'undecided'
    trial = bool(opts or len(keys) > 1 or (profile.get('party_size') and size != profile['party_size'])
                 or (group in ('shared', 'private') and options.get(group) != keys[0]))
    if not m.get('text') and (opts or (ref and not trial)):
        return decision
    card = dict(m, route=route, text='', include_itinerary=False, is_trip_quote=True,
                script_id='' if trial else keys[0], quote_options=keys if trial else [])
    log['bound_checked_party_fare'] = len(keys)
    return dict(decision, messages=[card if x is m else x for x in decision['messages']])


def with_fare_message(view, checked_offers):
    """Expose a copyable action for a unique checked group fare, never authority to send it."""
    from app.reception_v3.party_quotes import seasonal_markers

    delivery = view.get('delivery') or {}
    options = view.get('options') or []
    if (view.get('status') != 'quoted' or view.get('price_kind') != 'final' or len(options) != 1
            or view.get('reference_quote') or 'script_id' not in delivery.get('actions', [])):
        return view
    option = options[0]
    key = option.get('quote_script_id')
    route = view.get('route_variant')
    if (not route or not key or delivery.get('script_ids') != [key] or option.get('delivered_message_id')
            or any(option.get(k) != view.get(k) for k in ('quote_script_id', 'price_cny', 'party_size', 'group_type'))):
        return view
    message = _fare_message(route, [key])
    offers = seasonal_markers(checked_offers, route, message)
    scope = view.get('checked_scope') or {}
    if (not offers or offers[0].get('reference_window') or offers[0].get('party_reference')
            or any(offers[0].get(k) != scope.get(k) for k in ('route', 'start', 'end', 'party_size', 'group_type'))
            or any(option.get(k) != scope.get(k) for k in ('party_size', 'group_type'))):
        return view
    return dict(view, delivery=dict(delivery, message=message))


def _requested_market_fare(context, target, args, checks):
    """Compile an explicitly requested answer from one verified, dated tariff.

    The model opts in. Missing data returns control to the normal dialogue,
    including requests for a range, a different service or a separate question.
    No action marks a product or a group as selected.
    """
    from app.reception_v3 import consultation, inbound_terms, markets, party_windows
    from app.reception_v3.contact_policy import fresh_questions

    required = {'route', 'start', 'end', 'party_size', 'party_evidence', 'group_type', 'reply_fare_for', 'reply_locale'}
    if (args.keys() != required or len(checks) != 1
            or args['reply_fare_for'] != target['message_id'] or target != price_reply_target(context)):
        return None
    route, check = next(iter(checks.items()))
    bundle, prior = context['skills'], context.get('profile') or {}
    spec = bundle['routes'].get(route, {})
    locale, size, group = args['reply_locale'], args['party_size'], args['group_type']
    day = args['start']
    if (route != args['route'] or spec.get('rate_service') != 'chinese_guide'
            or not isinstance(locale, str) or locale not in markets.LOCALES or not markets.has_copy(bundle, locale)
            or not party_windows.calendar_for(spec) or day != args['end']
            or type(size) is not int or group not in ('shared', 'private')
            or any(args[k] != check.get(k) for k in ('route', 'start', 'end', 'party_size', 'group_type'))
            or check.get('comparison_days') or (check.get('result') or {}).get('departure_examples') != [day]):
        return None
    # Even a lookup that exactly matches the saved party may be a stale
    # answer to a new what-if. The current customer citation owns this action.
    source = args['party_evidence']
    if (not isinstance(source, dict) or source.get('kind') not in ('actual', 'hypothetical')
            or source.get('message_id') != target['message_id'] or not isinstance(source.get('quote'), str)
            or source['quote'] not in fresh_questions(context)[0]['content']
            or not consultation.quote_size_matches(source['quote'], size)):
        return None
    terms = inbound_terms.requested_fare(check, spec)
    if not terms or not party_windows.exact_request_day(context, check):
        return None
    window = party_windows.review(context, route, prior, checks=checks)
    if not window or not party_windows.available(window) or window.get('departure_examples') != [day]:
        return None
    changes = {'reply_locale': locale}
    if source['kind'] == 'actual' and prior.get('party_size') != size:
        if not consultation._checked_party([args], context):
            return None
        changes['party_size'] = size
    draft = dict(action='reply', route_variant=context.get('route_variant') or '',
                 profile=changes, reason='checked_fare_only')
    if 'party_size' in changes:
        draft['party_evidence'] = source
    ids = terms['reference_scripts']
    if not ids:
        text = inbound_terms.missing_rate(locale, size, group)
        return dict(draft, messages=[dict(text=text, route=route, include_itinerary=False)]) if text else None
    if set(ids) != {group}:
        return None
    card = _fare_message(route, [ids[group]])
    if source['kind'] == 'hypothetical' or (
            group != prior.get('group_type') and (group == 'private' or prior.get('group_type') == 'private')):
        card['quote_options'] = [card.pop('script_id')]
    return dict(draft, messages=[card])


def price_only_action(context, target, args, checks, checked):
    """Finish an explicit single-purpose tool action via the normal Decision validators.

    A lookup by itself is never authority to issue a quote. Any missing evidence
    leaves the tool result with the main model for the ordinary consultation.
    """
    from app.reception_v3.party_quotes import seasonal_applicable

    if target and target.get('market') and isinstance(args, dict):
        return _requested_market_fare(context, target, args, checks)
    if (not target or not isinstance(args, dict) or args.get('reply_fare_for') != target['message_id']
            or set(args) - {'reply_fare_for', 'route', 'start', 'end', 'party_size', 'group_type'}):
        return None
    route = target['route']
    check = checks.get(route, {})
    if (len(checks) != 1 or not checked or (check.get('result') or {}).get('status') != 'quoted'
            or any(check.get(k) != target[k] or args.get(k) != target[k] for k in ('route', 'start', 'end'))
            or any(o.get('route') != route or o.get('start') != target['start'] or o.get('end') != target['end']
                   for o in checked)):
        return None
    profile = context.get('profile') or {}
    size, group = profile.get('party_size'), profile.get('group_type') or 'undecided'
    if (check.get('party_size') != size or check.get('group_type') != group
            or args.get('party_size', size) != size or args.get('group_type', group) != group
            or (not size and not checked[0].get('party_reference'))
            or not seasonal_applicable(checked, context['skills'], context.get('now'), profile)):
        return None
    keys = [o['script_id'] for o in checked]
    message = _fare_message(route, keys)
    return dict(action='reply', route_variant=route, messages=[message], reason='checked_fare_only')
