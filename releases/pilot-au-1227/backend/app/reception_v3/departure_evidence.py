"""Separate customer dates from catalog ranges and lookup arguments."""
from app.reception_v3 import consultation
from app.reception_v3.seasonal_quotes import mentions_departure_time


DATES = ('departure_window', 'departure_date_start', 'departure_date_end', 'holiday_window')


class FareBatches:
    """Each product's last tool batch owns the next standalone price.

    Parallel options share one batch. A later lookup can reuse a cached
    calculation, but it must establish its own grant even after an error.
    """
    def __init__(self):
        self.prepared = []
        self.checked = []
        self.implicit = {}
        self.prior = []
        self.batch = {}
        self.unresolved = set()

    def begin(self, turn, route):
        if self.batch.get(route) == turn:
            return
        implicit = self.implicit.pop(route, ())
        if route in self.batch:
            for item in self.checked:
                if (item['route'] == route and item not in implicit and item not in self.prior
                        and not (item.get('reference_window') or item.get('party_reference'))):
                    self.prior.append(item)
        # Automatic ranges and a prior conversation's proposals cannot
        # authorize a new lookup, even if the model supplied invalid dates.
        for entries in (self.prepared, self.checked):
            entries[:] = [o for o in entries if o['route'] != route]
        self.unresolved.add(route)
        self.batch[route] = turn

    def failed(self, turn, args, routes):
        route = args.get('route') if isinstance(args, dict) else None
        if isinstance(route, str) and route in routes:
            self.begin(turn, route)
            return
        # With no identifiable product the error cannot authorize a fallback.
        for key in routes:
            self.begin(turn, key)

    def evidence(self, active):
        return [dict(o, comparison_only=True) for o in self.prior if o not in active] + active


def deliverable_fares(evidence, decision, content_route):
    """Older explicit checks may accompany a current comparison, never stand alone."""
    earlier = [o for o in evidence if o.get('comparison_only')]
    if not earlier:
        return evidence
    active = [o for o in evidence if not o.get('comparison_only')]
    result = list(active)
    for msg in decision['messages']:
        options = msg.get('quote_options') or []
        if len(options) < 2:
            continue
        route = msg.get('route') or content_route
        current = {o['script_id'] for o in active if o['route'] == route
                   and not (o.get('reference_window') or o.get('party_reference'))}
        if not current.intersection(options):
            continue
        shared = set(options) - current
        for other in decision['messages']:
            if other is not msg and (other.get('route') or content_route) == route:
                shared.difference_update(other.get('quote_options') or [other.get('script_id')])
        for item in earlier:
            if item['route'] == route and item['script_id'] in shared:
                offer = {k: v for k, v in item.items() if k != 'comparison_only'}
                if offer not in result:
                    result.append(offer)
    return result


def without_departure(profile):
    """Drop a withdrawn departure, retaining an independently stated holiday constraint."""
    profile = dict(profile)
    from app.reception_v3.fare_date_source import KEY

    for key in (*DATES[:3], '_departure_check', '_offered_departure_check', '_route_checks', KEY):
        profile.pop(key, None)
    return profile


def _literal_window(profile, text):
    window = profile.get('departure_window')
    return isinstance(window, str) and bool(window.strip()) and window in text


def reconcile_reference_reply(decision, context):
    """A citation identifies the speaker, not a row in a grouped reference fare."""
    reply, previous = consultation._short_reply(context)
    if not consultation.reference_fare(previous) or previous.get('question_topic') == 'departure':
        return decision
    text = reply.get('content') or ''
    if mentions_departure_time(text):
        return decision
    profile = decision.get('profile') or {}
    needs = decision.get('need_evidence') or []
    if any(n.get('topic') == 'departure' and n.get('status') in ('undecided', 'declined')
           and n.get('message_id') == reply['id'] and not consultation._need_error(n, context) for n in needs):
        return decision
    # Keep a customer's own broad description (e.g. a season), without
    # silently converting it to specific dates taken from the tariff.
    literal = _literal_window(profile, text)
    unsupported = {key for key in DATES[:3] if key in profile
                   and not (key == 'departure_window' and literal)}
    for key in ('_departure_check', '_offered_departure_check'):
        check = profile.get(key)
        if isinstance(check, dict) and check.get('origin') == 'customer':
            unsupported.add(key)
    if not unsupported:
        return decision
    result = {**decision, 'profile': {k: v for k, v in profile.items() if k not in unsupported}}
    if not literal and needs:
        result['need_evidence'] = [
            n for n in needs if not (n.get('message_id') == reply['id'] and n.get('status') == 'known'
                                     and (n.get('topic') == 'departure' or n.get('topic') == 'travel_scope'
                                          and n.get('date_scope') == 'departure_window'))]
    return result


