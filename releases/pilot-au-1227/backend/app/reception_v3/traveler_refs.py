"""Optional market-only pointers to a person's own travel conditions.

Store no extracted values, free-form labels or verdicts. The model can point
to a public customer turn, never grant eligibility or change party size.
"""
import re

from app.reception_v3.consultation import source


KEY = '_traveler_refs'
TOPICS = ('origin', 'age', 'document', 'service_language', 'alternate_guide')
SLOT = r'^(?:self|guest_[1-9][0-9]?)$'
SCHEMA = {
    'type': 'array', 'maxItems': 24,
    'description': '同团分人条件有新增或更正时可引用本轮客户消息。本人self，同行按首次出现依次guest_1等，'
                   '同人沿用编号，换人勿继承。撤回用withdrawn。不要写姓名、证件号、年龄数值或资格结论。'
                   '明确要英文或双语导游用 alternate_guide，改回中文导游在原人该项用 withdrawn=true。'
                   '仅要英文地图或英文聊天不改变导游。涉及外宾资格仍需核实。',
    'items': {'type': 'object', 'additionalProperties': False,
              'properties': {'traveler': {'type': 'string', 'pattern': SLOT},
                             'topic': {'type': 'string', 'enum': list(TOPICS)},
                             'message_id': {'type': 'string'}, 'withdrawn': {'type': 'boolean'}},
              'required': ['traveler', 'topic', 'message_id']},
}


def _references(context, items, *, pending):
    if not isinstance(items, list) or not context.get('skills', {}).get('market'):
        return []
    if pending and context.get('event') != 'customer_message':
        return []
    entries = []
    for item in items:
        if (not isinstance(item, dict) or set(item) - SCHEMA['items']['properties'].keys()
                or not isinstance(item.get('traveler'), str) or not re.fullmatch(SLOT, item['traveler'])
                or item.get('topic') not in TOPICS or not isinstance(item.get('message_id'), str)
                or type(item.get('withdrawn', False)) is not bool):
            continue
        key = item['message_id']
        msg = source(context.get('messages', []), key, 'incoming')
        if (not msg or not msg.get('content') or msg.get('status') == 'withdrawn'
                or key in context.get('product_title_message_ids', [])):
            continue
        if pending:
            current = source(context.get('buffered_questions', []), key, 'incoming')
            if not current or current.get('content') != msg.get('content'):
                continue
        entries.append(dict(item))
    return entries


def record(log, context, items):
    """Call only after the final decision is accepted. Bad notes are local omissions."""
    if not isinstance(items, list) or len(items) > SCHEMA['maxItems']:
        return
    refs = _references(context, items, pending=True)
    if refs:
        log['traveler_refs'] = refs


def decision_refs(run):
    last = next((item for item in reversed((getattr(run, 'trace', None) or {}).get('logs', []))
                 if item.get('node') == 'reception_v3' and item.get('status') == 'completed'), {})
    return last.get('traveler_refs')


def remember(memory, context, run):
    # Recheck at commit: the message may have been hidden, changed or removed.
    changes = _references(context, decision_refs(run), pending=True)
    if not changes:
        return
    previous = _references(context, memory.get(KEY), pending=False)
    memory[KEY] = _merged(context, previous, changes)


def needs_other_guide(profile):
    """A sourced preference can restrict an existing fare, never grant one."""
    return any(ref.get('topic') == 'alternate_guide' and not ref.get('withdrawn')
               for ref in (profile or {}).get(KEY, []) if isinstance(ref, dict))


def _merged(context, previous, changes):
    order = {m.get('id'): i for i, m in enumerate(context.get('messages', []))}
    latest = {}
    for item in sorted(previous + changes, key=lambda x: order[x['message_id']]):
        latest[item['traveler'], item['topic']] = item
    # Keep withdrawal pointers to prevent an older replay reviving a correction.
    return list(latest.values())


def pricing_context(context, items):
    """Preview only cited customer changes. Commit rechecks them against the original message."""
    if not items or not isinstance(items, list) or len(items) > SCHEMA['maxItems']:
        return context
    changes = _references(context, items, pending=True)
    if not any(c['topic'] in ('document', 'alternate_guide') for c in changes):
        return context
    profile = context.get('profile') or {}
    previous = _references(context, profile.get(KEY), pending=False)
    return {**context, 'profile': {**profile, KEY: _merged(context, previous, changes)}}


def history(context):
    """Annotate the existing original turn only. Never duplicate its text into memory."""
    links = {}
    for ref in _references(context, (context.get('profile') or {}).get(KEY), pending=False):
        if not ref.get('withdrawn'):
            links.setdefault(ref['message_id'], []).append((ref['traveler'], ref['topic']))
    return links
