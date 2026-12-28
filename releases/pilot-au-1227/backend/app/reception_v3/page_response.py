"""A model selects one visible AU response. The normal decision, pricing,
ownership and delivery checks still run on the expanded actions.
"""
import re

from app.reception_v3 import markets
from app.reception_v3.route_understanding import DecisionContractError


def attach(schema, page):
    fields = schema['properties']
    # Editorial text and automatic quote components used to share one free
    # array. Present mutually exclusive outputs instead of asking the model
    # to anticipate what every separate bubble will contain.
    fields.pop('messages')
    message = schema['$defs'].pop('Message')['properties']
    product = {'type': 'string', 'enum': list(page['products'])}

    def option(kind, required, **props):
        return {'type': 'object', 'properties': {'kind': {'const': kind}, **props},
                'required': ['kind', *required], 'additionalProperties': False}

    answer = {k: message[k] for k in (
        'text', 'question_topic', 'question_traveler', 'purpose', 'route', 'asset_keys')}
    if 'requested_material' in fields:
        # This page exposes response, never messages. The same material
        # dispatcher verifies the request and supplies the entire document.
        fields['requested_material'] = dict(
            fields['requested_material'],
            description='客户本轮要地图或逐日行程才引原话。系统另发整份资料，单要资料时省略 response，'
                        '同时问费用用 response.kind=fare。有独立问题用 answer；跨线另引 comparison_evidence。')
    options = []
    if page['fare_routes']:
        quote = {
            'routes': {'type': 'array', 'items': {'enum': page['fare_routes']},
                       'minItems': 1, 'maxItems': len(page['fare_routes']), 'uniqueItems': True},
            'basis': {'enum': ['shared', 'private', 'compare_types', 'reference']},
            'sizes': {'type': 'array', 'items': {'type': 'integer', 'minimum': 1, 'maximum': 6},
                      'uniqueItems': True},
        }
        options.append(option('fare', list(quote), **quote))
        answer['with_fare'] = {'type': 'object', 'properties': quote, 'required': list(quote),
                               'additionalProperties': False, 'description': '行程等独立问题和团费同时问时可附价卡。'}
    options += [option('overview', ['route'], route=product), option('answer', ['text'], **answer)]
    fields['response'] = {'oneOf': options}
    fields.pop('start_introduction', None)
    fields.pop('answer_before_introduction', None)


def reference_ready(context, task):
    from app.reception_v3.party_quotes import customer_period
    profile = context.get('profile') or {}
    # A scoped lookup is evidence for its exact party, service and dates
    # only. A follow-up can compare new terms while keeping the first plan.
    if profile.get('_departure_check') or profile.get('_offered_departure_check'):
        return False
    for key in context['skills']['routes']:
        # A date request still needs the scoped lookup and its diagnostic
        # even when the page cannot offer a tariff for the named product.
        if customer_period(context, key, profile) is not None:
            return False
        table = task['pricing_evidence'].get(key, {})
        if table.get('status') == 'different_product':
            continue
        if not table.get('per_person_cny_by_party_size') or table.get('checked_scope'):
            return False
    return True


def focus(page):
    if not page['fare_routes']:
        return ('按 conversation_focus.current_questions 用 answer 简答。所询产品未核实，仅说明具体待核项。'
                '如有合适替代，明确是另一产品，用一个差异帮助选择。先接住客户的更正和顾虑。')
    return (
        '按 conversation_focus.current_questions 选一份 response。'
        '问价直接用 fare，含天数、拼团条件、价格和费用范围。日期灵活可先给表内参考价，未列日间价差不推定最便宜日。'
        '比较人数用同一 basis，团型未定用 shared，比较团型用 compare_types。'
        '只想了解一条线路用 overview。其余用 answer 先简答，问候用一句。另问费用用 with_fare。'
        '只填本轮变化。静默动作省略 response。'
    )


