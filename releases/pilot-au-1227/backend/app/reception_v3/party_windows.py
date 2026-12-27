"""Constrain a flat party tariff to the calendar of the same product."""
import calendar
from datetime import date
import hashlib
import json
import re

from app.reception_v3 import fare_date_source
from app.reception_v3.seasonal_quotes import departure_quote, explicit_date_window, month_answer_window, remaining_reference


def calendar_for(spec):
    if spec.get('party_pricing') and not spec.get('seasonal_pricing'):
        return spec.get('departure_availability')


def _saved(profile, route, spec):
    for key in ('_departure_check', '_offered_departure_check'):
        check = profile.get(key)
        if isinstance(check, dict) and check.get('route') == route:
            return check
    archive = (profile.get('_route_checks') or {}).get(route)
    if isinstance(archive, dict) and archive.get('version') == spec.get('version'):
        return archive
    return {}


def binding(spec, route, profile):
    """A tariff can be unchanged while its dates, notice or calendar have changed."""
    policy = calendar_for(spec)
    if not policy:
        return {}
    prior = _saved(profile, route, spec)
    dates = {k: profile.get(k) for k in ('departure_window', 'departure_date_start', 'departure_date_end',
                                         'holiday_window')}
    scope = {k: prior.get(k) for k in ('start', 'end', 'origin')} if prior else {}
    if prior.get('comparison_days'):
        scope['comparison_days'] = prior['comparison_days']
    terms = [policy, spec.get('rate_service'), dates, scope]
    if restriction := profile.get(fare_date_source.KEY):
        terms.append(restriction)
    digest = hashlib.sha256(json.dumps(terms, sort_keys=True).encode()).hexdigest()
    return {'departure_scope': digest}


def available(window):
    return window is None or (window.get('status') == 'not_seasonal' and window.get('availability_checked'))


def failed_query(context, route):
    """Do not automatically reprice an archived date over a newer failed lookup."""
    spec = context['skills']['routes'].get(route, {})
    if not calendar_for(spec):
        return False
    latest = _saved(context.get('profile') or {}, route, spec)
    return latest.get('origin') == 'query' and not available(latest.get('result'))


def _known_dates(profile, now):
    if profile.get('departure_date_start') and profile.get('departure_date_end'):
        return dict(start=profile['departure_date_start'], end=profile['departure_date_end'])
    text = profile.get('departure_window')
    if not now or not isinstance(text, str) or not text:
        return None
    if len(text) == 7:
        try:
            start = date.fromisoformat(text + '-01')
        except ValueError:
            pass
        else:
            last = start.replace(day=calendar.monthrange(start.year, start.month)[1])
            return dict(start=start.isoformat(), end=last.isoformat())
    return explicit_date_window(text) or month_answer_window(text, now)


def same_period(context, route, checked):
    """Do not calculate a new discount against a different or undated receipt."""
    if not checked:
        return True
    profile = context.get('profile') or {}
    previous = _known_dates(profile, context.get('now')) or _saved(profile, route, context['skills']['routes'][route])
    return all(previous.get(key) == checked[key] for key in ('start', 'end'))


def exact_request_day(context, check):
    """A trial can reuse an established departure, not create a new date fact."""
    from app.reception_v3.consultation import source

    route, day = check['route'], check['start']
    profile = context.get('profile') or {}
    current = fare_date_source.current(context)
    restriction = current or profile.get(fare_date_source.KEY)
    if restriction:
        parts = restriction.get('parts') or []
        if (len(parts) != 1 or not isinstance(parts[0], (tuple, list)) or len(parts[0]) != 3
                or not parts[0][2] or restriction.get('separate_transport')
                or restriction.get('withdrawn') or restriction.get('ambiguous')
                or not fare_date_source.fits(restriction, check)):
            return False
        if current and all(parts[0]):
            return True
        if not restriction.get('sources') or not all(
                source(context.get('messages', []), key, 'incoming') for key in restriction['sources']):
            return False
    if route not in (context.get('route_variant'), profile.get('discussion_route')):
        return False
    previous = _saved(profile, route, context['skills']['routes'][route])
    # A later customer correction may restore the day of an earlier offer.
    # Only the customer's matching date can displace a more recent lookup.
    sources = [previous]
    if restriction and restriction.get('sources'):
        sources.append(profile.get('_offered_departure_check') or {})
    return any(isinstance(s, dict) and s.get('route') == route and s.get('start') == s.get('end') == day
               and (s.get('date_sources') or s.get('origin') == 'customer')
               and (s.get('result') or {}).get('departure_examples') == [day]
               and available(s['result']) for s in sources)


