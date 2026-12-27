"""Scoped, CSRF-protected advisor queue. No direct channel or model calls."""
from copy import deepcopy
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app import pilot
from app.auth import current_user, require_csrf
from app.automation_models import AutomationRun, AutomationSession
from app.db import get_db
from app.models import ConversationState, InboxBinding, OutboundMessage, User, utcnow
from app.operations import allowed_inbox_ids
from app.reception_v3 import quote_review as review, service
from app.reception_v3.advisor_checks import LABELS
from app.reception_v3.reception_review import masked_questions, route_label


router = APIRouter(prefix='/v1/automation/quote-reviews')
SLOTS = (review.KEY, review.ADVISOR)


class ReviewAction(BaseModel):
    model_config = ConfigDict(extra='forbid')
    slot: Literal['quote_review', 'advisor_review'] | None = None
    run_id: int = Field(gt=0, strict=True)
    version: int = Field(gt=0, strict=True)
    action: Literal['claim', 'release', 'check', 'close', 'return_ai']
    start_date: date | None = None
    party_size: int | None = Field(default=None, gt=0, le=999, strict=True)
    group_type: Literal['shared', 'private'] | None = None
    reason: Literal['handled', 'withdrawn', 'superseded', 'duplicate'] | None = None

    @model_validator(mode='after')
    def action_fields(self):
        if (self.action == 'close') != bool(self.reason):
            raise ValueError('结案必须选择原因')
        if self.action != 'check' and any((self.start_date, self.party_size, self.group_type)):
            raise ValueError('仅核价时填写报价条件')
        return self


def _query(db, user, slot):
    # Never permit access based on a run id alone or on user-supplied team ids.
    # Bind scope both at task creation and at read/write time.
    field = AutomationRun.trace[slot]
    row = AutomationSession
    conversation = ConversationState
    query = (select(row, AutomationRun.id, field, AutomationRun.input_snapshot['buffered_questions'],
                    InboxBinding.name, conversation.team_name)
             .join(AutomationRun, AutomationRun.session_id == row.id)
             .outerjoin(InboxBinding, InboxBinding.id == row.inbox_binding_id)
             .outerjoin(conversation, conversation.id == row.conversation_state_id)
             .where(or_(row.engine_version == 'v3',
                        (row.engine_version == pilot.ENGINE) & (row.environment == 'live')),
                    row.mode == 'journey',
                    field['version'].as_integer().is_not(None),
                    field['inbox_binding_id'].as_integer().is_not_distinct_from(row.inbox_binding_id),
                    field['conversation_state_id'].as_integer().is_not_distinct_from(row.conversation_state_id),
                    or_((row.environment == 'playground') & (row.owner_id == user.id)
                        & row.conversation_state_id.is_(None),
                        (row.environment == 'live') & (conversation.inbox_binding_id == row.inbox_binding_id)
                        & (conversation.tenant_id == InboxBinding.tenant_id)
                        & field['team_id'].as_integer().is_not_distinct_from(conversation.team_id))))
    if slot == review.ADVISOR:
        query = query.where(field['kind'].as_string() == 'advisor')
    allowed = allowed_inbox_ids(db, user)
    return query if allowed is None else query.where(row.inbox_binding_id.in_(allowed))


def _delivery(db, row, task):
    if not task.get('plan_id'):
        return ''
    parts = [m for m in row.messages if m.get('plan_id') == task['plan_id'] and m.get(review.KEY)]
    if not parts:
        return 'unknown'
    statuses = []
    for part in parts:
        status = part.get('status', 'unknown')
        if row.environment == 'live' and part.get('chatwoot_message_id'):
            status = db.scalar(select(OutboundMessage.status).where(
                OutboundMessage.conversation_state_id == row.conversation_state_id,
                OutboundMessage.chatwoot_message_id == part['chatwoot_message_id'])) or status
        statuses.append(status or 'unknown')
    uncertain = [s for s in statuses if s not in ('draft', 'cancelled', 'failed', 'simulated_delivered',
                                                  'submitted', 'sent', 'delivered', 'read')]
    if uncertain:
        return uncertain[0] if len(uncertain) == len(statuses) else 'partial'
    for status in ('unknown', 'failed', 'cancelled', 'draft', 'submitted', 'sent', 'delivered'):
        if status in statuses:
            # Never automatically replay a partially submitted quote.
            if status in ('failed', 'cancelled') and any(s != status for s in statuses):
                return 'partial'
            return status
    return statuses[-1]


