"""Non-exclusive notices for the first approved Australian pilot only.

The incumbent owns all assignment, label and completion actions. This adapter
may only create / retract its own unclaimed notice, or record evidence of an
actual human closure against the exact originating review. No receive/send path.
"""
import os

from sqlalchemy import select, update

from app import pilot
from app.automation_models import AutomationRun, AutomationSession
from app.models import AppSetting, AuditLog, ConversationState, HandoffTask, OutboundMessage, User, utcnow
from app.operations import can_access_conversation
from app.reception_v3 import LIVE_ENGINE, advisor_checks, market_release, quote_review, service


CODE = 'pilot_advisor'
PRODUCTS = {'peach_9d_2027', 'peach_11d_2027'}
ISSUES = {
    'unanswered': '原平台问题未答，请核对最新公开消息，勿另行邀联',
    'advisor': '服务条件待核实，请在原平台核对最新问题',
    'quote': '团费条件待核实，核实前请勿报价',
}


def _key(row):
    # Both binaries must see the same link, including links made after upgrade.
    return f'{CODE}:{row.engine_release_id}:{row.id}'


def _owns_notice(db, row, *, existing=False):
    if pilot.EXECUTION_ENV not in os.environ:
        return row.engine_release_id == service.RUN_RELEASE
    raw = pilot.read(db)
    if existing:
        cfg = pilot.notice_batch(raw, service.RUN_RELEASE)
        return bool(cfg and pilot._same_owner(db, row, cfg, manual=True))
    return pilot.owned(db, row, pilot.current(raw), service.RUN_RELEASE)


def stage(db, row, run):
    """Point to the run in its original transaction. No transcript, no task yet."""
    owner = row.controls.get(pilot.PIN) or {}
    products = set((run.input_snapshot.get('skills') or {}).get('routes') or {})
    if (LIVE_ENGINE != pilot.ENGINE or row.engine_version != LIVE_ENGINE or row.environment != 'live'
            or row.mode != 'journey'
            or (owner.get('approval') or {}).get('market') != 'au_page'
            or not run.id or run.session_id != row.id or run.module != 'reply'
            or run.input_snapshot.get('event') != 'customer_message' or not products or not products <= PRODUCTS
            or not _owns_notice(db, row) or db.get(AppSetting, _key(row))):
        return
    # A single indexed entry per session. A later question cannot silently
    # replace a previous link or authorize completion of a different review.
    db.add(AppSetting(key=_key(row), value=dict(run=run.id, session=row.id, batch=owner.get('batch'))))


def _issue(db, row, run, conversation):
    """Only a single unchanged review with a still-public source can be linked."""
    task = run.trace.get(quote_review.KEY) or {}
    if (run.status not in ('failed', 'completed') or run.trace.get(quote_review.ADVISOR)
            or task.get('status') != 'pending' or task.get('version') != 1 or task.get('claimant_id')
            or task.get('plan_id') or task.get('quote') or task.get('history')
            or task.get('conversation_state_id') != conversation.id
            or task.get('inbox_binding_id') != conversation.inbox_binding_id
            or task.get('team_id') != conversation.team_id
            or task.get('customer_at') != conversation.last_customer_message_at):
        return
    current = {m['id']: m.get('content') for m in row.messages if m.get('id') and not m.get('private')
               and m.get('direction') == 'incoming' and m.get('status') not in ('deleted', 'withdrawn', 'failed')}
    sources = {m['id'] for m in run.input_snapshot.get('buffered_questions', [])
               if m.get('id') and not m.get('private') and m.get('direction') == 'incoming'
               and m.get('content') and m['content'] == current.get(m['id'])}
    if (not sources or sources & pilot.withdrawn_inputs(db, row) or sources.intersection(pilot._changed_inputs(db, row))
            or any(f'cw-{m.chatwoot_message_id}' not in current for m in pilot._inputs(db, row)
                   if pilot._public_input(m))):
        return
    if task.get('kind') == 'advisor':
        if task.get('checks') and all(c.get('message_id') in sources and c.get('kind') in advisor_checks.LABELS
                                      for c in task['checks']):
            return 'unanswered' if task.get('original_channel_only') else 'advisor'
    elif run.trace.get('quote_outcome') in ('pending', 'independent_reply'):
        return 'quote'


def _detail(issue):
    return ISSUES[issue] + '，领取后停止 AI 并由人工接管。'


