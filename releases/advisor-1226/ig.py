"""Pinned overlays for the running worker. No new runtime modules or schema."""
from pathlib import Path
from textwrap import indent


def change(source, old, new):
    if source.count(old) != 1:
        raise ValueError('IG baseline mismatch ' + old[:60])
    return source.replace(old, new)


def intake(source):
    anchor = '    state, message, context, _=upsert_mirrors(db,event,side_effects=False,update_controls=current)'
    return change(source, anchor, """    from app.reception_v3.live import consume_ig_recall
    if consume_ig_recall(db, event, current):
        event.status,event.processed_at='live_observed',utcnow()
        db.commit()
        return
""" + anchor)


def transport(source):
    anchor = 'def accept(db, conversation, message):\n'
    source = change(source, anchor, anchor + """    if ig_tombstone(conversation, message):
        return
""")
    source = change(source, "                        for m in history if m.direction in ('incoming','outgoing')]",
        """                        for m in history if m.direction in ('incoming','outgoing')
                        and not ig_tombstone(conversation, m)]""")
    anchor = "    from app.engagement_labels import observe_followup_return\n"
    source = change(source, anchor, "    reconcile_ig_recalls(db, conversation, row)\n" + anchor)
    anchor = "    conversation = db.get(ConversationState, row.conversation_state_id)\n    from app.conversation_labels import sync_ready"
    source = change(source, anchor, """    conversation = db.get(ConversationState, row.conversation_state_id)
    if reconcile_ig_recalls(db, conversation, row):
        db.commit()
        return
    from app.conversation_labels import sync_ready""")
    return source.rstrip() + '\n\n\n' + Path(__file__).with_name('ig_recall.py').read_text('utf8')


def guard_service(source):
    anchor = "            from app.reception_v3.live import permitted\n            from app.reception_v3.human_followup import activate_due"
    return change(source, anchor, """            from app.reception_v3.live import permitted, reconcile_ig_recalls
            if reconcile_ig_recalls(db, db.get(ConversationState, row.conversation_state_id), row):
                # Commit the corrected generation before any model input is built.
                db.commit()
                continue
            from app.reception_v3.human_followup import activate_due""")


def recovery(source):
    anchor = "        known = set(db.scalars(select(OutboundMessage.chatwoot_message_id).where(\n            OutboundMessage.conversation_state_id == conversation.id)))"
    source = change(source, anchor, """        if getattr(getattr(conversation, 'inbox', None), 'channel_type', None) == 'Channel::Instagram':
            if live.ig_block_recalled_send(db, conversation, row, history):
                db.commit()
                return False
            history = [m for m in history if not live.ig_deleted(m)]
""" + anchor)
    anchor = "    if message_direction(last.get('message_type')) != 'incoming':"
    return change(source, anchor, """    if remote.get('channel') == 'Channel::Instagram' and live.ig_deleted(last):
        return 'withdrawn'
""" + anchor)


def dispatch(source):
    anchor = "        context_target = None\n"
    source = change(source, anchor, anchor + """        ig_target = None
        if notification.event_type == 'instagram.withdrawn':
            from app.reception_v3.live import ig_note_target
            ig_target = ig_note_target(db, notification, config, allowed_inboxes)
            if not ig_target:
                delivery.status, delivery.error_code = 'cancelled', 'ig_scope_changed'
                db.commit()
                return True
""")
    start = source.index('            agents = normalize_collection(client.list_inbox_agents(')
    end = source.index('            submitted = True', start)
    ordinary = source[start:end]
    return change(source, ordinary, """            if ig_target:
                if remote.get('id') != payload['conversation_id'] or remote.get('inbox_id') != ig_target:
                    raise ValueError('ig_scope_changed')
                content = payload['body']  # No mentions or ownership changes.
            else:
""" + indent(ordinary, '    '))


PATCHES = {'live_reply.py': intake, 'reception_v3/live.py': transport,
           'webhook_recovery.py': recovery, 'notification_dispatch.py': dispatch}
