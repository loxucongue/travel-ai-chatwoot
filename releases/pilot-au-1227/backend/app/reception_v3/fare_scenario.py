"""Keep the inputs for one priced offer separate from the customer's booking facts.

The model chooses a real catalogue reference. A reference can be quoted as a
conditional example without writing its tier or tour type into the profile.
No price is inferred from incoming text, and no model-written amount is trusted.
"""
import re

from app.reception_v3 import consultation
from app.reception_v3.fare_delivery import plain_note, price_part


# A personal statement or a concrete allocation can turn a price example
# into a claim. Product capacities and conditional examples stay separate.
_RECIPIENT = re.compile(r'(?:[您你][們们]|[貴贵][團团])')
_ADDRESSED = re.compile(_RECIPIENT.pattern + r'\s*(?:一行|共有?|一共|[總总]共|有|是)?\s*$')
_GROUP_ALLOCATION = re.compile(
    rf'^\s*(?:自己|分[為为成]|共)\s*{consultation._NUMERAL}\s*[團团](?=[，。；、,;!！\s]|$)')
_ROOM_ALLOCATION = re.compile(
    rf'({consultation._NUMERAL})\s*[間间]\s*(?:({consultation._NUMERAL})人|[雙双]人)房')


def _last_trial_card(context):
    """Read only a scenario bound to the most recent public price template."""
    bundle = context.get('skills') or {}
    if bundle.get('market'):
        return None
    for message in reversed(context.get('messages', [])):
        if (message.get('direction') != 'outgoing' or not message.get('quote_template')
                or not consultation._visible(message)):
            continue
        # A newer price supersedes the trial. Do not look through an
        # unrelated, unmarked or malformed card for an older scenario.
        marker = message.get('party_quote')
        reference = message.get('reference_fare')
        if isinstance(reference, dict):
            scope = reference.get('scenario')
            if (not isinstance(scope, dict) or scope != message.get('quote_scenario')
                    or not isinstance(reference.get('route'), str)):
                return None
            backing = _reference_scope(reference.get('route'), bundle['routes'].get(reference.get('route'), {}),
                                       scope.get('party_size'))
            if not backing or backing != scope:
                return None
        elif isinstance(marker, dict):
            scope = marker.get('scenario')
            backing = marker
            if marker.get('options'):
                # A one-item comparison binds its quantity through the
                # selected script, never through a customer headcount.
                if not isinstance(scope, dict) or marker['options'] != [scope.get('script_id')]:
                    return None
                backing = dict(marker, party_size=scope.get('party_size'))
        else:
            scope = message.get('quote_scenario')
            offers = message.get('seasonal_quotes')
            if not isinstance(offers, list) or len(offers) != 1 or not isinstance(offers[0], dict):
                return None
            backing = offers[0]
            if not isinstance(scope, dict) or backing.get('script_id') != scope.get('script_id'):
                return None
        if (not isinstance(scope, dict) or not isinstance(scope.get('route'), str)
                or scope['route'] not in bundle.get('routes', {}) or not scope.get('script_id')
                or type(scope.get('party_size')) is not int or scope['party_size'] < 1
                or scope.get('group_type') not in ('private', 'shared')
                or any(backing.get(k) != scope[k] for k in ('route', 'party_size', 'group_type'))):
            return None
        return message['id'], scope
    return None


def last_trial_quantity(context):
    """Changing products cannot turn the last example into a confirmed party."""
    card = _last_trial_card(context)
    return card[1]['party_size'] if card else None


def delivered_trial(context, route):
    """Expose the discussion basis only to the product that was actually quoted."""
    if route and route == context.get('route_variant') and (card := _last_trial_card(context)):
        key, scope = card
        if scope['route'] == route:
            return dict(message_id=key, party_size=scope['party_size'], group_type=scope['group_type'])
    return None


