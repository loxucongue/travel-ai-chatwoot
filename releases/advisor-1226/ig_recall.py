"""Appended to reception_v3.live. Only authenticated structured IG recalls count."""


def ig_deleted(payload):
    attrs = payload.get('content_attributes')
    return (isinstance(attrs, dict) and attrs.get('deleted') is True
            and not attrs.get('external_echo') and not payload.get('private')
            and message_direction(payload.get('message_type')) == 'incoming')


def ig_tombstone(conversation, message):
    return ((getattr(message, 'content_attributes', None) or {}).get('deleted') is True and message.direction == 'incoming'
            and conversation.inbox.channel_type == 'Channel::Instagram')


def _ig_description(original):
    """Return only controlled categories. Never splice user text, IDs, URLs or filenames."""
    import re
    if not original:
        return '訊息'
    attrs = original.content_attributes or {}
    if attrs.get('deleted'):
        return '訊息'
    if original.attachments:
        first = original.attachments[0]
        kind = first.get('file_type') if isinstance(first, dict) else None
        return {'ig_post': 'IG 貼文分享', 'image': '圖片', 'video': '影片', 'audio': '語音',
                'ig_reel': 'IG 短片分享', 'sticker': '貼圖'}.get(kind, '附件')
    text = (original.content or '').strip()
    if original.content_type == 'reaction' or attrs.get('is_reaction') is True:
        return '表情回應'
    if re.fullmatch(r'(?:👍|❤️?|❤|👏|🙏|😊|😍|😂)[🏻-🏿]?', text):
        return '表情符號'
    if re.fullmatch(r'(?:請問|想了解|想問)?(?:團費|價格|費用|價錢)(?:是多少|多少|多少錢)?(?:呢|嗎)?[？?！!。]?', text):
        return '文字訊息（詢問費用）'
    if re.fullmatch(r'(?:請問|想了解|想問)?(?:團期|幾號出發|何時出發|出發日期)(?:呢|嗎)?[？?！!。]?', text):
        return '文字訊息（詢問團期）'
    return '文字訊息' if text else '訊息'


def _ig_available(conversation, config, allowed):
    inbox = conversation.inbox
    return (settings.app_profile == 'live_reply' and settings.outbound_enabled
            and config.get('enabled') and config.get('channel') == 'chatwoot'
            and config.get('bot_id') and config.get('agent_id')
            and 'handoff.created' in config.get('event_types', [])
            and inbox.tenant_id == conversation.tenant_id and inbox.channel_type == 'Channel::Instagram'
            and inbox.chatwoot_inbox_id in allowed and inbox.status == 'active' and inbox.ai_enabled)


def _ig_note(db, conversation, message, description, received_at):
    from datetime import timezone
    from sqlalchemy.dialects.sqlite import insert
    from app.models import AdvisorAssignment, Notification, NotificationDelivery
    from app.operations import setting_value
    from app.reception_rollout import reception_inbox_ids
    config = setting_value(db, 'notification_settings', {})
    if not _ig_available(conversation, config, reception_inbox_ids(db)):
        return
    event = 'instagram.withdrawn'
    key = f'{event}:{message.chatwoot_message_id}'
    # Same transaction as the tombstone and generation invalidation. No task,
    # SLA, label or assignment. Replays and ambiguous receipts never requeue.
    reserved = db.scalar(insert(AdvisorAssignment).values(
        conversation_state_id=conversation.id, event_key=key, event_type=event,
        action='notify', status='synced', rule_name='IG 撤回訊息',
        payload={'message_id': message.chatwoot_message_id, 'inbox_id': conversation.inbox.chatwoot_inbox_id}
    ).on_conflict_do_nothing(index_elements=['conversation_state_id', 'event_key'])
      .returning(AdvisorAssignment.id))
    if not reserved:
        return
    when = dt(received_at).astimezone(timezone(timedelta(hours=8))).strftime('%m/%d %H:%M:%S')
    note = Notification(tenant_id=conversation.tenant_id, event_type=event,
        conversation_id=conversation.chatwoot_conversation_id, title='IG 撤回訊息',
        body=f'IG 訊息撤回 · {when}（台北時間）\n客人撤回了一則{description}。請以仍可見的訊息為準。')
    db.add(note)
    db.flush()
    db.get(AdvisorAssignment, reserved).notification_id = note.id
    db.add(NotificationDelivery(notification_id=note.id))


def ig_note_target(db, note, config, allowed):
    from app.models import AdvisorAssignment
    record = db.scalar(select(AdvisorAssignment).where(AdvisorAssignment.notification_id == note.id,
        AdvisorAssignment.event_type == 'instagram.withdrawn', AdvisorAssignment.status == 'synced'))
    if not record:
        return None
    conversation = db.get(ConversationState, record.conversation_state_id)
    if (not conversation or conversation.tenant_id != note.tenant_id
            or conversation.chatwoot_conversation_id != note.conversation_id
            or not _ig_available(conversation, config, allowed)
            or record.payload.get('inbox_id') != conversation.inbox.chatwoot_inbox_id):
        return None
    message = db.scalar(select(MessageEvent).where(MessageEvent.conversation_state_id == conversation.id,
        MessageEvent.chatwoot_message_id == record.payload.get('message_id')))
    if message and not message.private and ig_tombstone(conversation, message):
        return conversation.inbox.chatwoot_inbox_id