def lookup_view(result, route, page):
    """A lookup is evidence. Offer exactly the same optional action as the page."""
    view = dict(result)
    terms = view.get('party_terms')
    if not terms or view.get('status') != 'not_seasonal':
        return view
    refs = terms.get('reference_scripts') or {}
    view['party_terms'] = {k: v for k, v in terms.items() if k != 'reference_scripts'}
    if route not in page['fare_routes']:
        view['status'] = 'different_product'
        view.pop('party_terms')
        view.pop('reason', None)
        return view
    if (refs and set(refs) <= {'shared', 'private'} and view.get('availability_checked')
            and view.get('departure_examples')):
        basis = next(iter(refs)) if len(refs) == 1 else 'compare_types'
        view['delivery'] = {'response': dict(kind='fare', routes=[route], basis=basis,
                                             sizes=[terms['party_size']])}
    elif not refs:
        # Keep the explicit empty result of the calculator. There is no
        # executable price or neighbouring tier for this combination.
        view['party_terms'].update(status='unpriced_party', reference_scripts={})
    return view


def expand(raw, context, log):
    """Resolve only catalog identifiers, never infer a choice or parse customer prose."""
    if 'response' not in raw:
        return raw  # Tool-generated, timer and already canonical decisions.
    out = dict(raw)
    plan = out.pop('response')
    if (not isinstance(plan, dict) or out.get('messages') or out.get('start_introduction')
            or out.get('action', 'reply') not in ('reply', 'queue')):
        raise DecisionContractError('只提交一个 response，人工静默交接时省略。')
    bundle = context['skills']
    # Resolve a duplicate declaration only when it has one unambiguous
    # value. The existing profile validator still decides whether it is legal.
    if 'reply_locale' in out or 'reply_locale' in plan:
        plan = dict(plan)
        profile = out.get('profile', {})
        if not isinstance(profile, dict):
            raise DecisionContractError('reply_locale 属于 profile。')
        codes = [p['reply_locale'] for p in (out, profile, plan) if 'reply_locale' in p]
        if not all(isinstance(code, str) and code == codes[0] for code in codes):
            raise DecisionContractError('客户语言有冲突，请在 profile 只填本轮回复语言。')
        out.pop('reply_locale', None)
        plan.pop('reply_locale', None)
        out['profile'] = dict(profile, reply_locale=codes[0])
    kind = plan.get('kind')
    if kind == 'answer':
        if not isinstance(plan.get('text'), str) or not plan['text'].strip():
            raise DecisionContractError('直接答复在 response.text 提交正文。')
        parts = [{k: v for k, v in plan.items() if k not in ('kind', 'with_fare')}]
        quote = plan.get('with_fare')
    elif kind == 'overview':
        route = plan.get('route')
        if set(plan) != {'kind', 'route'} or not isinstance(route, str) or route not in bundle['routes']:
            raise DecisionContractError('overview 只需指定本入口的一条线路。有具体问题用 answer。')
        profile = out.get('profile') or {}
        if not isinstance(profile, dict):
            raise DecisionContractError('profile 仅记录本人提供的变化。')
        lang = markets.reply_locale(bundle, context.get('profile') or {}, profile)
        if lang not in markets.LOCALES:
            raise DecisionContractError('当前语言没有介绍原文，请用 answer 直接答复。')
        entry = markets.localized_view(bundle, lang)['routes'][route]
        quote = None
        parts = [dict(text=entry['name'] + '\n' + entry['groups']['highlights']['text'], route=route)]
    elif kind == 'fare':
        quote = {k: v for k, v in plan.items() if k != 'kind'}
        parts = []
    else:
        raise DecisionContractError('response.kind 使用 fare、overview 或 answer。')
    if quote is not None:
        if not isinstance(quote, dict):
            raise DecisionContractError('报价需给出参考产品、试算方式与人数。')
        # A pure comparison specifies its own sizes. Without a customer
        # citation it is not also a request to create a customer record.
        # Changes to an existing party, withdrawals and independent replies
        # continue through the normal evidence checks.
        from app.reception_v3.consultation import PARTY_FIELDS
        statement = out.get('party_evidence')
        profile = out.get('profile', {})
        prior = context.get('profile') or {}
        comparison = (kind == 'fare' and isinstance(quote.get('sizes'), list) and len(quote['sizes']) > 1
                      and not out.get('need_evidence') and statement is None
                      and not any(prior.get(k) for k in PARTY_FIELDS)
                      and not prior.get('_party_evidence') and not (prior.get('_consultation_needs') or {}).get('party'))
        trial = isinstance(statement, dict) and statement.get('kind') == 'hypothetical'
        if isinstance(profile, dict) and (trial or comparison and any(k in profile for k in PARTY_FIELDS)):
            out['profile'] = {k: v for k, v in profile.items() if k not in PARTY_FIELDS}
            if not profile.get('group_type_evidence') and profile.get('group_type') in ('shared', 'private'):
                out['profile'].pop('group_type')
            out.pop('party_evidence', None)
            log['trial_party_isolated'] = True
        cards = _fare(quote, bundle, out, context, include_terms=not parts)
        if parts and _same_comparison(parts[0], cards, bundle, prior, out.get('profile', {})):
            # The supplemental action is itself an inadmissible second price
            # table. Only submit the original structured request for validation.
            parts = []
            log['page_repeated_fare'] = True
        parts.extend(cards)
    log['page_response'] = kind
    return dict(out, messages=parts)