def trial_basis(context):
    """Point to the source card without moving its quantity or terms to another product."""
    if context.get('event') != 'customer_message':
        return None
    card = _last_trial_card(context)
    if not card or card[1]['party_size'] == (context.get('profile') or {}).get('party_size'):
        return None
    return dict(source_route=card[1]['route'], message_id=card[0],
                scope='原产品试算人数未获确认。区分客户为谁负担费用与全团人数，换线也按客户本人说明。')


def team_focus(context, trial):
    """Keep a priced example and its explanation out of the factual recap.

    The original transcript and the dialogue index retain the actual text,
    including any question that came with the example. Only the recent
    summary is scoped here. A new inbound turn ends the quoted block.
    """
    recent = [m for m in context.get('messages', [])
              if m.get('direction') == 'outgoing' and m.get('content') and not m.get('private')
              and m.get('status') in ('simulated_delivered', 'submitted', 'sent', 'delivered', 'read')][-4:]
    focus = {'recent_team_statements': [m['content'][:1200] for m in recent]}
    if not trial:
        return focus
    scoped = set()
    for message in context.get('messages', []):
        if not consultation._visible(message):
            continue
        if scoped and (message.get('direction') == 'incoming' or message.get('quote_template')):
            break
        if message['id'] == trial['message_id'] or scoped:
            scoped.add(message['id'])
    if not scoped:
        return focus
    profile = context.get('profile') or {}
    focus['recent_team_statements'] = [m['content'][:1200] for m in recent if m.get('id') not in scoped]
    focus['party_basis'] = {
        'confirmed': {k: profile[k] for k in (*consultation.PARTY_FIELDS, 'group_type') if profile.get(k)},
        'trial_only': [m['id'] for m in recent if m.get('id') in scoped],
        'scope': '试算及同次说明只供回看，人数和团型看 confirmed 与客户新原话。未明确时只承接已知部分。',
    }
    return focus


def _asserted_sizes(text, context):
    """A later question or condition cannot qualify an earlier assertion."""
    for sentence in re.findall(r'[^。！？!?\n]+[。！？!?]?', text):
        for clause in re.split(r'[，,；;]', sentence):
            if (clause.rstrip().endswith(('?', '？')) or consultation._CONDITIONAL.search(clause)
                    or consultation._TRIAL.search(clause) or re.search(r'若|試算|试算|假定|待確認|待确认', clause)):
                break
            body = consultation._BOUND.sub(' ', consultation._direct_text(clause))
            for match in consultation._PARTY_QUANTITY.finditer(body):
                before, after = body[:match.start()], body[match.end():]
                if after.lstrip().startswith(('房', '一房', '1房', '的話', '的话')):
                    continue
                if (_ADDRESSED.search(before) or _GROUP_ALLOCATION.match(after)
                        or _RECIPIENT.search(before) and consultation.explicit_size(body) == consultation._cited_count(match[0])):
                    yield consultation._cited_count(match[0])
            for allocation in _ROOM_ALLOCATION.finditer(body):
                if any(allocation[0] in consultation._direct_text(q.get('content') or '')
                       for q in context.get('buffered_questions') or []):
                    continue
                yield ((consultation.explicit_size(allocation[1] + '人') or 0)
                       * (consultation.explicit_size((allocation[2] or '兩') + '人') or 0))


def _claims(context, decision):
    """Track unconfirmed inputs separately for each proposed action."""
    if (context.get('event') != 'customer_message' or decision.get('action') != 'reply'
            or decision.get('opt_out') or decision.get('company_inquiry')):
        return {}
    # An earlier price is a reason to question a claim, never authority for a new quote.
    previous = last_trial_quantity(context)
    current = (decision.get('_fare_scenario') or {}).get('party_size')
    profile = {**(context.get('profile') or {}), **decision['profile']}
    unconfirmed = {previous, current} - {None, profile.get('party_size')}
    if not unconfirmed:
        return {}
    return {i: sizes for i, m in enumerate(decision['messages'])
            if (sizes := unconfirmed.intersection(_asserted_sizes(m.get('text') or '', context)))}