def _ig_revoke(db, row, mid):
    """Drop the input and pending work for this turn. Leave ownership and other turns alone."""
    from app.automation_models import AutomationRun
    if not row:
        return False
    target = f'cw-{mid}'
    inputs = [m['id'] for m in row.messages if m.get('direction') == 'incoming']
    if target not in inputs:
        return False
    value = service.state(row)
    buffered = value.get('buffered_questions', [])
    remaining = [key for key in buffered if key != target]
    current = inputs[-1] == target or target in buffered
    original = next(m for m in row.messages if m.get('id') == target)
    # Do not cancel a quote that was already queued before this input.
    index = row.messages.index(original)
    protected = {m.get('plan_id') for m in row.messages[:index] if m.get('status') in ('draft', 'submitting')
                 and not m.get('proactive') and m.get('plan_id')}
    # Keep stable timeline positions without making the tombstone a model input.
    row.messages = [dict(id=target, direction='withdrawn', status='withdrawn',
                         timeline_sequence=m.get('timeline_sequence'))
                    if m.get('id') == target else m for m in row.messages]
    if not buffered:
        # A just-finished model run may have recorded a withdrawn contact or
        # travel preference before its first draft reached the channel.
        run = db.scalar(select(AutomationRun).where(AutomationRun.session_id == row.id,
            AutomationRun.module == 'reply').order_by(AutomationRun.id.desc()).limit(1))
        snapshot = run.input_snapshot if run else {}
        questions = snapshot.get('buffered_questions') or []
        if any(m.get('id') == target for m in questions):
            current = True
            if isinstance(snapshot.get('profile'), dict):
                keep = {k:v for k,v in (row.memory or {}).items() if k == 'contact_capture_declined' and v}
                row.memory = {**snapshot['profile'], **keep}
            if any(m.get('status') == 'draft' and m.get('run_id') == run.id for m in row.messages):
                remaining = [m['id'] for m in questions if m.get('id') in inputs and m['id'] != target]
    # Revoke a recorded contact from an older turn only with matching evidence.
    contact = (row.memory or {}).get('contact_value')
    if contact and str(contact).strip() in str(original.get('content', '')) and not any(
            str(contact).strip() in str(m.get('content', '')) for m in row.messages if m.get('direction') == 'incoming'):
        row.memory = {k:v for k,v in row.memory.items() if k not in ('contact_value','contact_channel','contact_status')}
    if not current:
        return False
    row.generation += 1  # Late model completions must fail the generation check.
    row.messages = [{**m, 'status':'cancelled', 'cancel_reason':'ig_withdrawn'}
                    if m.get('status') == 'draft' and m.get('plan_id') not in protected else m for m in row.messages]
    for key in ('failed_event', 'attempts', 'retry_at', 'last_error', 'merge_started_at', 'model_not_before',
                'interaction_pending', 'interaction_round', 'interaction_appointment', 'appointment_pending',
                'post_quote_pending', 'alternative_pending', 'followup_return', 'followup_anchor',
                'route_review_pending', 'departure_review_pending', 'handoff_after_plan', 'company_handoff_pending'):
        value.pop(key, None)
    if value.get('intake_status') in ('sending', 'waiting'):
        value['intake_status'] = 'done'
    resume = (remaining and row.controls.get('simulation', {}).get('status') == 'running'
              and not row.controls.get('human') and not value.get('handoff'))
    if value.get('delivery_plan_id') not in protected:
        value.pop('pending_fare', None)
        value.update(delivery_plan_id=None, delivery_kind=None, delivery_due_at=None)
    value.update(buffered_questions=remaining, pending_event='customer_message' if resume else None,
                 intake_deadline=None, next_check_at=None,
                 next_check_minutes=None, last_reason='ig_withdrawn')
    row.due_at = utcnow() if resume else None
    service.save(row, value)
    return True


