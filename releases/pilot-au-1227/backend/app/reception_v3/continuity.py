"""Read-only handover view of the reception session. No model or delivery calls."""
from app.reception_v3 import consultation
from app.reception_v3.contact_policy import DELIVERED, is_invitation, requested_channel
from app.reception_v3.route_choice import rejects_current_route


def _customer(message):
    return message.get('direction') == 'incoming' and message.get('id') and consultation.customer_input(message)


def resume_history_ids(row):
    """Never include private, failed or cancelled messages in the hand-back record."""
    return [m['id'] for m in row.messages if _customer(m) or (
        m.get('id') and not m.get('private') and m.get('direction') == 'outgoing' and m.get('status') in DELIVERED)]


def pending_questions(row):
    """Keep original customer order, including replies interrupted before delivery."""
    state = (row.controls or {}).get('v3', {})
    pending = set(state.get('buffered_questions') or ())
    pending.update(state.get('answering_questions') or ())
    return [m for m in row.messages if _customer(m) and m['id'] in pending]


def preserve_advisor_preference(row, context, decision):
    """The refusal itself may name a channel. Only a newer customer request can reopen it."""
    profile = row.memory or {}
    previous = profile.get('contact_preference')
    if not (previous == 'current_channel_only' or profile.get('contact_capture_declined')
            or previous in (context.get('skills', {}).get('lead_capture', {}).get('channels') or [])):
        return False
    updates = decision.get('profile') or {}
    if updates.get('contact_preference') == 'current_channel_only' or updates.get('contact_capture_declined'):
        return False
    pending = {m.get('id') for m in context.get('buffered_questions', [])}
    newer = []
    for message in reversed(row.messages):
        if not _customer(message):
            continue
        if message.get('advisor_contact_preference') == 'current_channel_only':
            return not requested_channel({**context, 'profile': row.memory, 'buffered_questions': newer}, decision)
        if message['id'] in pending:
            newer.append(message)
    # The customer can also have declined in a model-handled turn. A later
    # profile reset is not affirmative evidence, even when no invitation is sent.
    return not requested_channel({**context, 'profile': profile, 'buffered_questions': newer}, decision)


def advisor_return(context):
    """Only a turn processing questions pending at hand-back gets a brief."""
    history = set(context.get('state', {}).get('operator_resume_history_ids') or ())
    if not history or context.get('event') != 'customer_message':
        return None
    pending = [m['id'] for m in context.get('buffered_questions', []) if _customer(m)]
    if not history.intersection(pending):
        return None
    messages = [m for m in context.get('messages', []) if m.get('id') in history and not m.get('private')]
    incoming = {m['id'] for m in messages if m.get('direction') == 'incoming'}
    replies = []
    live = 'channel_context' in context
    for message in reversed(messages):
        if message.get('direction') != 'outgoing' or message.get('status') not in DELIVERED:
            if live and replies and _customer(message):
                break
            continue
        if live:
            # Public text is already in chat history. Live replies do not
            # carry the rehearsal's explicit per-question acknowledgements.
            if message.get('attribution') not in ('human', 'inferred_human'):
                break
            replies.append({'message_id': message['id']})
            continue
        if message.get('attribution') != 'human' or message.get('v3_kind') != 'advisor':
            break
        replies.append({**_message(message), 'answered_ids': [
            key for key in message.get('answered_ids', []) if key in incoming and key not in pending]})
    if replies:
        return {'replies': replies[::-1], 'pending_ids': pending,
                'instruction': '人工交回。顾问回复属于我方已答。只继续处理 pending_ids 对应的待答事项，保留已知需求与联系偏好。'}


def _evidence(messages, profile):
    needs = dict(profile.get('_consultation_needs') or {})
    party = profile.get('_party_evidence') or {}
    if party.get('kind') == 'actual' and any(profile.get(k) for k in consultation.PARTY_FIELDS):
        needs.setdefault('party', {**party, 'status': 'known'})
    evidence = []
    for topic in consultation.TOPICS:
        item = needs.get(topic) or {}
        source = consultation.source(messages, item.get('message_id'), 'incoming')
        quote = item.get('quote')
        if (source and isinstance(quote, str) and quote.strip() and quote in (source.get('content') or '')
                and item.get('status') in ('known', 'undecided', 'declined')):
            evidence.append({'topic': topic, 'status': item['status'], 'quote': quote, 'message_id': source['id']})
    return evidence


def _message(message):
    text = message.get('content') or ''
    if not text and (message.get('attachments') or message.get('content_type', 'text') != 'text'):
        text = '[图片]' if message.get('content_type') == 'image' else '[附件]'
    return {'message_id': message.get('id'), 'text': text}


def _quote(message):
    return bool(message.get('party_quote') or message.get('post_quote_minutes')
                or message.get('is_trip_quote') or (message.get('script_id') or '').startswith('price'))


def _kind(message):
    if message.get('attribution') in ('human', 'inferred_human'):
        return 'advisor'
    if message.get('content_type') == 'image':
        return 'image'
    if is_invitation(message):
        return 'invitation'
    if _quote(message):
        return 'quote'
    if message.get('proactive'):
        return 'followup'
    return message.get('v3_kind') or 'reply'


def handoff_summary(row):
    """Project current evidence and public delivery facts, never arbitrary profile fields."""
    controls, profile = row.controls or {}, row.memory or {}
    state = controls.get('v3', {})
    human = bool(controls.get('human') or state.get('handoff'))
    current = controls.get('route_variant') or ''
    offer = profile.get('_route_offer') or {}
    selected = offer.get('route') if offer.get('status') == 'accepted' else offer.get('prior_selection')
    discussion = profile.get('discussion_route') or (offer.get('route') if offer.get('status') == 'offered' else '')
    latest = next((m for m in reversed(row.messages) if _customer(m)), None)
    here_only = profile.get('contact_preference') == 'current_channel_only'
    contact_evidence = next((m for m in reversed(row.messages) if _customer(m)
                             and m.get('advisor_contact_preference') == 'current_channel_only'), None)
    sent = [m for m in row.messages if m.get('direction') == 'outgoing' and not m.get('private')
            and m.get('status') in DELIVERED]
    last = sent[-1] if sent else None
    # A price explanation may be split across several messages in the same plan.
    quotes = {m.get('plan_id') or m.get('id') for m in sent if _quote(m)}
    return {
        'owner': 'human' if human else 'ai',
        'handoff_reason': (state.get('handoff_reason') or '') if human else '',
        'current_route': current,
        'selected_route': current if selected == current and not rejects_current_route(current, profile) else '',
        'discussion_route': discussion or '',
        'needs': _evidence(row.messages, profile),
        'contact_declined': bool(profile.get('contact_capture_declined')),
        'current_channel_only': here_only,
        'calls_declined': bool(profile.get('calls_declined')),
        'await_customer': bool(state.get('await_customer')),
        'contact_deferred': bool(state.get('contact_deferred')),
        'contact_evidence': _message(contact_evidence) if here_only and contact_evidence else None,
        'opt_out': bool(state.get('opt_out')),
        'pending_questions': [_message(m) for m in pending_questions(row)],
        'latest_customer': _message(latest) if latest else None,
        'last_delivery': {**_message(last), 'kind': _kind(last), 'status': last['status']} if last else None,
        'delivered': {'quotes': len(quotes),
                      'images': sum(m.get('content_type') == 'image' for m in sent),
                      'invitations': sum(is_invitation(m) for m in sent)},
    }