def _same_comparison(note, cards, bundle, prior, change):
    """Are two actions trying to deliver the entire same set of rates?

    Only a complete, reviewed shared comparison owns the whole price answer.
    A separate question, channel, asset, mismatched or partial price still goes
    through normal validation. Never infer tariff IDs from model-written prices.
    """
    from app.reception_v3 import au_fare_card, party_quotes
    from app.reception_v3.fare_delivery import plain_note

    if (set(note) - {'text', 'purpose', 'route'}
            or note.get('route') is not None and note['route'] not in [c.get('route') for c in cards]
            or any(not card.get('quote_options') for card in cards)
            or not plain_note({'purpose': 'reply', **note}, note.get('route'), priced=True)):
        return False
    amounts = party_quotes.text_amounts(note['text'])
    if not amounts:
        return False
    locale = markets.reply_locale(bundle, prior, change)
    if locale not in au_fare_card.INTRO:
        return False
    view = markets.localized_view(bundle, locale)
    if not au_fare_card.approved_terms(view):
        return False
    tiers = [au_fare_card._tier(view['routes'][card['route']], key)
             for card in cards for key in card['quote_options']]
    return all(tiers) and amounts == {tier['price_cny'] for tier in tiers}


_DAY = re.compile(r'(?<![a-z\d])(?:d(?:ay)?\s*(\d{1,2})(?!\d)|第\s*(\d{1,2})\s*[天日])', re.I)


def material_owner(decision, context, log):
    """Prefer the verified document only over a second whole daily schedule.

    Use the product, language and ordered day identifiers, not keywords
    in a customer question. Never cut sentences or consume another action.
    """
    from app.reception_v3.fare_delivery import plain_note
    delivered = log.get('requested_material') or {}
    if (delivered.get('scope') not in ('daily', 'qualified_days') or log.get('page_response') != 'answer'
            or delivered.get('locale') != markets.reply_locale(context['skills'], context.get('profile') or {},
                                                               decision['profile'])):
        return
    route = delivered['route']
    notes = [m for m in decision['messages'] if m.get('text')]
    if len(notes) != 1 or not plain_note(notes[0], route):
        return
    note = notes[0]
    text = note['text'].strip()
    days = list(_DAY.finditer(text))
    count = context['skills']['routes'][route]['itinerary_days']
    if not days or [int(d[1] or d[2]) for d in days] != list(range(1, count + 1)):
        return
    # Keep an independent paragraph, other question or parallel translation.
    if ('\n\n' in text or '?' in text or '？' in text or '\n' in text[days[-1].end():]
            or any(c in text[:days[0].start()] for c in ('。', '！', '!', '. ', '；', ';'))):
        return
    decision['messages'].remove(note)
    log['single_itinerary_source'] = True