def _enumerated_starts(context, current, source):
    """Split one lookup only when the customer listed every start separately."""
    if ((current.get('result') or {}).get('reason_code') != 'partial_window'
            or len(source['sources']) != 1 or source.get('withdrawn') or source.get('separate_transport')):
        return {}
    first, last = (date.fromisoformat(current[key]).toordinal() for key in ('start', 'end'))
    if last - first + 1 != len(source['parts']):
        return {}
    # The saved day numbers alone cannot distinguish a list from a range.
    from app.reception_v3.contact_policy import fresh_questions
    text = next((m.get('content') for m in fresh_questions(context) if m.get('id') == source['sources'][0]), '')
    tokens = [token for token, _ in fare_date_source._calendar(text or '')]
    if (len(tokens) != len(source['parts']) or re.search(r'\bbetween\s*$', text[:tokens[0].start()], re.I)
            or re.match(r'[日号號]?\s*之[间間]', text[tokens[-1].end():])):
        return {}
    for left, right in zip(tokens, tokens[1:]):
        separator = text[left.end():right.start()].strip().lstrip('日号號').strip()
        if not re.fullmatch(r'[、，,&和与與或及]|(?:,\s*)?(?:and|or|vs\.?)', separator, re.I):
            return {}
    exact = {}
    for ordinal in range(first, last + 1):
        day = date.fromordinal(ordinal).isoformat()
        if not fare_date_source.fits(source, dict(start=day, end=day)):
            return {}
        result = departure_quote(context['skills'], current['route'], day, day, context['now'],
                                 party_size=current['party_size'], group_type=current['group_type'],
                                 traveler_profile=context.get('profile'))
        if not available(result) or day not in result.get('departure_examples', ()):
            return {}
        exact[day] = result
    return exact


def compared_departures(context, current, lookups):
    """A flat price card can cover multiple *requested and checked* days.

    The tool still returns the actual result of each query, including a
    closed date. Only like-for-like checks of the same product in this turn
    participate. This never writes the customer's chosen itinerary.
    """
    route = current['route']
    single = current['start'] == current['end']
    if ((single and len(lookups) < 2) or context.get('event') != 'customer_message'
            or context['skills']['routes'][route].get('rate_service') != 'chinese_guide'):
        return current
    source = fare_date_source.current(context)
    if not source or source.get('ambiguous') or not source['parts'] or not all(
            day for _, _, day in source['parts']):
        return current
    if len(source['parts']) < 2 and not source.get('withdrawn') and not source.get('separate_transport'):
        return current
    if single:
        exact = {start: result for (product, start, end, size, group), result in lookups.items()
                 if product == route and start == end
                 and size == current['party_size'] and group == current['group_type']}
    else:
        exact = _enumerated_starts(context, current, source)
    if len(exact) < 2:
        return current
    verified = sorted(day for day, result in exact.items()
                      if available(result) and result and day in result.get('departure_examples', ())
                      and fare_date_source.fits(source, dict(start=day, end=day)))
    if not verified:
        return current
    first = verified[0]
    return dict(current, start=first, end=first, origin='query',
                comparison_days=verified, result=exact[first])