def reconcile_dates(context, decision, checks, log):
    """A date lookup does not give a draft permission to write customer dates."""
    scoped = reconcile_reference_reply(decision, context)
    if scoped is not decision:
        decision.update(scoped)
        log['date_update'] = 'unsupported'
    proposed = decision['profile']
    from app.reception_v3.fare_date_source import KEY
    for key in ('_departure_check', '_offered_departure_check', '_route_checks', KEY):
        proposed.pop(key, None)
    if context.get('event') != 'customer_message':
        return
    pending = {m.get('id') for m in context.get('buffered_questions', []) if m.get('id')}
    incoming = [m for m in context.get('messages', []) if m.get('direction') == 'incoming'
                and not m.get('private') and (not pending or m.get('id') in pending)]
    titles = set(context.get('product_title_message_ids', ()))
    actual = [m for m in (incoming if pending else incoming[-1:]) if m.get('id') not in titles]
    # Only accept a withdrawal from a new, public customer message. A quote
    # from an earlier turn cannot reopen a dated request for annual pricing.
    cites = [n for n in decision.get('need_evidence', []) if n['topic'] in ('departure', 'travel_scope')
             and any(m.get('id') == n['message_id'] for m in actual) and not consultation._need_error(n, context)]
    if any(n['topic'] == 'departure' and n['status'] in ('undecided', 'declined') for n in cites):
        proposed.update(dict.fromkeys(DATES[:3]))
        log['date_update'] = 'withdrawn'
        return
    if context.get('skills', {}).get('market'):
        # On a localized catalog the model already has a cited need slot.
        # Calendar extraction alone authorizes a lookup, not a profile edit.
        from app.reception_v3 import fare_date_source
        from app.reception_v3.party_quotes import current_period
        for field in DATES[:3]:
            proposed.pop(field, None)
        source = fare_date_source.current(context)
        if source and any(n['status'] == 'known' and n['message_id'] in source['sources']
                          and (n['topic'] == 'departure' or n.get('date_scope') == 'departure_window')
                          for n in cites):
            window = current_period(context, context.get('profile') or {})
            if window and fare_date_source.fits(source, window):
                proposed.update(departure_window=window['customer_month'],
                                departure_date_start=window['start'], departure_date_end=window['end'])
    if (not any(key in proposed for key in DATES) or not (titles or checks) or cites
            or any(mentions_departure_time(m.get('content') or '') for m in actual)):
        return
    # A prior advertising title must not erase an independent, verbatim
    # time preference. It still cannot supply calendar dates for that phrase.
    literal = any(_literal_window(proposed, m.get('content') or '') for m in actual)
    for key in DATES:
        if key in proposed and not (key == 'departure_window' and literal):
            proposed.pop(key)
            log['date_update'] = 'unsupported'


def attach_checks(context, decision, checks, selected, suggested):
    """Keep calculation scope even when the customer has not chosen a tour.

    The same slots feed rendering, delivery and the next question. A model
    lookup alone cannot select a product or replace an unrelated suggestion.
    """
    profile = decision['profile']
    if selected in checks:
        profile['_departure_check'] = checks[selected]
    if decision.get('route_choice') == 'recommend':
        if suggested in checks:
            profile['_offered_departure_check'] = checks[suggested]
        return
    if decision.get('action') != 'reply' or not checks:
        return
    from app.reception_v3.party_windows import calendar_for
    from app.reception_v3.party_quotes import quoted_routes

    # The product on the card owns the lookup. A choice without a main
    # route is not an acceptance. Preserve the checked query independently
    # of that choice, using the same product resolver as the renderer.
    bundle = context['skills']
    discussion = (context.get('profile') or {}).get('discussion_route')
    targets = set(quoted_routes(decision, bundle, suggested))
    if not targets and decision.get('route_choice') == 'unchanged':
        targets = {part.get('route') for part in decision['messages'] if part.get('route')}
    # An older recommendation owns its own slot. Never lend it the window
    # of another product just because that product was looked up this turn.
    lookup = discussion or (next(iter(targets)) if len(targets) == 1 else None)
    if (lookup and lookup != selected and lookup in targets and lookup in checks
            and calendar_for(context['skills']['routes'].get(lookup, {}))):
        profile['_offered_departure_check'] = checks[lookup]


def retained_checks(checks, offers, month, context):
    """Persist evidence separately from rendered references, with priority to actual dates."""
    saved = dict(checks)
    for offer in offers:
        if offer.get('reference_window'):
            saved.pop(offer['route'], None)
    if month:
        saved[month['route']] = month
    if saved and context.get('event') == 'customer_message':
        from app.reception_v3 import fare_date_source, party_windows
        from app.reception_v3.party_quotes import current_period
        profile = context.get('profile') or {}
        fresh = current_period(context, profile)
        constraint = fare_date_source.restriction(context, fresh, profile)
        if constraint:
            routes = context['skills']['routes']
            saved = {r: window for r, window in saved.items()
                     if not party_windows.calendar_for(routes.get(r, {})) or fare_date_source.fits(constraint, window)}
            if context['skills'].get('market') and constraint.get('sources'):
                saved = {r: dict(window, date_sources=constraint['sources'])
                         if party_windows.calendar_for(routes.get(r, {})) else window
                         for r, window in saved.items()}
    for field in ('_departure_check', '_offered_departure_check'):
        prior = (context.get('profile') or {}).get(field) or {}
        route = prior.get('route')
        if prior.get('origin') == 'customer' and saved.get(route, {}).get('origin') == 'query':
            from app.reception_v3 import party_windows
            from app.reception_v3.party_quotes import current_period
            # Keep a newer failed check for a multi-leg enquiry as a query.
            # The original customer dates stay in their own profile and
            # archive. A later discount question must not revive that fare.
            spec = context.get('skills', {}).get('routes', {}).get(route, {})
            if party_windows.calendar_for(spec):
                active = current_period(context, context.get('profile') or {})
                if active == {} and not party_windows.available(saved[route].get('result')):
                    continue
                # A dated customer enquiry may replace an earlier lookup. Keep
                # the new source as a query, never as the customer's itinerary.
                # A query alone, including an exploratory date, cannot do this.
                if active and all(active.get(k) == saved[route].get(k) for k in ('start', 'end')):
                    continue
                if active == {}:
                    from app.reception_v3 import fare_date_source
                    dates = fare_date_source.current(context)
                    if dates and saved[route].get('comparison_days') and fare_date_source.fits(dates, saved[route]):
                        continue
                    if (dates and not fare_date_source.fits(dates, prior)
                            and fare_date_source.fits(dates, saved[route])):
                        continue
            saved.pop(route)
    return saved
