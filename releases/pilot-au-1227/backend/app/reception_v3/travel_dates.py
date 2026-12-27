"""Calendar arithmetic for a window interpreted by the conversation model.

No customer-text classification or tour/transfer policy lives here. The model
supplies the itinerary duration and buffers from the applicable business facts.
"""
from datetime import date, timedelta


def departure_view(check, checked_routes):
    """A price/date lookup is scoped to one request, independent of other lookups.

    The persisted result stays unchanged. Expose its inputs with the tool response
    so that matching dates across two products cannot stand in for a transfer.
    """
    scope = {key: check[key] for key in ('route', 'start', 'end', 'party_size', 'group_type')}
    scope['inventory_confirmed'] = False
    scope['cross_route_connection'] = '未核实'
    if len(checked_routes) > 1:
        scope['independent_products'] = list(checked_routes)
        scope['requires_verification'] = ['分团及中间停留资格', '跨团证件覆盖', '接送和交通衔接']
    return {**check['result'], 'checked_scope': scope}


def consultation_window(calculator, context, view, *, traveler='', **args):
    """A tool can test arithmetic, but cannot confirm a person's time allowance."""
    from app.reception_v3.consultation import travel_basis

    if not isinstance(traveler, str):
        raise ValueError('invalid_traveler')
    basis = travel_basis(view, traveler)
    if 'scope_evidence' in args:
        # A quotation in a tool call does not establish its meaning.
        args.pop('scope_evidence')
        basis = dict(state='unsupported', customer_scope='unspecified', source=None)
    if basis['state'] == 'unknown' and not traveler:
        return {**calculator(**args), 'journey': {**basis, 'fit': '仅为输入条件试算'}}
    if traveler:
        basis['traveler'] = traveler
    window = context.get('profile', {}).get('holiday_window') or {}
    if 'available_days' in basis:
        window = {'available_days': basis.pop('available_days')}
    elif not isinstance(window, dict) or window.get('scope') != 'whole_trip':
        window = {}
    supplied = {k: args[k] for k in ('start', 'end', 'available_days') if args.get(k) is not None}
    matches = supplied and all(window.get(k) == v for k, v in supplied.items())
    if basis['customer_scope'] != 'whole_trip' or not matches:
        # A date range requires matching dates. Equal spans cannot prove a departure.
        for key in supplied:
            args.pop(key)
        basis['fit'] = '未核实个人假期，仅列行程所需天数'
    return {**calculator(**args), 'journey': basis}


def calculate_travel_window(itinerary_days, days_before, days_after, *,
                            start=None, end=None, available_days=None):
    values = {'itinerary_days': itinerary_days, 'days_before': days_before,
              'days_after': days_after, 'available_days': available_days}
    for name, value in values.items():
        if name == 'available_days' and value is None:
            continue
        minimum = 0 if name in ('days_before', 'days_after') else 1
        if type(value) is not int or not minimum <= value <= 730:
            raise ValueError(f'{name}_must_be_integer_between_{minimum}_and_730')
    if (start is None) != (end is None):
        raise ValueError('start_and_end_required_together')
    first = last = None
    if start is not None:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        span = (last - first).days + 1
        if not 1 <= span <= 730:
            raise ValueError('travel_window_must_be_1_to_730_days_inclusive')
        if available_days is not None and available_days != span:
            raise ValueError('available_days_conflicts_with_dates')
        available_days = span
    required = itinerary_days + days_before + days_after
    result = {**values, 'available_days': available_days, 'required_total_days': required,
              'calendar_nights_on_itinerary': itinerary_days - 1,
              'counting': 'inclusive_calendar_days',
              'scope': 'duration_only_not_departure_or_flight_availability'}
    if available_days is not None:
        fits = available_days >= required
        result.update(fits_duration=fits, shortfall_days=max(0, required - available_days),
                      available_itinerary_days=max(0, available_days - days_before - days_after))
        if first is not None:
            # Empty windows must never be passed on as possible departures.
            result['possible_departure_window'] = ({
                'start': (first + timedelta(days=days_before)).isoformat(),
                'end': (last - timedelta(days=days_after + itinerary_days - 1)).isoformat(),
            } if fits else None)
    return result
