"""Keep existing Chatwoot delivery guards. Extend only the private context event."""


def patch_context_dispatch(source: str) -> str:
    def change(old, new):
        nonlocal source
        if source.count(old) != 1:
            raise ValueError('unexpected notification dispatcher: ' + old)
        source = source.replace(old, new)

    change('        allowed_inboxes = reception_inbox_ids(db)', '''        allowed_inboxes = reception_inbox_ids(db)
        context_target = None
        if notification.event_type == 'context.missing':
            context_target = _context_target(db, notification, delivery, allowed_inboxes)
            if not context_target:
                db.commit()
                return True''')
    change('explicit_notification = db.scalar(', 'explicit_notification = not context_target and db.scalar(')
    change("if payload['event'] in ('handoff.created', 'handoff.overdue')",
           "if payload['event'] in ('handoff.created', 'handoff.overdue', 'context.missing')")
    change('            agents = normalize_collection(client.list_inbox_agents(remote["inbox_id"]))',
           '''            if context_target:
                _check_context_remote(remote, payload['conversation_id'], *context_target)
            agents = normalize_collection(client.list_inbox_agents(remote["inbox_id"]))''')
    change('    except Exception as exc:', '''    except _StaleContext:
        status, error = 'cancelled', 'context_changed'
    except Exception as exc:''')
    return source + HELPERS


HELPERS = '''


class _StaleContext(Exception):
    pass


def _context_target(db, notification, delivery, allowed_inboxes):
    from app.models import MessageEvent
    from app.reception_v3.service import context_notice_enabled
    conversation = db.scalar(select(ConversationState).where(
        ConversationState.tenant_id == notification.tenant_id,
        ConversationState.chatwoot_conversation_id == notification.conversation_id))
    if (context_notice_enabled(db, conversation)
            and conversation.inbox.chatwoot_inbox_id in allowed_inboxes):
        record = db.scalar(select(AdvisorAssignment).where(
            AdvisorAssignment.conversation_state_id == conversation.id,
            AdvisorAssignment.event_key == 'context.missing',
            AdvisorAssignment.notification_id == notification.id))
        anchor = record.payload.get('message_ids') if record else None
        current = db.execute(select(MessageEvent.chatwoot_message_id, MessageEvent.direction).where(
            MessageEvent.conversation_state_id == conversation.id, MessageEvent.private.is_(False),
            MessageEvent.status.is_(None) | MessageEvent.status.not_in(('failed', 'cancelled')),
            MessageEvent.direction.in_(['incoming', 'outgoing'])).order_by(MessageEvent.chatwoot_message_id)).all()
        if anchor and current and all(direction == 'incoming' for _, direction in current):
            if anchor == [mid for mid, _ in current]:
                return conversation.inbox.chatwoot_inbox_id, anchor[-1]
            # Give a second burst of confirmations one merge interval to update the anchor.
            if delivery.error_code != 'context_merging':
                delivery.error_code = 'context_merging'
                delivery.available_at = (datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()
                return None
    delivery.status, delivery.error_code = 'cancelled', 'context_changed'
    return None


def _check_context_remote(remote, conversation_id, inbox_id, anchor):
    labels = set(remote.get('labels') or [])
    if (remote.get('id') != conversation_id or remote.get('inbox_id') != inbox_id
            or remote.get('status') != 'open' or 'ai' not in labels
            or labels.intersection({'人工接管', '私訊', '私信'})):
        raise _StaleContext
    for item in remote.get('messages') or []:
        if item.get('status') in ('failed', 'cancelled'):
            continue
        if not item.get('private') and item.get('message_type') in (0, 1, 'incoming', 'outgoing'):
            if item['id'] > anchor or item['message_type'] in (1, 'outgoing'):
                raise _StaleContext
'''
