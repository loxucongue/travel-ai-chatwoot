"""Close only pending contact tasks backed by a fresh Chatwoot label transition."""
from datetime import datetime
from sqlalchemy import select, update
from app.bi_projection import ADDED_LABELS
from app.bi_models import BiEvent
from app.models import (HandoffTask, WebhookEvent, Notification, NotificationDelivery,
                        AdvisorAssignment, utcnow)
from app.operations import audit

KINDS = ('contact','contact_image')
START = '2026-12-08T08:28:00+00:00'


def added_after(event, conversation, task):
    if not event or event.event != 'conversation_updated':
        return False
    payload = event.payload
    if str(payload.get('id')) != str(conversation.chatwoot_conversation_id):
        return False
    changes = {}
    for item in payload.get('changed_attributes') or []:
        if isinstance(item, dict):
            changes.update(item)
    diff = changes.get('cached_label_list') or {}
    if not isinstance(diff, dict) or 'previous_value' not in diff:
        return False
    def labels(raw):
        return {str(x).strip() for x in (raw if isinstance(raw,list) else str(raw or '').split(','))}
    if labels(diff['previous_value']) & ADDED_LABELS:
        return False
    if not (labels(diff.get('current_value')) & ADDED_LABELS & set(conversation.labels or [])):
        return False
    try:
        stamp = (changes.get('updated_at') or {}).get('current_value')
        return datetime.fromisoformat(task.created_at) < datetime.fromisoformat(stamp.replace('Z','+00:00'))
    except (AttributeError, ValueError, TypeError):
        return False


def close(db, c, task, event=None):
    if (task.reason_code not in KINDS or task.status != 'pending' or task.claimed_at
            or task.created_at < START or task.conversation_state_id != c.id
            or not ADDED_LABELS.intersection(c.labels or [])):
        return False
    if event is None:
        observed = db.scalars(select(BiEvent).where(BiEvent.conversation_state_id == c.id,
            BiEvent.kind=='added', BiEvent.source=='label_observed', BiEvent.occurred_at>=task.created_at))
        event = next((e for b in observed if b.evidence.get('webhook_id')
                      and added_after(e:=db.get(WebhookEvent,b.evidence['webhook_id']),c,task)),None)
    if not added_after(event,c,task):
        return False
    now = utcnow()
    result = db.execute(update(HandoffTask).where(HandoffTask.id==task.id,
        HandoffTask.version==task.version, HandoffTask.status=='pending', HandoffTask.claimed_at.is_(None)
    ).values(status='completed',completed_at=now,updated_at=now,sla_due_at=None,version=HandoffTask.version+1))
    if result.rowcount != 1:
        return False
    notes = select(Notification.id).where(Notification.tenant_id==c.tenant_id,
        Notification.conversation_id==c.chatwoot_conversation_id,Notification.event_type=='handoff.overdue',
        Notification.body.startswith(f'handoff:{task.id} ·'))
    db.execute(update(NotificationDelivery).where(NotificationDelivery.notification_id.in_(notes),
        NotificationDelivery.status.in_(['pending','retry'])).values(status='cancelled',error_code='contact_added'))
    db.execute(update(AdvisorAssignment).where(AdvisorAssignment.conversation_state_id==c.id,
        AdvisorAssignment.event_key==f'overdue:{task.id}',AdvisorAssignment.status.in_(['pending','retry'])
        ).values(status='cancelled',error='contact_added',updated_at=now))
    audit(db,None,'handoff.contact_added','handoff',task.id,{'webhook_id':event.id,'conversation':c.chatwoot_conversation_id})
    return True


def observe(db,c,event):
    if ADDED_LABELS.intersection(c.labels or []):
        for task in db.scalars(select(HandoffTask).where(HandoffTask.conversation_state_id==c.id,
                HandoffTask.status=='pending',HandoffTask.reason_code.in_(KINDS))):
            close(db,c,task,event)


def due(db,c,key,now):
    if not c:
        return False
    statement = select(HandoffTask).where(HandoffTask.conversation_state_id==c.id,
        HandoffTask.status=='pending',HandoffTask.claimed_at.is_(None),HandoffTask.sla_due_at<now)
    if key.isdigit():
        statement = statement.where(HandoffTask.id==int(key))
    return any(not close(db,c,task) for task in db.scalars(statement))
