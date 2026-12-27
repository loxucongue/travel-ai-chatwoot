"""Reports and manual review are independent of generation, prompts and delivery."""
from copy import deepcopy
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, update
from sqlalchemy.orm import Session, load_only

from app.auth import current_user, require_csrf
from app.automation_models import AutomationRun, AutomationSession
from app.db import get_db
from app.models import ConversationState, InboxBinding, User, utcnow
from app.operations import allowed_inbox_ids
from app.reception_v3 import reception_review as review, service

router = APIRouter(prefix='/v1/automation/reception-review')
Environment = Literal['playground', 'live']


class Feedback(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    environment: Environment
    action: Literal['label', 'approve', 'reject']
    kind: Literal['wrong_answer', 'price', 'missed', 'handoff', 'other'] | None = None
    note: str = Field(default='', max_length=300)
    label_id: int | None = Field(gt=0, strict=True, default=None)

    @model_validator(mode='after')
    def fields_for_action(self):
        if self.action == 'label':
            if not self.kind or self.label_id:
                raise ValueError('选择问题类别')
        elif not self.label_id or self.kind:
            raise ValueError('审核需要指定反馈记录')
        return self


def _can_review(user):
    return user.role in ('super_admin', 'admin', 'supervisor')


def _query(db, user, environment):
    row = AutomationSession
    conversation = ConversationState
    query = (select(row, InboxBinding.name, conversation.team_name)
             .outerjoin(InboxBinding, InboxBinding.id == row.inbox_binding_id)
             .outerjoin(conversation, conversation.id == row.conversation_state_id)
             .where(row.engine_version == 'v3', row.mode == 'journey', row.environment == environment)
             .options(load_only(row.id, row.environment, row.controls, row.messages, row.inbox_binding_id,
                                row.conversation_state_id, row.created_at, row.virtual_now)))
    if environment == 'playground':
        query = query.where(row.owner_id == user.id, row.conversation_state_id.is_(None))
    else:
        query = query.where(conversation.inbox_binding_id == row.inbox_binding_id,
                            conversation.tenant_id == InboxBinding.tenant_id)
    allowed = allowed_inbox_ids(db, user)
    return query if allowed is None else query.where(row.inbox_binding_id.in_(allowed))


def _missing():
    raise HTTPException(404, detail={'code': 'review_not_found', 'message': '没有找到可访问的接待记录'})


def _session(db, user, environment, session_id):
    record = db.execute(_query(db, user, environment).where(AutomationSession.id == session_id)).one_or_none()
    if not record:
        _missing()
    return record


@router.get('')
def report(environment: Environment = 'playground', inbox_binding_id: int | None = None, market: str = '',
           route: str = '', only_issues: bool = False, limit: int = Query(50, ge=1, le=100),
           offset: int = Query(0, ge=0), user: User = Depends(current_user), db: Session = Depends(get_db)):
    query = _query(db, user, environment)
    inboxes = {str(i): name for i, name in db.execute(query.with_only_columns(
        AutomationSession.inbox_binding_id, InboxBinding.name).distinct()) if i and name}
    if inbox_binding_id is not None:
        query = query.where(AutomationSession.inbox_binding_id == inbox_binding_id)
    items, routes = [], {}
    for batch in db.execute(query.execution_options(yield_per=100)).partitions(100):
        runs = review.runs_for(db, [row.id for row, _, _ in batch])
        live = review.live_facts(db, [row.conversation_state_id for row, _, _ in batch if row.conversation_state_id])
        for row, inbox, team in batch:
            item = review.session_item(row, inbox, team, runs[row.id], live)
            if item['route']:
                routes[item['route']] = item['route_name']
            if ((market and market != item['market']) or (route and route != item['route'])
                    or (only_issues and not item['issues'])):
                continue
            items.append(item)
    items.sort(key=lambda i: (service.date(i['last_at']), i['session_id']), reverse=True)
    return dict(summary=review.summary(items), items=items[offset:offset+limit], total=len(items),
                can_review=_can_review(user), inboxes=inboxes, routes=routes)


@router.get('/{session_id}')
def details(session_id: int, environment: Environment = 'playground', user: User = Depends(current_user),
            db: Session = Depends(get_db)):
    row, inbox, team = _session(db, user, environment, session_id)
    runs = review.runs_for(db, [row.id], detail=True)[row.id]
    live = review.live_facts(db, [row.conversation_state_id] if row.conversation_state_id else [], detail=True)
    item = review.session_item(row, inbox, team, runs, live)
    return dict(session=item, runs=runs[::-1], can_review=_can_review(user))


def _conflict():
    raise HTTPException(409, detail={'code': 'feedback_changed', 'message': '反馈或运行记录已更新，请刷新后再操作'})


@router.post('/{session_id}/{run_id}')
def feedback(session_id: int, run_id: int, payload: Feedback, user: User = Depends(require_csrf),
             db: Session = Depends(get_db)):
    _session(db, user, payload.environment, session_id)
    run = db.scalar(select(AutomationRun).where(AutomationRun.id == run_id, AutomationRun.session_id == session_id))
    if not run:
        _missing()
    if run.status not in ('completed', 'failed', 'cancelled'):
        _conflict()
    labels = deepcopy(run.trace.get(review.LABELS, []))
    note = review.masked(payload.note)
    if payload.action == 'label':
        if any(label['actor_id'] == user.id and label['kind'] == payload.kind
               and label['note'] == note and label['status'] == 'pending' for label in labels):
            _conflict()
        labels.append(dict(id=len(labels)+1, actor_id=user.id, at=utcnow(), kind=payload.kind,
                           status='pending', note=note))
    else:
        if not _can_review(user):
            raise HTTPException(403, detail={'code': 'review_forbidden', 'message': '需要主管或管理员审核'})
        target = next((label for label in labels if label['id'] == payload.label_id), None)
        if not target:
            _missing()
        if target['status'] != 'pending':
            _conflict()
        target.update(status='approved' if payload.action == 'approve' else 'rejected',
                      reviewer_id=user.id, reviewed_at=utcnow(), review_note=note)
    # Preserve concurrent quote review progress and any post-completion metering.
    previous = run.trace
    updated = db.execute(update(AutomationRun).where(
        AutomationRun.id == run_id, AutomationRun.trace == previous,
    ).values(trace={**previous, review.LABELS: labels}).execution_options(synchronize_session=False))
    if updated.rowcount != 1:
        db.rollback()
        _conflict()
    db.expire(run, ['trace'])
    response = details(session_id, payload.environment, user, db)
    result = next(r for r in response['runs'] if r['run_id'] == run_id)
    db.commit()
    return result