def _audit(db, row, run, ticket, action, actor=None):
    db.add(AuditLog(tenant_id=row.controls[pilot.PIN]['tenant_id'], user_id=actor,
                    action=CODE + '.' + action, resource_type='handoff', resource_id=str(ticket.id),
                    details=dict(session_id=row.id, run_id=run.id, slot=quote_review.KEY)))


def _publish(db, entry, row, run, conversation, issue):
    if (not pilot.valid(db, row, service.RUN_RELEASE) or row.generation != run.generation
            or row.controls.get('simulation', {}).get('status') != 'running'
            or service.state(row).get('handoff') or run.trace.get(CODE)):
        return
    pin = row.controls[pilot.PIN]
    approval = pin['approval']
    record = market_release._version(db, conversation.inbox, approval['version'])
    if not record['products'] or not set(record['products']) <= PRODUCTS:
        return
    notice = HandoffTask(conversation_state_id=conversation.id, reason_code=CODE, reason_detail=_detail(issue),
                         ai_assist_allowed=True, sla_due_at=None)
    db.add(notice)
    db.flush()
    link = dict(id=notice.id, created=notice.created_at, issue=issue)
    run.trace = {**run.trace, CODE: link}
    entry.value = {**entry.value, 'ticket': notice.id}
    _audit(db, row, run, notice, 'listed')
    return True


def _linked(row, run, ticket):
    link = run.trace.get(CODE) or {}
    return (ticket and run.session_id == row.id and ticket.conversation_state_id == row.conversation_state_id
            and ticket.reason_code == CODE and ticket.id == link.get('id') and ticket.created_at == link.get('created')
            and link.get('issue') in ISSUES and ticket.reason_detail == _detail(link['issue']))


def _completed(db, conversation, ticket):
    """A reply, an implicit claim or a status flag alone cannot settle a review."""
    actor = ticket.completed_by
    if (not actor or actor != ticket.assignee_user_id or ticket.assignment_target_user_id is not None
            or ticket.assignment_target_agent_id is not None or not ticket.claimed_at or not ticket.completed_at
            or ticket.status != 'completed'
            or not ticket.created_at <= ticket.claimed_at <= ticket.completed_at):
        return False
    user = db.get(User, actor)
    if (not user or not user.active or not user.chatwoot_agent_id
            or user.chatwoot_agent_id != ticket.chatwoot_assignee_id
            or not can_access_conversation(db, user, conversation)):
        return False
    events = db.scalars(select(AuditLog).where(
        AuditLog.tenant_id == conversation.tenant_id, AuditLog.created_at >= ticket.created_at,
        AuditLog.resource_type == 'handoff', AuditLog.resource_id == str(ticket.id),
        AuditLog.action.in_(('handoff.claim', 'handoff.complete'))).order_by(AuditLog.id)).all()
    return ([(e.action, e.user_id) for e in events] == [('handoff.claim', actor), ('handoff.complete', actor)]
            and (events[0].details or {}).get('target_user_id') == actor
            and ticket.claimed_at <= events[0].created_at <= ticket.completed_at <= events[1].created_at)


def _sync(db, entry, row, run, ticket):
    if (not row or not run or entry.key != _key(row) or run.session_id != row.id
            or not pilot.task_owned(db, row)):
        return
    pin = row.controls[pilot.PIN]
    if entry.value.get('batch') != pin['batch'] or (pin.get('approval') or {}).get('market') != 'au_page':
        return
    conversation = db.get(ConversationState, row.conversation_state_id)
    if db.scalar(select(HandoffTask.id).where(
            HandoffTask.conversation_state_id == conversation.id, HandoffTask.status.in_(('pending', 'claimed')))):
        return
    if any(m.get('status') in ('draft', 'submitting') for m in row.messages):
        return not ticket  # Wait for the independent draft. Never infer a closure with a live draft.
    if ticket and db.scalar(select(OutboundMessage.id).where(
            OutboundMessage.conversation_state_id == conversation.id,
            OutboundMessage.status.in_(('planned', 'submitting', 'submission_unknown', 'unknown', 'submitted')))):
        return  # An uncertain receipt does not prevent listing, only automatic reconciliation.
    issue = _issue(db, row, run, conversation)
    if not issue:
        return
    if not ticket:
        return _publish(db, entry, row, run, conversation, issue)
    if (not _linked(row, run, ticket) or run.trace[CODE]['issue'] != issue
            or row.controls.get('simulation', {}).get('status') != 'stopped'
            or conversation.effective_ai_state != 'HUMAN_HANDOFF' or not _completed(db, conversation, ticket)):
        return
    task = run.trace[quote_review.KEY]
    event = dict(action='close', reason='handled', actor_id=ticket.completed_by, at=ticket.completed_at,
                 handoff_id=ticket.id)
    closed = dict(task, version=task['version'] + 1, status='closed', closed_at=ticket.completed_at,
                  close_reason='handled', history=[*task['history'], event])
    run.trace = {**run.trace, quote_review.KEY: closed}
    _audit(db, row, run, ticket, 'handled', ticket.completed_by)