def _later_questions(db, row, task, ids):
    """Give the assignee recent customer context, never extra verified facts.

    A model may reference the first ticket again after a customer specifies
    endpoints. Don't require it to re-file a task to show the intervening text.
    """
    if (task['status'] not in ('pending', 'claimed')
            or (row.controls.get('route_variant') or '') != task['scope']['route']):
        return []
    public = [m for m in row.messages if m.get('id') and not m.get('private')
              and m.get('direction') == 'incoming']
    first = next((i for i, m in enumerate(public) if m['id'] in ids), None)
    if first is None:
        return []
    # Render from current public messages. No private notes, AI output or
    # unmasked text are copied to the task, its history, or model input.
    later = [m for m in public[first + 1:] if m['id'] not in ids]
    return masked_questions(db, row, later[-6:])


def _item(db, record, user, slot):
    row, run_id, task, buffered, inbox, team = record
    answered = task['status'] in ('resolved', 'closed')
    delivery = _delivery(db, row, task)
    # A plan is not evidence of delivery. Only an entirely cancelled draft
    # may be rechecked. Ambiguous submissions require manual reconciliation.
    uncertain = bool(delivery and delivery not in ('cancelled', 'draft', 'submitted', 'sent',
                                                    'delivered', 'read', 'simulated_delivered'))
    reopen = task['status'] == 'resolved' and (delivery == 'cancelled' or uncertain)
    closed_at = task.get('closed_at') if answered and not reopen else None
    advisor = task.get('kind') == 'advisor'
    later = []
    if advisor:
        ids = {x['message_id'] for x in task['checks']}
        buffered = [m for m in row.messages if m.get('id') in ids]
    questions = masked_questions(db, row, buffered)
    pilot_task = row.engine_version == pilot.ENGINE
    if (advisor or pilot_task) and questions:
        later = _later_questions(db, row, task, {m.get('id') for m in buffered if m.get('id')})
    inputs = task.get('inputs') or task['scope']
    return dict(session_id=row.id, run_id=run_id, slot=slot, environment=row.environment,
                team=team or inbox or '个人演练', inbox_binding_id=row.inbox_binding_id,
                version=task['version'], status='claimed' if reopen else task['status'],
                created_at=task['created_at'], due_at=task['due_at'], closed_at=closed_at,
                overdue=service.date(closed_at or utcnow()) > service.date(task['due_at']),
                mine=task['claimant_id'] == user.id, claimant_id=task['claimant_id'],
                advisor_only=advisor, manual_only=advisor or pilot_task, pilot=pilot_task,
                issue=('原平台问题未答 · 请先核实接管和最新回执，勿另行邀联' if advisor and task.get('original_channel_only')
                       else '待核实 · ' + '、'.join(dict.fromkeys(LABELS[c['kind']] for c in task['checks']))
                       if advisor else '报价发送待确认' if uncertain else '报价草稿已撤回' if reopen else '报价未通过核验'),
                blocked_reason='' if closed_at or advisor or pilot_task else ('请人工核实送达结果，请勿自动重发' if uncertain
                                                     else review.blocker(db, row, task)),
                questions=questions, later_questions=later, route=task['scope']['route'], party_size=inputs['party_size'],
                route_name=route_label(task['scope']['route']),
                group_type=inputs['group_type'], start_date=inputs['start_date'],
                original_scope=task['scope'], quote=task.get('quote'), delivery_status=delivery,
                preview=task.get('preview', []) if task['claimant_id'] == user.id and not reopen else [],
                reconcile_only=uncertain and not closed_at,
                can_release=bool(task['claimant_id'] and not closed_at and (task['claimant_id'] == user.id
                                 or user.role in ('supervisor', 'admin', 'super_admin'))),
                close_reason=task.get('close_reason') if closed_at else None, history=task['history'])


