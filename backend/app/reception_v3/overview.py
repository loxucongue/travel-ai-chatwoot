"""Present approved Tibet overviews before intake and first-quote illustrations."""
def overview_group(route, spec):
    if route and route.startswith(('tibet_', 'peach_')):
        return next((k for k in spec.get('introduction_sequence', ())
                     if k in ('itinerary_overview', 'itinerary')), None)


def quote_for_preview(message):
    return bool(message.get('is_trip_quote') or message.get('quote_options')
                or (message.get('script_id') or '').startswith('price') and not message.get('text'))


def first_look(db, row, bundle, route, materials=None):
    from app.material_library import candidate_materials, resolve_materials, tenant_for_session
    from app.reception_v3.material_rules import itinerary_previews
    from app.reception_v3.route_choice import rejects_current_route
    from app.reception_v3.seasonal_quotes import seasonal_group
    from app.reception_v3.traveler_documents import scoped_text

    spec = bundle['routes'].get(route, {})
    key = overview_group(route, spec)
    if not key or rejects_current_route(route, row.memory or {}):
        return []
    group = seasonal_group(spec['groups'][key], row.memory or {})
    tenant = tenant_for_session(db, row)
    if not tenant:
        return []
    text = scoped_text(group.get('text', ''), row.memory or {})
    result = []
    if group.get('assets'):
        if materials is None:
            materials = candidate_materials(db, tenant)
        assets = itinerary_previews(bundle, materials, row.messages, row.memory).get(route, {}).get('assets', [])
        approved = {a['key']: a for a in assets if a['key'] in group['assets']}
        if not approved:
            return []
        if any(a['already_delivered'] for a in approved.values()):
            # An incoming message may cancel the caption between the two sends.
            ours = [m for m in row.messages if m.get('overview_route') == route
                    and m.get('direction') == 'outgoing'
                    and m.get('status') in ('sent','submitted','delivered','read','simulated_delivered')]
            if text and any(m.get('asset_key') in approved for m in ours) and not any(m.get('content') for m in ours):
                return [{'content':text, 'content_type':'text', 'overview_route':route}]
            return []
        image = next(k for k in group['assets'] if k in approved)
        try:
            media = resolve_materials(db, [image], route, tenant)
        except ValueError as exc:
            import logging
            logging.getLogger(__name__).warning('overview_unavailable route=%s error=%s', route, type(exc).__name__)
            return []
        if not media:
            return []
        result.append({**media[0], 'content': '', 'overview_route': route})
    if text and not any(m.get('direction') == 'outgoing'
                        and m.get('status') in ('sent','submitted','delivered','read','simulated_delivered')
                        and (m.get('content') == text or (m.get('overview_route') == route and m.get('content')))
                        for m in row.messages):
        result.append({'content': text, 'content_type': 'text', 'overview_route': route})
    return result