def sweep(db, release):
    """Use the settings primary key range, never scan historical runs or transcripts."""
    if LIVE_ENGINE != pilot.ENGINE or release != service.RUN_RELEASE:
        return
    raw = pilot.read(db)
    if not raw:
        return
    cfg = None
    if pilot.EXECUTION_ENV in os.environ:
        cfg = pilot.notice_batch(raw, release)
        if not cfg:
            return
    prefix = f'{CODE}:{cfg.release if cfg else release}:'
    for entry in db.scalars(select(AppSetting).where(AppSetting.key.between(prefix, prefix + '~'))).all():
        ref = entry.value
        if (not isinstance(ref, dict) or not all(type(ref.get(k)) is int for k in ('run', 'session'))
                or cfg and ref.get('batch') != cfg.batch):
            continue
        key = ref.get('ticket')
        if key is not None and (type(key) is not int or key < 1
                                or db.scalar(select(HandoffTask.status).where(HandoffTask.id == key)) != 'completed'):
            continue
        # Serialize with a concurrent close/assignment before reading run and
        # ownership again. SQLite otherwise defers its write lock until flush.
        if not db.execute(update(AppSetting).where(AppSetting.key == entry.key, AppSetting.value == ref)
                          .values(value=ref).execution_options(synchronize_session=False)).rowcount:
            continue
        row = db.get(AutomationSession, ref['session'], populate_existing=True)
        if row and not _owns_notice(db, row, existing=True):
            continue  # Never retract or consume another owner's notice.
        run = db.get(AutomationRun, ref['run'], populate_existing=True)
        ticket = db.get(HandoffTask, key, populate_existing=True) if key else None
        if (not key or ticket) and not _sync(db, entry, row, run, ticket):
            db.delete(entry)  # Never retry a stale association or infer that its review was answered.


def _withdraw(db, row, *, run_id=None, actor=None):
    if LIVE_ENGINE != pilot.ENGINE or row.engine_version != LIVE_ENGINE or not _owns_notice(db, row, existing=True):
        return
    entry = db.get(AppSetting, _key(row))
    if (not entry or entry.value.get('session') != row.id or run_id and entry.value.get('run') != run_id
            or not pilot.task_owned(db, row) or entry.value.get('batch') != row.controls[pilot.PIN]['batch']):
        return
    if key := entry.value.get('ticket'):
        run = db.get(AutomationRun, entry.value['run'])
        ticket = db.get(HandoffTask, key, populate_existing=True)
        if not run or not _linked(row, run, ticket):
            return
        # The local notice may disappear. A real handoff belongs to the incumbent.
        changed = db.execute(update(HandoffTask).where(
            HandoffTask.id == key, HandoffTask.reason_code == CODE, HandoffTask.version == 1,
            HandoffTask.status == 'pending', HandoffTask.ai_assist_allowed.is_(True),
            HandoffTask.assignee_user_id.is_(None), HandoffTask.assignment_target_user_id.is_(None),
            HandoffTask.assignment_target_agent_id.is_(None), HandoffTask.chatwoot_assignee_id.is_(None),
            HandoffTask.claimed_at.is_(None), HandoffTask.completed_at.is_(None),
            HandoffTask.completed_by.is_(None)).values(status='cancelled', version=2, updated_at=utcnow()))
        if not changed.rowcount:
            return
        _audit(db, row, run, ticket, 'withdrawn', actor)
    db.delete(entry)


def before_review(db, row):
    """A real draft review needs the incumbent's regular, blocking pilot_review card."""
    _withdraw(db, row)


def closed(db, row, run, slot, actor):
    if slot == quote_review.KEY and run.trace[slot]['status'] == 'closed':
        _withdraw(db, row, run_id=run.id, actor=actor)