def checked_fare_reply(context, decision, conflict, checks, page):
    """Bind one attempted CNY answer to one successful, in-scope enquiry.

    A lookup alone does not request delivery. Only a rejected monetary
    action for the same product and amount is eligible. Recheck the
    customer's date and party independently. The output is a trial card,
    not a change to the party, booking or follow-up state.
    """
    from app.reception_v3 import consultation, fare_date_source, inbound_terms, party_quotes
    from app.reception_v3.fare_delivery import plain_note
    from app.reception_v3.contact_policy import fresh_questions

    route = conflict.get('product')
    if (conflict.get('reason') != 'market_fare_unbound' or conflict.get('message_index') != 0
            or route not in page['fare_routes'] or set(checks) != {route}
            or decision.get('action') != 'reply' or decision.get('route_choice') != 'unchanged'
            or len(decision['messages']) != 1 or any(decision.get(k) for k in (
                'pending_checks', 'notify_contact', 'opt_out', 'start_introduction', 'company_inquiry',
                'await_customer', 'traveler_refs', 'need_evidence', 'party_evidence', 'comparison_evidence'))):
        return None
    note = decision['messages'][0]
    update = {k: v for k, v in decision['profile'].items() if v is not None}
    if (note.get('route') != route or not plain_note(note, route, priced=True)
            or update.keys() - {'reply_locale', 'discussion_route'}
            or update.get('discussion_route', route) != route
            or party_quotes._NON_CNY_AMOUNT.search(party_quotes._monetary_text(note['text']))):
        return None
    check = checks[route]
    spec = context['skills']['routes'][route]
    terms = inbound_terms.requested_fare(check, spec)
    if (not terms or check.get('route') != route or not check.get('start') or check['start'] != check.get('end')
            or check['result']['departure_examples'] != [check['start']]
            or len(terms['reference_scripts']) != 1 or check['group_type'] not in terms['reference_scripts']):
        return None
    key = terms['reference_scripts'][check['group_type']]
    suggestion = (conflict.get('delivery') or {}).get('message') or {}
    amounts = [s['price_cny'] for s in spec['scripts'] if s['id'] == key and s.get('status') == 'active']
    if (suggestion.get('route') != route or suggestion.get('script_id') != key or len(amounts) != 1
            or not amounts[0] or party_quotes.text_amounts(note['text']) != {amounts[0]}):
        return None
    # Restrict recovery to a single date-only follow-up. Do not replace
    # mixed questions, alternative dates, changed conditions or other legs.
    fresh = fresh_questions(context)
    scoped = fare_date_source.current(context)
    if (len(fresh) != 1 or not fare_date_source.only_calendar_text(fresh[0].get('content') or '')
            or not scoped or len(scoped.get('parts', ())) != 1 or not scoped['parts'][0][2]
            or not fare_date_source.fits(scoped, check)
            or not fare_date_source.compatible_scope(context, check['start'], check['end'])):
        return None
    prior = context.get('profile') or {}
    if (prior.get('party_size_range') or prior.get('party_size') not in (None, check['party_size'])
            or prior.get('group_type') not in (None, '', 'undecided', check['group_type'])
            or prior.get('discussion_route') not in (None, '', route)
            or context.get('route_variant') not in (None, '', route)):
        return None
    if not prior.get('party_size'):
        sources = {consultation._cited_count(cited) for m in context['messages']
                   if m.get('direction') == 'incoming' and m.get('id') and consultation.customer_input(m)
                   and m.get('content') and not m['content'].isdigit()
                   and (cited := consultation._actual_party_quote(
                       dict(message_id=m['id'], quote=m['content']), context))}
        if sources - {None} != {check['party_size']}:
            return None
    return dict(decision, messages=[dict(route=route, quote_options=[key], is_trip_quote=True,
                                         text='', include_itinerary=False)])


def missing_tier_result(context, decision, conflict):
    """The original monetary draft has already failed the tariff check.

    A single, unambiguous tariff request with an unavailable tier has a
    verifiable result. Reuse the same non-monetary result as a fare action.
    Never derive group, size or product from an amount in an invalid draft.
    """
    from app.reception_v3.fare_delivery import plain_note
    if (conflict.get('reason') != 'market_fare_unbound' or conflict.get('message_index') != 0
            or decision.get('action') != 'reply' or len(decision['messages']) != 1
            or any(decision.get(k) for k in ('pending_checks', 'notify_contact', 'opt_out',
                                             'start_introduction', 'company_inquiry', 'await_customer'))):
        return None
    change = decision['profile']
    size, group = change.get('party_size'), change.get('group_type')
    note = decision['messages'][0]
    route = note.get('route') or change.get('discussion_route') or decision.get('route_variant')
    if (not route or route not in context['skills']['routes'] or conflict.get('product') not in ('', None, route)
            or type(size) is not int or not 1 <= size <= 6 or group not in ('shared', 'private')
            or not plain_note(note, route, priced=True)):
        return None
    notice = _unpriced(context, decision, route, group, size, True)
    if not notice:
        return None
    profile = dict(change)
    if not profile.get('group_type_evidence'):
        profile.pop('group_type')
    return dict(decision, messages=[notice], profile=profile)


