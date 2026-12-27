"""Private, idempotent notices for an unresolved first Messenger message."""


def _notice_agent(db, conversation):
    from sqlalchemy import select
    from app.models import AppSetting

    # Bypass stale ORM settings when the team disables notices during a
    # history lookup. Validate and use the same settings for this reservation.
    config = db.scalar(select(AppSetting.value).where(AppSetting.key == 'notification_settings')) or {}
    if (
        conversation
        and conversation.status == 'open'
        and conversation.inbox
        and conversation.inbox.tenant_id == conversation.tenant_id
        and conversation.inbox.channel_type == 'Channel::FacebookPage'
        and conversation.inbox.ai_enabled
        and conversation.inbox.status == 'active'
        and conversation.ai_mode == 'enabled'
        and conversation.ai_label_present
        and conversation.effective_ai_state == 'AI_ACTIVE'
        and config.get('enabled')
        and config.get('channel') == 'chatwoot'
        and config.get('bot_id')
        and config.get('agent_id')
        and 'handoff.created' in config.get('event_types', [])
    ):
        return config['agent_id']
    return None


def context_notice_enabled(db, conversation) -> bool:
    return _notice_agent(db, conversation) is not None


def context_notice(db, conversation, *, expected_ids=None) -> bool:
    """Queue at most one private note in the same transaction as the intake decision."""
    import re
    from sqlalchemy import select
    from sqlalchemy.dialects.sqlite import insert
    from app.models import AdvisorAssignment, MessageEvent, Notification, NotificationDelivery

    agent_id = _notice_agent(db, conversation)
    if agent_id is None:
        return False
    # Keep this separate from handoff.created. No task, assignment, label or SLA.
    event = 'context.missing'
    public = db.scalars(
        select(MessageEvent)
        .where(
            MessageEvent.conversation_state_id == conversation.id,
            MessageEvent.status.is_(None) | MessageEvent.status.not_in(('failed', 'cancelled')),
            MessageEvent.private.is_(False),
            MessageEvent.direction.in_(['incoming', 'outgoing']),
        )
        .order_by(MessageEvent.chatwoot_message_id)
    ).all()
    if not public or any(m.direction != 'incoming' for m in public):
        return False
    anchor = [m.chatwoot_message_id for m in public]
    # The mirror can advance independently of this session generation.
    if expected_ids is not None and set(anchor) != expected_ids:
        return False
    reserved = db.scalar(
        insert(AdvisorAssignment)
        .values(
            conversation_state_id=conversation.id,
            event_key=event,
            event_type=event,
            action='notify',
            agent_id=agent_id,
            rule_name='疑似缺少前文',
            status='synced',
            payload={'message_ids': anchor},
        )
        .on_conflict_do_nothing(index_elements=['conversation_state_id', 'event_key'])
        .returning(AdvisorAssignment.id)
    )
    if reserved is None:
        record = db.scalar(
            select(AdvisorAssignment).where(
                AdvisorAssignment.conversation_state_id == conversation.id, AdvisorAssignment.event_key == event
            )
        )
        pending = db.scalar(
            select(NotificationDelivery).where(NotificationDelivery.notification_id == record.notification_id)
        )
        # An extra confirmation can reach Chatwoot before our local mirror.
        # Only revive a confirmed pre-submit cancellation on a newly validated
        # turn. Delivered and ambiguous submissions are never replayed.
        previous = record.payload['message_ids']
        if (
            pending
            and pending.status == 'cancelled'
            and pending.error_code == 'context_changed'
            and len(anchor) > len(previous)
            and anchor[: len(previous)] == previous
        ):
            pending.status, pending.error_code = 'pending', None
        if pending and pending.status in ('pending', 'retry'):
            record.payload = {'message_ids': anchor}
        return True
    # Never allow customer-supplied Markdown, links or arbitrary @mentions in a note.
    text = (public[0].content or '').strip()
    excerpt = f'「{text}」' if re.fullmatch(r'[\u3400-\u9fff]{1,16}', text) else ''
    note = Notification(
        tenant_id=conversation.tenant_id,
        event_type=event,
        target_agent_id=agent_id,
        conversation_id=conversation.chatwoot_conversation_id,
        title='疑似缺少前文',
        body=f'場景：疑似缺少前文\n客戶首句{excerpt}可能在回覆先前的私訊，暫未自動開場。請到 Facebook 查看原始對話並接續回覆。',
    )
    db.add(note)
    db.flush()
    db.get(AdvisorAssignment, reserved).notification_id = note.id
    db.add(NotificationDelivery(notification_id=note.id))
    return True
