"""Only initial, context-dependent acknowledgements in live Messenger threads."""

import re
import unicodedata

from sqlalchemy import select


def _affirmation(text):
    # Match the entire turn, never keywords inside an itinerary or a question.
    clean = unicodedata.normalize('NFKC', text or '').lower()
    if len(clean) > 64 or '?' in clean:
        return False
    clean = re.sub(r'[\s\u200b\ufeff。，,、.！!~～☺😊🙏👍️]+', '', clean)
    return bool(
        re.fullmatch(
            r'(?:(?:[對对]{1,3}|是|[沒没][錯错]|好|可以|嗯嗯?|ok|yes)(?:的|喔|哦|呀|啊|唷|啦|呢)?'
            r'(?:(?:那就)?麻[煩烦](?:您|你)?(?:了)?|我?有[興兴]趣|好)?|就是[這这那][個个條条])'
            r'(?:[謝谢]{2}[您你]?)?',
            clean,
        )
    )


def _has_details(message):
    attrs = message.get('content_attributes') or {}
    return (
        message.get('attachments')
        or message.get('content_type', 'text') != 'text'
        or any(attrs.get(k) for k in ('submitted_values', 'payload', 'postback', 'referral'))
    )


def candidate(context):
    if (
        context.get('event') != 'customer_message'
        or context.get('channel_context', {}).get('type') != 'Channel::FacebookPage'
        or context['channel_context'].get('manual_activation')
        or context.get('route_variant')
        or context.get('profile')
        or not context.get('buffered_questions')
    ):
        return False
    st = context['state']
    if any(
        st.get(key)
        for key in (
            'opening_started',
            'handoff',
            'opt_out',
            'lead_assist',
            'delivery_kind',
            'route_checkpoint',
            'intake_deadline',
        )
    ):
        return False
    visible = context.get('messages') or []
    current = {m['id'] for m in context['buffered_questions']}
    return bool(
        visible
        and visible[-1].get('id') in current
        and all(
            m.get('direction') == 'incoming'
            and not m.get('private')
            and not _has_details(m)
            and re.fullmatch(r'cw-[1-9][0-9]*', m.get('id') or '')
            and (m['id'] in current or st.get('context_notice'))
            and _affirmation(m.get('content'))
            for m in visible
        )
    )


def recent_messages(db, conversation):
    """One read-only look at the latest page. No sync or writes to the mirror."""
    from app.chatwoot import ReadOnlyChatwootClient
    from app.history_sync import unpack_messages
    from app.models import ChatwootConnection
    from app.security import decrypt_secret

    conn = db.scalar(select(ChatwootConnection).where(ChatwootConnection.tenant_id == conversation.tenant_id))
    if conn is None:
        return []
    client = ReadOnlyChatwootClient(
        conn.base_url, conn.account_id, decrypt_secret(conn.encrypted_api_token), timeout=3
    )
    try:
        batch, _ = unpack_messages(client.get_messages(conversation.chatwoot_conversation_id))
        return [
            m
            for m in batch
            if isinstance(m, dict)
            and m.get('conversation_id') == conversation.chatwoot_conversation_id
            and m.get('inbox_id', conversation.inbox.chatwoot_inbox_id) == conversation.inbox.chatwoot_inbox_id
            and m.get('account_id', conn.account_id) == conn.account_id
        ]
    finally:
        client.close()


def check(db, conversation, context):
    from app.history_sync import message_direction, message_timestamp
    from app.models import MessageEvent
    from app.chatwoot import ChatwootError
    from cryptography.fernet import InvalidToken

    ids = {int(m['id'][3:]) for m in context['messages']}
    # MessageEvent includes public echoes that do not themselves run the AI.
    local = db.scalars(
        select(MessageEvent)
        .where(
            MessageEvent.conversation_state_id == conversation.id,
            MessageEvent.private.is_(False),
            MessageEvent.direction.in_(['incoming', 'outgoing']),
        )
        .order_by(MessageEvent.chatwoot_message_id.desc())
        .limit(24)
    ).all()
    records = {
        m.chatwoot_message_id: dict(
            id=m.chatwoot_message_id,
            content=m.content,
            created_at=m.created_at,
            status=m.status,
            message_type=m.direction,
            content_type=m.content_type,
            content_attributes=m.content_attributes,
            attachments=m.attachments,
        )
        for m in local
    }
    try:
        remote = recent_messages(db, conversation)
    except (ChatwootError, InvalidToken, ValueError, OSError):
        remote = []
    for item in remote:
        if type(item.get('id')) is int:
            # A private or failed remote message must also hide any stale local echo.
            if item['id'] in ids and _has_details(records.get(item['id'], {})):
                return 'normal', []
            records[item['id']] = item
    prefix = []
    for mid, m in sorted(records.items()):
        direction = message_direction(m.get('message_type'))
        if (
            m.get('private')
            or m.get('status') in ('failed', 'cancelled')
            or direction not in ('incoming', 'outgoing')
        ):
            continue
        if mid in ids:
            if _has_details(m):
                return 'normal', []
            continue
        if mid > max(ids):
            # Newer public material belongs to its own webhook/generation.
            return 'newer', []
        if mid < min(ids) and m.get('content'):
            prefix.append(
                dict(
                    id=f'cw-{mid}',
                    direction=direction,
                    content=m['content'],
                    content_type=m.get('content_type') or 'text',
                    status=m.get('status') or 'sent',
                    created_at=message_timestamp(m.get('created_at')),
                )
            )
    if prefix:
        return 'recovered', prefix
    return ('missing' if remote else 'unavailable'), []


def hold(value, reason, message_id):
    value.update(
        buffered_questions=[],
        pending_event=None,
        next_check_at=None,
        next_check_minutes=None,
        last_reason='context_' + reason,
    )
    if reason != 'newer':
        value['context_notice'] = message_id
    for key in (
        'attempts',
        'retry_at',
        'failed_event',
        'last_error',
        'interaction_round',
        'interaction_pending',
        'model_not_before',
        'merge_started_at',
        'intake_deadline',
        'retry_deadline',
        'retry_truncated',
    ):
        value.pop(key, None)


def restore(row, value, context, prefix):
    # Preserve the new inbound as the only trigger. Never enqueue historical messages.
    if prefix:
        known = {m.get('id') for m in row.messages}
        row.messages = [m for m in prefix if m['id'] not in known] + row.messages
    if prefix or (
        value.get('context_notice')
        and any(
            m.get('direction') == 'outgoing'
            and not m.get('private')
            and m.get('status') in ('sent', 'delivered', 'read', 'submitted')
            for m in context['messages']
        )
    ):
        value['opening_started'] = True
    value.pop('context_notice', None)