def _claim_hint(decision, rejected, conflicts):
    if conflicts:
        group = ('仅凭本轮独立的团型意愿原话更新 group_type 和 group_type_evidence。'
                 if rejected.get('group_type') else '')
        current = (decision.get('_fare_scenario') or {}).get('party_size')
        when = '本次' if any(current in sizes for sizes in conflicts.values()) else '上次'
        return when + '报价仅为试算，客户未确认这档人数和房间数。保留独立答复，讨论方案时明确条件。' + group


def review_claims(context, decision, rejected, log):
    """Keep a selected offer independent of an unsupported companion message.

    No prose is edited, no fare is synthesized and no alternative is selected.
    Mixed actions still need a correction. Retained parts go through normal
    pricing, state, reference and delivery validation, including freshness.
    """
    conflicts = _claims(context, decision)
    if not conflicts:
        return decision, None
    log['trial_claim_conflict'] = True
    scope = decision.get('_fare_scenario') or {}
    route = scope.get('route')
    price = price_part(decision, route) if route else None
    if (price and price.get('script_id') == scope['script_id'] and not price.get('text')
            and not price.get('quote_options') and not decision.get('await_customer')
            and not decision.get('notify_contact')
            and all(plain_note(decision['messages'][i], route) for i in conflicts)):
        log['excluded_trial_claims'] = len(conflicts)
        return dict(decision, messages=[m for i, m in enumerate(decision['messages']) if i not in conflicts]), None
    return decision, _claim_hint(decision, rejected, conflicts)


def _trial_source(context, *, previous):
    """Only an unambiguous, public, conditional quantity can explain a proposed note."""
    from app.reception_v3.seasonal_quotes import mentions_departure_time
    buffered = {m.get('id') for m in context.get('buffered_questions') or [] if isinstance(m, dict)}
    if not buffered:
        return None
    candidates = []
    date_reply = False
    for m in reversed(context.get('messages', [])):
        if m.get('direction') != 'incoming' or not consultation._visible(m):
            continue
        earlier = m.get('id') not in buffered
        if earlier and (not previous or not date_reply or candidates):
            break
        text = m.get('content') or ''
        date_reply = date_reply or mentions_departure_time(text)
        if consultation.product_title_only(text, context['skills']['routes']):
            if earlier:
                break
            continue
        if consultation._CAPACITY.search(text) or consultation._THRESHOLD.search(text):
            return None
        direct = consultation._direct_text(text)
        if consultation._PARTY_QUANTITY.search(direct) or consultation.explicit_size(direct):
            return None  # do not lose a real correction or a second proposed tier
        count = consultation._cited_count(text) if text != direct else None
        if count:
            candidates.append((m['id'], count))
        if earlier:
            break
    return candidates[0] if len(candidates) == 1 else None


def _reference_scope(route, spec, size):
    """Only advertise a single group if the active price policy determines it."""
    from app.reception_v3.party_quotes import floor_id
    policy = spec.get('seasonal_pricing') or {}
    limit = (policy.get('group_pricing') or {}).get('private_from')
    if (spec.get('enabled', True) is not True or spec.get('status', 'active') != 'active'
            or not policy.get('bands') or type(limit) is not int or type(size) is not int
            or size < limit or not any(s.get('status') == 'active' and s.get('price_cny')
                                       and s.get('party_size_min') == size and s.get('quote_group_type') == 'private'
                                       for s in spec.get('scripts', []))):
        return None
    return dict(route=route, party_size=size, group_type='private', script_id=floor_id(route))


