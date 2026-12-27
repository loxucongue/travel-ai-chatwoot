"""Validate executable reply output, without deciding customer intent."""
from app.reception_v3.route_understanding import DecisionContractError


class EmptyReplyError(DecisionContractError):
    """A reply has no executable content and no scheduled introduction."""


class QuoteOutputError(DecisionContractError):
    """The model chose a fare, but supplied no executable action for it."""


def airfare_text(message, decision, bundle, locale, *, inbound, active_route=''):
    """Use the same independent air table during validation and rendering."""
    from app.reception_v3.trip_budget import air_reference

    if message.get('budget') != 'airfare_only':
        if message.get('air_scope'):
            raise DecisionContractError('air_scope 仅适用于独立机票参考 airfare_only。')
        return ''
    route = message.get('route', '')
    if (inbound and decision.get('action') == 'reply'
            and not decision.get('start_introduction') and not decision.get('reference_introduction_route')
            and message.get('purpose', 'reply') == 'reply'
            and not any(message.get(k) for k in ('text', 'script_id', 'quote_options', 'asset_keys',
                                                'material_rule_id', 'question_topic', 'is_trip_quote',
                                                'alternative_offer_route', 'alternative_source_message_id'))):
        reference = air_reference(bundle, route, message.get('air_month'), locale,
                                  air_scope=message.get('air_scope', ''), active_route=active_route)
        if reference:
            return reference
    raise QuoteOutputError('airfare_only 请使用 get_service_facts 提供的适用动作，'
                           '线路参考填 route，台湾往返成都单项只填 air_scope。'
                           'text 留空，不混入团费、邀联或图片。无适用票价表时直接说明需另核。')


def isolate_air_action(decision, context, log, *, active_route='', repairing=False):
    """Stage a model-selected air reference separately from unverified amounts.

    Only an inbound reply with one valid, sourced air reference qualifies.
    Typed tour prices, contact, media and route changes never become implicit
    air references. Keep complete independent messages, never edit sentences.
    The caller still runs the normal price, contact and delivery validators.
    """
    from app.reception_v3.contact_policy import is_invitation, mentions_channel
    from app.reception_v3.party_quotes import fare_view, service_amount, structured_quote

    items = decision['messages']
    selected = [m for m in items if m.get('budget') == 'airfare_only']
    if (len(selected) != 1 or decision.get('action') != 'reply' or decision.get('opt_out')
            or decision.get('start_introduction') or decision.get('reference_introduction_route')
            or decision.get('company_inquiry') or context.get('event') != 'customer_message'
            or any((context.get('state') or {}).get(k) for k in ('opt_out', 'handoff'))
            or any(structured_quote(m) or m.get('budget') == 'tour_with_airfare'
                   or is_invitation(m) or mentions_channel(m.get('text') or '')
                   or any(m.get(k) for k in ('script_id', 'material_rule_id', 'asset_keys',
                                              'alternative_offer_route', 'alternative_source_message_id'))
                   for m in items)):
        return decision
    card = selected[0]
    # Air has its own renderer. A free price attached to the same request
    # cannot serve as a reference or be interpolated into the rendered text.
    typed = dict(card, text='') if service_amount(card.get('text') or '') else card
    staged = []
    rejected = 0
    for m, classified in zip(items, fare_view(decision)['messages']):
        if m is card:
            staged.append(typed)
            rejected += int(typed is not card)
        elif (m.get('text') and m.get('purpose') == 'reply'
              and not any(m.get(k) for k in ('route', 'air_scope', 'air_month', 'question_topic', 'question_traveler'))
              and (structured_quote(classified) or ((repairing or typed.get('air_scope'))
                                                    and service_amount(m['text'])))):
            rejected += 1
        else:
            staged.append(m)
    if not rejected:
        return decision
    proposal = dict(decision, messages=staged)
    validate_reply_output(proposal, context, active_route=active_route)
    log['air_reference_isolated'] = rejected
    return proposal


def validate_reply_output(decision, context, *, active_route=''):
    if any(m.get('budget') == 'airfare_only' or m.get('air_scope') for m in decision.get('messages', [])):
        from app.reception_v3.markets import reply_locale
        from app.reception_v3.route_choice import reply_route
        profile = context.get('profile') or {}
        locale = reply_locale(context['skills'], profile, decision.get('profile'))
        route = reply_route(decision, profile, context.get('route_variant', '')) or profile.get('discussion_route', '')
        for message in decision['messages']:
            airfare_text(message, decision, context['skills'], locale, active_route=route or active_route,
                         inbound=context.get('event') == 'customer_message')
        return
    if decision.get('action') != 'reply' or decision.get('start_introduction') or decision.get('reference_introduction_route'):
        return
    if any(str(m.get('text') or '').strip() or m.get('script_id')
           or m.get('quote_options') or m.get('asset_keys') or m.get('material_rule_id')
           for m in decision.get('messages', [])):
        return
    # A running system plan can already own the next outbound message.
    state = context.get('state') or {}
    if state.get('delivery_kind') or state.get('intake_status') in ('sending', 'waiting'):
        return
    # Only the model's structured choice can identify an empty price.
    # Customer wording alone must never convert general silence to a quote.
    if any(m.get('is_trip_quote') or m.get('budget') for m in decision.get('messages', [])):
        raise QuoteOutputError('empty_price_action: 报价动作缺少可执行内容。使用适用的已核价目，'
                               '或另列不依赖金额的答复，说明仍需核对的费用。')
    raise EmptyReplyError(
        'empty_reply_action: reply has no executable content or introduction action. '
        'No separate system question is scheduled. Supply the intended response in messages '
        'or start_introduction=true when appropriate. Use wait only when the conversation '
        'actually calls for silence, not to bypass this correction. Preserve the business facts.')