def _unpriced(context, decision, route, group, size, include_terms):
    """An unavailable tier is a complete tariff result, not a malformed decision.

    Only answer a single cited request from the reviewed page. Keep comparisons,
    date-specific lookups, and unrelated products on their normal validation path.
    No amount, inventory, receipt or booking is created here.
    """
    from app.reception_v3 import au_fare_card, inbound_terms, party_quotes
    from app.reception_v3.route_choice import _title_conflicts

    bundle = context['skills']
    prior = context.get('profile') or {}
    change = decision.get('profile') or {}
    proof = decision.get('party_evidence')
    if (not isinstance(proof, dict) or proof.get('kind') != 'actual'
            or change.get('party_size') != size or change.get('party_size_range')
            or _title_conflicts(context, {route}, None, None)
            or party_quotes.customer_period(context, route, {**prior, **change}) is not None):
        return None
    tier = inbound_terms.reference_party(bundle['routes'][route], size, group)
    locale = markets.reply_locale(bundle, prior, change)
    if not tier or tier['reference_scripts'] or locale not in markets.LOCALES:
        return None
    view = markets.localized_view(bundle, locale)
    common = au_fare_card.approved_terms(view)
    if not common:
        return None
    text = inbound_terms.missing_rate(locale, size, group, inquiry=True)
    if include_terms:
        # The fare policy only exposes shared coverage when BOTH templates
        # agree. Label it as published terms, not a custom trip commitment.
        label = {'en': 'Published tour terms', 'zh-Hans': '已公布团费范围', 'zh-Hant': '已公布團費範圍'}[locale]
        text += '\n' + label + '\n' + common['coverage']
    return dict(route=route, text=text, include_itinerary=False)


def _fare(plan, bundle, decision, context, *, include_terms):
    routes, basis, sizes = plan.get('routes'), plan.get('basis'), plan.get('sizes')
    if basis == 'reference' and 'sizes' not in plan:
        sizes = []  # Reference is the only public rate without a party.
    if (set(plan) - {'routes', 'basis', 'sizes'}
            or not isinstance(routes, list) or not routes
            or any(not isinstance(r, str) or r not in bundle['routes'] for r in routes)
            or len(routes) != len(set(routes)) or not isinstance(sizes, list)
            or any(type(n) is not int or not 1 <= n <= 6 for n in sizes) or len(sizes) != len(set(sizes))
            or basis not in ('shared', 'private', 'compare_types', 'reference')
            or (basis == 'reference') != (not sizes) or (basis == 'compare_types' and len(sizes) != 1)):
        raise DecisionContractError('fare 用 routes 指定产品，sizes 是询价人数数组。reference 用空数组，compare_types 只用一个人数。')
    kinds = ('shared', 'private') if basis == 'compare_types' else (basis,)
    parts = []
    profile = decision.get('profile') or {}
    if not isinstance(profile, dict):
        raise DecisionContractError('profile 仅记录本人提供的变化。')
    known = {**(context.get('profile') or {}), **profile}
    from app.reception_v3.party_quotes import shared_reference
    for route in routes:
        spec = bundle['routes'][route]
        if basis == 'reference':
            reference = shared_reference(spec)
            if not reference:
                raise DecisionContractError('本线无可用参考价。用 answer 回答已知问题，缺价另核。')
            parts.append(dict(route=route, script_id=reference['id']))
            continue
        options = {(s['quote_group_type'], s['party_size_min']): s['id'] for s in spec['scripts']
                   if s.get('status') == 'active' and s.get('quote_group_type') and s.get('price_cny')
                   and s.get('party_size_min') == s.get('party_size_max')}
        keys = [(group, n) for group in kinds for n in sizes]
        if any(key not in options for key in keys):
            if len(routes) == len(keys) == 1:
                notice = _unpriced(context, decision, route, *keys[0], include_terms)
                if notice:
                    return [notice]
            raise DecisionContractError('该询价条件没有对应价档。用 answer 说明待核的部分并答其余问题，保留原团型和人数。')
        ids = [options[key] for key in keys]
        chosen = known.get('group_type') or 'undecided'
        actual = (len(ids) == 1 and not known.get('party_size_range') and known.get('party_size') == sizes[0]
                  and (basis == chosen or basis == 'shared' and chosen == 'undecided'))
        parts.append(dict(route=route, **({'script_id': ids[0]} if actual else {'quote_options': ids})))
    return parts