def trial_quantity(context, route):
    """Offer a conditional floor only on the selected product, before a date is known."""
    from app.reception_v3.markets import reply_locale
    from app.reception_v3.party_quotes import _floor_available
    bundle, prior = context['skills'], context.get('profile') or {}
    spec = bundle['routes'].get(route) or {}
    if (context.get('event') != 'customer_message' or not route or route != context.get('route_variant')
            or bundle.get('market') or prior.get('discussion_route') not in ('', None, route)
            or route not in bundle.get('routing', {}).get('enabled_route_variants', [route])
            or reply_locale(bundle, prior) != 'zh-Hant' or not (spec.get('seasonal_pricing') or {}).get('group_pricing')
            or not (trial := _trial_source(context, previous=False)) or consultation._answered_party(context)
            or not _floor_available(context, route, prior)):
        return None
    return trial[1]


def trial_reference(context, route):
    if count := trial_quantity(context, route):
        return _reference_scope(route, context['skills']['routes'][route], count)
    return None


def reference_profile(scope, spec, route, profile):
    if (not isinstance(scope, dict) or not scope or profile.get('guest_segment') == 'custom'
            or scope != _reference_scope(route, spec, scope.get('party_size'))):
        return None
    return _terms(scope, profile)


def _terms(scope, profile):
    return {**profile, 'party_size': scope['party_size'], 'group_type': scope['group_type'],
            'party_size_range': None, 'party_size_min': None}


def _floor_action(message, route):
    from app.reception_v3.party_quotes import floor_id
    return (message and not message.get('quote_options') and not message.get('asset_keys')
            and not message.get('material_rule_id') and message.get('purpose', 'reply') == 'reply'
            and (message.get('script_id') == floor_id(route)
                 or not message.get('script_id') and message.get('is_trip_quote')))


def _single_card(decision, bundle, route):
    msg = price_part(decision, route)
    if not msg:
        return None
    keys = (msg.get('quote_options') or []) + ([msg['script_id']] if msg.get('script_id') else [])
    if len(keys) != 1:
        return None
    scripts = [s for s in bundle['routes'][route]['scripts'] if s.get('id') == keys[0]
               and s.get('status') == 'active' and s.get('price_cny')
               and s.get('quote_group_type') in ('private', 'shared') and s.get('party_size_min')]
    return scripts[0] if len(scripts) == 1 else None