def reconcile_ig_recalls(db, conversation, row):
    """Lazy local catch-up on a live turn, including pre-upgrade and recovery-timer mirrors.

    No historical alerts or channel reads. The indexed message lookup is limited to
    the current conversation; the scheduler never scans the dormant population.
    """
    if (not conversation or row.environment != 'live' or row.conversation_state_id != conversation.id
            or conversation.inbox.channel_type != 'Channel::Instagram'):
        return False
    inputs = {m.get('id') for m in row.messages if m.get('direction') == 'incoming'}
    if not inputs:
        return False
    deleted = db.execute(select(MessageEvent.chatwoot_message_id, MessageEvent.content_attributes).where(
        MessageEvent.conversation_state_id == conversation.id, MessageEvent.direction == 'incoming',
        MessageEvent.private.is_(False), MessageEvent.content_attributes['deleted'].as_boolean().is_(True)
    ).order_by(MessageEvent.chatwoot_message_id.desc()))
    matches = [mid for mid, attrs in deleted if attrs.get('deleted') is True
               and not attrs.get('external_echo') and f'cw-{mid}' in inputs]
    if not matches:
        return False
    generation = row.generation
    for mid in matches:
        _ig_revoke(db, row, mid)
    if row.generation == generation:
        # An older withdrawn turn can be present in an in-flight model context.
        # Invalidate that context, leaving newer customer questions and quotes intact.
        row.generation += 1
        value = service.state(row)
        if value.get('pending_event') in ('silence_due', 'interaction_due'):
            value['pending_event'] = None
            row.due_at = None
        if any(m.get('proactive') and m.get('status') == 'draft' for m in row.messages):
            row.messages = [{**m, 'status':'cancelled', 'cancel_reason':'ig_withdrawn'}
                            if m.get('proactive') and m.get('status') == 'draft' else m for m in row.messages]
            if not any(m.get('status') == 'draft' for m in row.messages):
                value.update(delivery_plan_id=None, delivery_kind=None, delivery_due_at=None)
        for key in ('interaction_pending', 'post_quote_pending', 'alternative_pending'):
            value.pop(key, None)
        value.update(next_check_at=None, next_check_minutes=None)
        service.save(row, value)
    _ig_restore_latest(db, conversation)
    return True


def _ig_restore_latest(db, conversation):
    # A withdrawn arrival cannot extend the delivery window.
    valid = select(MessageEvent).where(MessageEvent.conversation_state_id == conversation.id,
        MessageEvent.private.is_(False), MessageEvent.direction.in_(['incoming', 'outgoing']),
        MessageEvent.content_attributes['deleted'].as_boolean().is_not(True)
    ).order_by(MessageEvent.chatwoot_message_id.desc())
    latest = db.scalar(valid.limit(1))
    last_customer = db.scalar(valid.where(MessageEvent.direction == 'incoming').limit(1))
    conversation.last_message = latest.content if latest else ''
    conversation.last_customer_message_at = last_customer.created_at if last_customer else None


def consume_ig_recall(db, event, current):
    """Intercept before the usual mirror replaces the original with the placeholder."""
    from app.models import InboxBinding
    from app.conversation_mirror import upsert_mirrors
    payload = event.payload
    remote = payload.get('conversation') or {}
    if (event.event not in ('message_updated', 'message_created')
            or message_direction(payload.get('message_type')) != 'incoming'
            or payload.get('private') or not payload.get('id') or not remote.get('id')
            or remote.get('channel') not in (None, 'Channel::Instagram')):
        return False
    connection = db.get(ChatwootConnection, event.connection_id)
    if not connection or connection.account_id != getattr(event,'account_id', None):
        return False
    inbox = db.scalar(select(InboxBinding).where(InboxBinding.tenant_id == connection.tenant_id,
        InboxBinding.chatwoot_inbox_id == event.inbox_id, InboxBinding.channel_type == 'Channel::Instagram'))
    if not inbox:
        return False
    if ((payload.get('account') or {}).get('id') != connection.account_id
            or remote.get('inbox_id', event.inbox_id) != event.inbox_id):
        return ig_deleted(payload)
    conversation = db.scalar(select(ConversationState).where(ConversationState.tenant_id == connection.tenant_id,
        ConversationState.chatwoot_conversation_id == remote['id']))
    if conversation and conversation.inbox_binding_id != inbox.id:
        return ig_deleted(payload)
    original = db.scalar(select(MessageEvent).where(MessageEvent.conversation_state_id == conversation.id,
        MessageEvent.chatwoot_message_id == payload['id'])) if conversation else None
    if original and (original.private or original.direction != 'incoming'):
        return ig_deleted(payload)
    # Late create/update events must never resurrect the input.
    if original and ig_tombstone(conversation, original):
        row = session_for(db, conversation.id)
        if row:
            reconcile_ig_recalls(db, conversation, row)
        return True
    if not ig_deleted(payload):
        return False
    description = _ig_description(original)
    if not original:
        conversation, original, _, _ = upsert_mirrors(db, event, side_effects=False, update_controls=False)
        if not conversation or not original:
            return True
    original.content, original.attachments, original.content_attributes = '', [], {'deleted':True}
    row = session_for(db, conversation.id)
    _ig_revoke(db, row, original.chatwoot_message_id)
    _ig_restore_latest(db, conversation)
    if (current and event.event == 'message_updated' and connection.account_id == settings.live_reply_account_id):
        _ig_note(db, conversation, original, description, event.received_at)
    return True


def ig_block_recalled_send(db, conversation, row, history):
    """The remote read can see a withdrawal before its webhook reaches the scheduler."""
    blocked = False
    for message in history:
        if ig_deleted(message):
            blocked |= _ig_revoke(db, row, message['id'])
    return blocked