@router.get('')
def list_reviews(environment: Literal['playground', 'live'] = 'playground', inbox_binding_id: int | None = None,
                 view: Literal['open', 'history', 'all'] = 'open',
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    items = []
    for slot in SLOTS:
        field = AutomationRun.trace[slot]
        query = _query(db, user, slot).where(AutomationSession.environment == environment)
        if inbox_binding_id is not None:
            query = query.where(AutomationSession.inbox_binding_id == inbox_binding_id)
        if view == 'open':
            query = query.where(field['status'].as_string() != 'closed')
        elif view == 'history':
            query = query.where(field['status'].as_string().in_(('closed', 'resolved')))
        for record in db.execute(query.order_by(field['due_at'].as_string(), AutomationRun.id)):
            if record[0].engine_version == pilot.ENGINE and not pilot.task_owned(db, record[0]):
                continue
            item = _item(db, record, user, slot)
            if view == 'all' or bool(item['closed_at']) == (view == 'history'):
                items.append(item)
    items.sort(key=lambda i: (i['due_at'], i['run_id'], i['slot']))
    return {'items': items}


def _conflict(message='任务已更新，请刷新列表'):
    raise HTTPException(409, detail={'code': 'quote_review_conflict', 'message': message})


@router.post('/{session_id}')
def act(session_id: int, payload: ReviewAction, user: User = Depends(require_csrf), db: Session = Depends(get_db)):
    slot = payload.slot or review.KEY
    field = AutomationRun.trace[slot]
    query = _query(db, user, slot).where(AutomationSession.id == session_id, AutomationRun.id == payload.run_id)
    record = db.execute(query).one_or_none()
    if not record or record[0].engine_version == pilot.ENGINE and not pilot.task_owned(db, record[0]):
        raise HTTPException(404, detail={'code': 'quote_review_not_found', 'message': '待办不存在'})
    row, run_id, original, *_ = record
    # An old client cannot disambiguate two independent tasks with
    # identical session, run, and version. Require the explicit slot.
    if not payload.slot:
        latest = db.get(AutomationRun, run_id, populate_existing=True)
        if not latest or latest.trace.get(review.ADVISOR):
            _conflict('同轮有多项待办，请刷新后选择具体事项')
    task = deepcopy(original)
    item = _item(db, record, user, slot)
    if task['version'] != payload.version or item['closed_at']:
        _conflict()
    now = utcnow()
    action = payload.action
    if item['manual_only'] and action not in ('claim', 'release', 'close'):
        _conflict('此核实待办不能交付线路报价或切换接待人')
    event = dict(action=action, at=now, actor_id=user.id)
    if task['status'] == 'resolved':  # retracted before send
        task.update(status='claimed', closed_at=None, close_reason=None)
    if action == 'claim':
        if task['status'] != 'pending':
            _conflict('待办已被认领')
        task.update(status='claimed', claimant_id=user.id)
    elif not item['mine'] and not (action == 'release' and task['claimant_id']
                                  and user.role in ('supervisor', 'admin', 'super_admin')):
        raise HTTPException(403, detail={'code': 'quote_review_not_yours', 'message': '请先认领本待办'})
    elif action == 'release':
        task.update(status='pending', claimant_id=None, inputs=None, quote=None, digest=None, preview=[])
    elif action == 'close':
        task.update(status='closed', closed_at=now, close_reason=payload.reason)
        event['reason'] = payload.reason
    elif action == 'check':
        scope = task['scope']
        inputs = dict(party_size=payload.party_size or scope['party_size'],
                      group_type=payload.group_type or scope['group_type'],
                      start_date=payload.start_date.isoformat() if payload.start_date else scope['start_date'])
        quote, parts, digest = review.check(db, row, task, inputs)
        task['preview'] = [part['content'] for part in parts] if digest else []
        task.update(status='verified' if digest else 'claimed', inputs=inputs, quote=quote, digest=digest)
        event.update(inputs=inputs, quote=quote)
    elif action == 'return_ai':
        if item['blocked_reason']:
            _conflict(item['blocked_reason'])
        if task['status'] != 'verified':
            _conflict('需先完成程序核价')
        quote, parts, digest = review.check(db, row, task, task['inputs'])
        if (not digest or digest != task['digest'] or quote != task['quote']
                or task.get('preview') != [part['content'] for part in parts]):
            _conflict('当前报价或适用条件已变化，请重新核价')
        run = db.get(AutomationRun, run_id)
        plan_id = review.enqueue(row, run, parts)
        task.update(status='resolved', closed_at=now, close_reason='return_ai', plan_id=plan_id)
    task['version'] += 1
    task['history'].append(event)
    try:
        # The task revision is independent of timer-only session updates.
        # Queue writes must also pass AutomationSession's optimistic revision.
        run = db.get(AutomationRun, run_id)
        if item['pilot'] and not pilot.task_owned(db, row):
            _conflict('试点会话归属已变化')
        changed = db.execute(update(AutomationRun).where(
            AutomationRun.id == run_id, field['version'].as_integer() == payload.version,
            AutomationRun.trace == run.trace,
        ).values(trace={**run.trace, slot: task}).execution_options(synchronize_session=False))
        if changed.rowcount != 1:
            db.rollback()
            _conflict()
        db.expire(run, ['trace'])
        if item['pilot'] and action == 'close':
            from app.reception_v3 import pilot_advisor_inbox
            pilot_advisor_inbox.closed(db, row, run, slot, user.id)
        result = _item(db, db.execute(query).one(), user, slot)
        db.commit()
        return result
    except StaleDataError:
        db.rollback()
        _conflict()
