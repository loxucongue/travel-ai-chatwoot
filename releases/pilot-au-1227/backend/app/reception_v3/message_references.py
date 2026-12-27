"""Resolve explicit catalog references without inferring customer intentions."""
from app.reception_v3.route_understanding import DecisionContractError


def publish_group_references(spec):
    """Separate direct-send actions from working notes in a mixed legacy package.

    Facts, material rules, timers and introductions keep their own source groups.
    An active fixed answer with the same id is a separate, reviewed text.
    """
    public = set(spec.get('introduction_sequence') or ()) | set(spec.get('switch_introduction_sequence') or ())
    policy = spec.get('followup_policy') or {}
    if policy.get('enabled'):
        public.update(policy.get('daily_sequence') or ())
    for key, group in spec.get('groups', {}).items():
        group.setdefault('audience', 'customer' if key in public else 'reference')


def scripts(bundle, route):
    result = {s['id']: {'text': s['text'], 'assets': []}
              for s in bundle.get('common_scripts', []) if s.get('enabled', True)}
    result.update({s['id']: {'text': s['answer_text'], 'assets': s.get('asset_ids', [])}
                   for s in bundle['routes'].get(route, {}).get('scripts', []) if s.get('status') == 'active'})
    for key, group in bundle['routes'].get(route, {}).get('groups', {}).items():
        if group.get('audience', 'customer') == 'customer':
            result.setdefault(key, {'text': group['text'], 'assets': group['assets']})
    return result


def message_route(bundle, message, default, *, before_pricing=False):
    """A message can quote another product without changing conversation ownership.

    Old decisions have no per-message route. Only an exact, unique catalog ID
    can supply that missing namespace; shared IDs require an explicit route.
    """
    explicit = message.get('route', '')
    route = explicit or default
    if route and route not in bundle['routes']:
        raise DecisionContractError('message_route_not_in_catalog')
    reference = message.get('script_id') or ''
    if before_pricing:
        from app.reception_v3.party_quotes import direct_action
        if direct_action(reference, route):
            return route
    keys = ([reference] if reference and (not message.get('text') or reference.startswith('price')) else []) + message.get('quote_options', [])
    if not keys or all(k in scripts(bundle, route) for k in keys):
        return route
    # Modern decisions always carry a route field, even when it is blank.
    # A globally unique id still cannot choose a different product for them.
    if 'route' not in message:
        matches = [r for r in bundle['routes'] if all(k in scripts(bundle, r) for k in keys)]
        if len(matches) == 1:
            return matches[0]
    raise DecisionContractError('message_script_reference_invalid:' + ','.join(keys))


class PriceReferenceError(DecisionContractError):
    """An enabled product was resolved, but its price reference was not."""

    def __init__(self, product):
        super().__init__('party_quote_not_validated')
        self.product = product


def validate_references(decision, bundle, default):
    from app.reception_v3.party_quotes import structured_quote

    missing = None
    for message in decision['messages']:
        try:
            message_route(bundle, message, default)
        except DecisionContractError as exc:
            route = message.get('route') or default
            if (not structured_quote(message) or route not in bundle['routes']
                    or not str(exc).startswith('message_script_reference_invalid:')):
                raise
            # Check every other reference before permitting an independent answer.
            if missing is None:
                missing = PriceReferenceError(route)
    if missing is not None:
        raise missing