def review(context, route, profile, *, checks=None):
    """Use the catalog again. A tool date can restrict this fare, never establish a customer fact."""
    from app.reception_v3.party_quotes import _dated_request, current_period
    bundle, now = context['skills'], context.get('now')
    spec = bundle['routes'].get(route, {})
    if not calendar_for(spec):
        return None
    if spec.get('rate_service') == 'chinese_guide':
        from app.reception_v3.traveler_refs import needs_other_guide
        if needs_other_guide(profile):
            return dict(status='check_required', reason_code='guide_scope',
                        reason='本表限中文导游，其他语言或双语导游按独立需求另核。')
    pending = dict(status='check_required', reason='未核實本次適用的出發範圍。')
    saved = _saved(profile, route, spec)
    current = (checks or {}).get(route)
    if checks and route in checks and not current:
        return pending
    # A new, explicit date takes precedence over both the previous tariff and
    # an earlier query. Multi-leg dates stay unresolved until the tool is used.
    fresh = current_period(context, profile) if context.get('event') == 'customer_message' else None
    restriction = fare_date_source.restriction(context, fresh, profile)
    if restriction and fresh is None and not current and bundle.get('market'):
        # Only an already sourced, single calendar window can follow the
        # direct path. The fits() gate below also applies on re-delivery.
        current = restriction.get('window')
    if restriction and bundle.get('market') and not restriction.get('window'):
        # A saved calendar value does not authorize a *new* unresolved
        # question, even when both dates happen to coincide. Only a lookup
        # bound to this exact customer turn can be replayed.
        if saved.get('date_sources') != restriction.get('sources'):
            saved = {}
    if restriction and not bundle.get('market') and not current and (fresh == {} or not saved):
        # Generation sees the new request. Rendering sees the same request
        # in memory. A single day matching an existing departure needs no
        # additional lookup. Never select a leg or expand a whole month.
        known = _known_dates(profile, now)
        if (known and known.get('start') == known.get('end')
                and len(restriction['parts']) == 1 and restriction['parts'][0][2]
                and fare_date_source.fits(restriction, known)):
            current = known
    if fresh == {} and not current:
        # Pending scope and unavailable inventory require different actions.
        # A customer's complete but unassigned date is a tool input, never
        # evidence of the leg they chose or authorization to send a fare.
        if (bundle.get('market') and restriction and not restriction.get('withdrawn')
                and not restriction.get('separate_transport') and not restriction.get('ambiguous')
                and len(restriction.get('parts', [])) == 1 and all(restriction['parts'][0])):
            day = date(*restriction['parts'][0]).isoformat()
            return dict(pending, reason_code='pending_departure',
                        lookup=dict(route=route, start=day, end=day))
        return pending
    if restriction:
        # Evidence for a proposed journey is distinct from the tool's last
        # query and from an older confirmed trip. Re-evaluate the calendar
        # only within its scope. Do not treat the first leg as the tour date.
        prior = saved if fresh is None and fare_date_source.fits(restriction, saved) else None
        if current and not fare_date_source.fits(restriction, current):
            if not prior or available(prior.get('result')):
                return dict(pending, reason_code='unmatched_departure')
        scope = prior if prior and not available(prior.get('result')) else current or prior
        if not scope:
            return dict(pending, reason_code='pending_departure')
    elif fresh is not None:
        scope = fresh or current
    else:
        if not current and failed_query(context, route):
            current = saved
        known = _known_dates(profile, now)
        scope = known or (saved if saved.get('origin') == 'customer' else None) or current or saved
    if not scope:
        if _dated_request(route, profile, (), ()):
            return pending
        return remaining_reference(bundle, route, profile, now) if now else pending
    party = dict(party_size=profile.get('party_size') or profile.get('party_size_min'),
                 group_type=profile.get('group_type') or 'undecided')
    count = party['party_size']
    if (party['group_type'] not in ('shared', 'private', 'undecided')
            or count is not None and (type(count) is not int or count <= 0)):
        return pending

    def check(window):
        start, end = window.get('start'), window.get('end')
        if not now or not start or not end:
            result = window.get('result') or {}
            return result if result.get('status') == 'unavailable' else pending
        result = departure_quote(bundle, route, start, end, now, traveler_profile=profile, **party)
        return dict(result, checked_scope=dict(route=route, start=start, end=end, **party),
                    origin=window.get('origin', 'customer'))

    result = check(scope)
    if available(result) and current and any(current.get(k) != scope.get(k) for k in ('start', 'end')):
        # An unsuccessful lookup for another window cannot fall back to the
        # saved fare. Nor can an exploratory lookup reopen a closed date.
        result = check(current)
    if restriction and available(result) and scope.get('comparison_days'):
        # Recompute every displayed date at delivery, against the current
        # calendar and party. Never trust a cached result from an old draft.
        days = scope['comparison_days']
        if not isinstance(days, list) or not days or days[0] != scope['start']:
            return pending
        for day in days[1:]:
            alternative = dict(start=day, end=day)
            if not fare_date_source.fits(restriction, alternative):
                return pending
            checked = check(alternative)
            if not available(checked) or day not in checked.get('departure_examples', ()):
                return pending
        result = dict(result, comparison_days=days, departure_examples=days)
    return result


def price_view(context):
    """Keep product facts and media, omit ineligible generated tariffs from the model's Skill."""
    bundle = context['skills']
    routes = {}
    for route, spec in bundle['routes'].items():
        if not available(review(context, route, context.get('profile') or {})):
            routes[route] = dict(spec, scripts=[s for s in spec.get('scripts', []) if not s.get('quote_group_type')])
    return dict(bundle, routes={**bundle['routes'], **routes}) if routes else bundle


UNAVAILABLE = ('本线人数价表和历史金额不适用于本次出行或服务条件。保留客户预算及其他答疑，结合可行路线比较天数和取舍。'
               '改期或换线按对应产品另核，不把建议当作选择。')