def separate(decision, context, checked, log):
    """Subtract an unsupported trial note, never customer's confirmed headcount or withdrawal."""
    from app.reception_v3.markets import reply_locale

    bundle = context['skills']
    route = context.get('route_variant')
    prior, updates = context.get('profile') or {}, decision['profile']
    if (context.get('event') != 'customer_message' or decision['action'] != 'reply'
            or decision['route_choice'] != 'unchanged' or not decision['messages']
            or route not in bundle['routes'] or (decision.get('route_variant') or route) != route
            or bundle.get('market') or reply_locale(bundle, prior, updates) != 'zh-Hant'
            or decision.get('start_introduction') or decision.get('reference_introduction_route')
            or decision.get('company_inquiry') or consultation.withdraws_party(decision)
            or decision.get('opt_out') or prior.get('guest_segment') == 'custom'
            or updates.get('guest_segment') == 'custom'):
        return decision
    source = decision.get('party_evidence') or {}
    if source.get('kind') == 'product_capacity':
        return decision
    spec = bundle['routes'][route]
    card = _single_card(decision, bundle, route)
    trial = _trial_source(context, previous=bool(checked))
    if not card and not trial:
        return decision
    count = updates.get('party_size')
    choice = consultation._group_source(updates.get('group_type_evidence'), context)
    if (trial and count in (None, trial[1]) and not updates.get('party_size_range')
            and not updates.get('party_size_min') and not consultation._answered_party(context)
            and (not card or card['party_size_min'] == trial[1])
            and (not source or source.get('message_id') == trial[0])
            and all(n['topic'] != 'party' or n['message_id'] == trial[0] and n['status'] == 'known'
                    for n in decision['need_evidence'])):
        # A conditional request may be followed by the date in a second turn.
        # Hold only the proposed party patch. Keep permissions, facts and
        # unrelated answers, including any previously verified headcount.
        excluded = set(consultation.PARTY_FIELDS)
        if not choice:
            excluded.update(('group_type', 'group_type_evidence'))
        updates = {k: v for k, v in updates.items() if k not in excluded}
        proposed = dict(decision, profile=updates, party_evidence=None,
                        need_evidence=[n for n in decision['need_evidence'] if n['topic'] != 'party'])
        if not card:
            # Bind the selected action before testing whether unrelated prose
            # can stand alone. A description of the quoted tier is related by
            # design. It cannot change the terms back to the profile's tier.
            price = price_part(decision, route)
            if (not price and source.get('kind') == 'hypothetical' and updates == decision['profile']
                    and proposed['need_evidence'] == decision['need_evidence']):
                # A correctly scoped hypothesis already makes no factual claim.
                return decision
            if price and not _floor_action(price, route):
                return decision
            if price and (spec.get('seasonal_pricing') or {}).get('group_pricing'):
                if scope := trial_reference(context, route):
                    proposed['_fare_scenario'] = scope
                    log['conditional_offer'] = True
                else:
                    # The floor may be unavailable, ambiguous or date-specific.
                    # Removing a note must never authorize the prior party's price.
                    proposed['_trial_needs_terms'] = route
            else:
                other = [m for m in decision['messages'] if m is not price]
                if other and not consultation._independent_reply(dict(proposed, messages=other), context):
                    return decision
        decision = proposed
        log['trial_party_isolated'] = True
    else:
        trial = None
    if not card:
        return decision
    group, size = card['quote_group_type'], card['party_size_min']
    if spec.get('seasonal_pricing'):
        if not trial or not any(o.get('script_id') == card['id'] and o.get('route') == route
                                and o.get('party_size') == size and o.get('group_type') == group
                                and not o.get('party_reference') and not o.get('reference_window') for o in checked):
            return decision
    elif spec.get('party_pricing') and spec.get('party_pricing_enabled', True):
        if not trial:
            # A one-off offer for a different group type is useful for the
            # actual confirmed party. It does not establish a booking choice.
            if (group != 'private' or prior.get('group_type') == group
                    or prior.get('party_size') != size or prior.get('party_size_range')
                    or updates.get('party_size', size) != size or updates.get('party_size_range')
                    or updates.get('party_size_min') or updates.get('group_type') not in (None, group)
                    or choice
                    or consultation._pending_party(context) or consultation._answered_party(context)):
                return decision
            decision = dict(decision, profile={k: v for k, v in updates.items()
                                              if k not in ('group_type', 'group_type_evidence')})
    else:
        return decision
    # Internal, not a model field. The same live script, changed dates and
    # confirmed traveller state are checked again at rendering and dequeue.
    scope = dict(route=route, script_id=card['id'], party_size=size, group_type=group)
    log['conditional_offer'] = True
    return dict(decision, _fare_scenario=scope)


def for_product(decision, route, profile, spec):
    """A scoped quote does not authorize any other message, route, or group."""
    scope = decision.get('_fare_scenario')
    if not scope or scope.get('route') != route:
        return profile
    if _floor_action(price_part(decision, route), route):
        if terms := reference_profile(scope, spec, route, profile):
            return terms
    card = _single_card(decision, {'routes': {route: spec}}, route)
    if not card or scope != dict(route=route, script_id=card['id'], party_size=card['party_size_min'],
                                 group_type=card['quote_group_type']):
        from app.reception_v3.route_understanding import DecisionContractError
        raise DecisionContractError('party_quote_not_validated')
    return _terms(scope, profile)


def qualifier(scope):
    group = '獨立成團' if scope['group_type'] == 'private' else '拼團'
    return f"若以 {scope['party_size']} 位{group}試算，實際依人數及團型確認。\n"
