"""Route-scoped citations. They are history, never input to eligibility or price calculations."""
from app.reception_v3.consultation import source
from app.reception_v3.route_choice import reply_route

KEY = '_product_notes'
TOPICS = ('departure', 'travel_scope', 'concern', 'documents')


def remember(memory, context, decision):
    routes = context.get('skills', {}).get('routes', {})
    route = reply_route(decision, context.get('profile'), context.get('route_variant'))
    if not route or route not in routes or context.get('event') != 'customer_message':
        return
    # A comparison is not permission to assign a single date or concern to either side.
    references = {m.get('route') for m in decision.get('messages', []) if m.get('route')}
    references.update(e.get('route') for e in decision.get('comparison_evidence', []))
    if references - {route}:
        return
    pending = {q.get('id') for q in context.get('buffered_questions', []) if not q.get('private')}
    existing = memory.get(KEY) or {}
    version = routes[route].get('version')
    saved = existing.get(route, {})
    notes = dict(saved.get('topics', {})) if saved.get('version') == version else {}
    changed = False
    for topic, item in (memory.get('_consultation_needs') or {}).items():
        if topic not in TOPICS or item.get('message_id') not in pending:
            continue
        # Take only evidence already accepted by consultation.memory_updates.
        if item not in decision.get('need_evidence', []):
            continue
        changed = True
        notes.pop(topic, None)
        if item.get('status') == 'known' and 0 < len(item.get('quote', '')) <= 180:
            notes[topic] = {'message_id': item['message_id'], 'quote': item['quote']}
    if changed:
        memory[KEY] = {k: v for k, v in existing.items() if k in routes}
        memory[KEY][route] = {'version': version, 'topics': notes}


def history(context, route):
    """Project small excerpts from visible customer turns on return to the same product."""
    spec = context['skills']['routes'].get(route)
    saved = ((context.get('profile') or {}).get(KEY) or {}).get(route)
    if not spec or not saved or saved.get('version') != spec.get('version'):
        return {}
    result = {}
    for topic, ref in saved['topics'].items():
        message = source(context.get('messages', []), ref['message_id'], 'incoming')
        if message and ref['quote'] in (message.get('content') or ''):
            result[topic] = ref
    return result
