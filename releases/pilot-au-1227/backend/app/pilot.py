"""Small-batch ownership for the combined worker. No settings => incumbent only.

Admission and the unique live session share a transaction. A session can never
change lanes. A revoked batch is not a fallback to the incumbent.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
import re
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select, update

from app import pilot_market
from app.automation_models import AutomationRun, AutomationSession
from app.models import (AppSetting, ChatwootConnection, Contact, ConversationState, HandoffTask,
                        InboxBinding, MessageEvent, OutboundMessage, utcnow)
from app.operations import ensure_handoff
from app.reception_rollout import reception_inbox_allowed

ENGINE = 'pilot3'
KEY = 'reception_pilot_batch'
PIN = '_pilot_owner'
EXECUTION_ENV = 'CHINA2GO_CONTINUOUS_EXECUTION'


class Owner(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', frozen=True)
    tenant_id: int = Field(gt=0)
    account_id: int = Field(gt=0)
    binding_id: int = Field(gt=0)
    inbox_id: int = Field(gt=0)
    release: str = Field(min_length=10, max_length=100)
    batch: str = Field(pattern=r'^[0-9a-f]{32}$')
    mode: Literal['review', 'automatic']
    started: str
    expires: str | None = None
    # Absent in historical ownership pins. Only an explicit, approved
    # continuous scope may omit the timer and cumulative slot limit.
    continuous: bool | None = None
    approval: pilot_market.Approval | None = None


class Batch(Owner):
    status: Literal['running', 'draining', 'stopped']
    limit: int | None = Field(default=None, ge=1, le=5)
    members: list[int] = Field(max_length=5)


def _time(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return datetime.fromtimestamp(v, timezone.utc)
    if not isinstance(v, str):
        raise ValueError('missing_time')
    stamp = datetime.fromisoformat(v.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('missing_timezone')
    return stamp


def _advisor_active(state_id, started):
    """The existing console can claim a task or send a manual quick reply directly.

    Its durable submission intent precedes HTTP. Never race it or treat an
    unknown receipt as an invitation to send again.
    """
    claim = select(HandoffTask.id).where(
        HandoffTask.conversation_state_id == state_id,
        HandoffTask.claimed_at >= started)
    manual = select(OutboundMessage.id).where(
        OutboundMessage.conversation_state_id == state_id,
        OutboundMessage.created_at >= started, OutboundMessage.source_type == 'manual',
        OutboundMessage.status.notin_(('failed', 'cancelled')))
    return claim.exists() | manual.exists()


def read(db, *, unclaimed_state_id=None):
    # Reading the column directly bypasses an ORM identity-map copy cached
    # before model generation or a channel request.
    query = select(AppSetting.value).where(AppSetting.key == KEY)
    if unclaimed_state_id is not None:
        # The legacy API can claim a lead, complete it and reset "human"
        # between sweeps. Read the durable claim with the batch in one snapshot.
        query = query.where(~_advisor_active(unclaimed_state_id, AppSetting.value['started'].as_string()))
    return db.scalar(query)


def current(value):
    try:
        cfg = Batch.model_validate(value)
        now = _time(utcnow())
        if cfg.status == 'stopped' or now < _time(cfg.started):
            return None
        if cfg.continuous:
            if (cfg.mode != 'automatic' or not cfg.approval or not cfg.approval.shared
                    or cfg.limit is not None or cfg.expires is not None or cfg.members):
                return None
        elif (cfg.limit is None or now >= _time(cfg.expires) or len(set(cfg.members)) != len(cfg.members)
              or len(cfg.members) > cfg.limit or any(i < 1 for i in cfg.members)):
            return None
        return cfg
    except (ValidationError, ValueError, OverflowError, OSError):
        return None


def _release_matches(cfg, release):
    """Allow one pinned worker to run the same continuous admission across a handoff.

    Ownership stays on the original release so the previous worker can take
    back every session. Only the running code identifies the executing release.
    """
    from app.reception_pilot import LIVE_ENGINE, service
    if LIVE_ENGINE != ENGINE or release != service.RUN_RELEASE:
        return False
    grant = os.environ.get(EXECUTION_ENV)
    if grant is None:
        return cfg.release == release
    if (not cfg.continuous or cfg.mode != 'automatic' or cfg.limit is not None or cfg.expires is not None or cfg.members
            or not cfg.approval or not cfg.approval.shared or cfg.approval.market != 'au_page'
            or cfg.release == release or not all(re.fullmatch(r'reception-v3-[0-9a-f]{16}', value)
                                                for value in (cfg.release, release))):
        return False
    # Draining only closes admission. No other field is mutable under this grant.
    payload = cfg.model_dump(exclude_none=True, exclude={'status'})
    digest = sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return grant == f'{cfg.release}:{release}:{digest}'


def execution_matches(cfg, release):
    return bool(isinstance(cfg, Batch) and cfg.status in ('running', 'draining') and _release_matches(cfg, release))


def notice_batch(raw, release):
    """A human may complete an existing task after stop. This never permits AI."""
    try:
        cfg = Batch.model_validate(raw)
    except ValidationError:
        return None
    return cfg if _release_matches(cfg, release) else None


def _write(db, previous, data):
    if previous is None:
        db.add(AppSetting(key=KEY, value=data))
        db.flush()
    else:
        result = db.execute(update(AppSetting).where(AppSetting.key == KEY, AppSetting.value == previous)
                            .values(value=data).execution_options(synchronize_session=False))
        if result.rowcount != 1:
            # Roll back/retry the webhook as a whole. Do not move the same
            # customer to the other lane after losing a slot race.
            raise RuntimeError('pilot_concurrent_change')


def start(db, *, tenant_id, account_id, binding_id, inbox_id, mode, limit, minutes, release,
          market=None, market_version=None, market_digest=None, continuous=False):
    from app.config import settings
    from app.reception_pilot import service
    from app.reception_pilot import LIVE_ENGINE
    previous = read(db)
    if previous is not None and (not isinstance(previous, dict) or previous.get('status') != 'stopped'):
        raise ValueError('pilot_stop_existing_batch_first')
    if type(continuous) is not bool:
        raise ValueError('pilot_continuous_invalid')
    if continuous:
        if minutes is not None or limit is not None or mode != 'automatic':
            raise ValueError('pilot_continuous_invalid')
    elif type(minutes) is not int or not 1 <= minutes <= 480:
        raise ValueError('pilot_duration_invalid')
    elif limit is None:
        raise ValueError('pilot_limit_invalid')
    if LIVE_ENGINE != ENGINE or service.RUN_RELEASE != release:
        raise ValueError('pilot_release_mismatch')
    binding = db.get(InboxBinding, binding_id, populate_existing=True)
    if (not binding or binding.status != 'active' or not binding.ai_enabled
            or (binding.tenant_id, binding.chatwoot_inbox_id) != (tenant_id, inbox_id)
            or not reception_inbox_allowed(db, inbox_id) or account_id != settings.live_reply_account_id
            or account_id != db.scalar(select(ChatwootConnection.account_id).where(
                ChatwootConnection.tenant_id == tenant_id))):
        raise ValueError('pilot_scope_mismatch')
    if binding.channel_type == 'Channel::Instagram':
        from app.reception_v3 import live as incumbent
        if not all(callable(getattr(incumbent, key, None)) for key in (
                'ig_tombstone', 'reconcile_ig_recalls', 'ig_block_recalled_send', '_ig_recalled')):
            raise ValueError('pilot_requires_ig_recall_support')
    approval = pilot_market.approval(db, binding, account_id, market, market_version, market_digest)
    if continuous and not (approval and approval.shared):
        raise ValueError('pilot_continuous_requires_shared_market')
    at = utcnow()
    cfg = Batch(tenant_id=tenant_id, account_id=account_id, binding_id=binding_id,
                inbox_id=inbox_id, release=release, batch=uuid4().hex, mode=mode, started=at,
                expires=None if continuous else (_time(at) + timedelta(minutes=minutes)).isoformat(),
                continuous=True if continuous else None,
                status='running', limit=limit, members=[], approval=approval)
    if not execution_matches(cfg, release):
        raise ValueError('pilot_release_mismatch')
    _write(db, previous, cfg.model_dump(exclude_none=True))
    return cfg


def _scope(cfg, conversation, *, manual=False):
    if not conversation or not conversation.inbox or not conversation.contact:
        return False
    inbox = conversation.inbox
    return (inbox.status == 'active' and (inbox.ai_enabled or manual) and conversation.contact.tenant_id == cfg.tenant_id
            and conversation.status == 'open'
            and (conversation.tenant_id, conversation.inbox_binding_id, inbox.tenant_id, inbox.id,
             inbox.chatwoot_inbox_id) == (cfg.tenant_id, cfg.binding_id, cfg.tenant_id,
                                         cfg.binding_id, cfg.inbox_id))


def _pin(cfg, conversation):
    return dict(cfg.model_dump(include=set(Owner.model_fields), exclude_none=True),
                state_id=conversation.id, conversation_id=conversation.chatwoot_conversation_id,
                team_id=conversation.team_id,
                contact_id=conversation.contact_id, remote_contact_id=conversation.contact.chatwoot_contact_id)


def remote_matches(row, remote):
    pin = row.controls[PIN]
    if not isinstance(remote, dict):
        return False
    meta = remote.get('meta') or {}
    sender = meta.get('sender') if isinstance(meta, dict) else None
    linked = remote.get('contact_inbox')
    ids = [obj[key] for obj, key in ((sender, 'id'), (linked, 'contact_id'))
           if isinstance(obj, dict) and obj.get(key) is not None]
    return bool(ids and all(type(i) is int and i == pin['remote_contact_id'] for i in ids)
                and type(remote.get('id')) is int and remote['id'] == pin['conversation_id']
                and type(remote.get('inbox_id')) is int and remote['inbox_id'] == pin['inbox_id']
                and remote.get('can_reply') is True and remote.get('status', 'open') == 'open')


def member(row, cfg):
    """A continuous enrollment lives on its session, never in a growing settings array."""
    return bool(row and cfg and (cfg.continuous or row.conversation_state_id in cfg.members)
                and (row.controls.get(PIN) or {}).get('batch') == cfg.batch)


def owned(db, row, cfg, release):
    """Only current batch membership grants review or send privileges."""
    return bool(member(row, cfg) and execution_matches(cfg, release)
                and _same_owner(db, row, cfg)
                and pilot_market.authorized(db, db.get(InboxBinding, cfg.binding_id), cfg, row))


def task_owned(db, row):
    """A manual check may outlive a batch. It never grants AI or preview access."""
    pin = (row.controls or {}).get(PIN)
    if not isinstance(pin, dict):
        return False
    try:
        owner = Owner.model_validate({k: pin.get(k) for k in Owner.model_fields})
    except ValidationError:
        return False
    # The advisor queue permits only claim/release/close for pilot tasks.
    # A protected inbox must keep that path while channel AI is switched off.
    return _same_owner(db, row, owner, manual=owner.approval is not None)


def _same_owner(db, row, cfg, *, manual=False):
    if (row.environment != 'live' or row.engine_version != ENGINE
            or row.inbox_binding_id != cfg.binding_id or row.engine_release_id != cfg.release):
        return False
    conversation = db.get(ConversationState, row.conversation_state_id, populate_existing=True)
    if (not conversation or conversation.ai_engine_version != ENGINE or conversation.ai_engine_release_id != cfg.release
            or not conversation.contact_id):
        return False
    db.get(InboxBinding, cfg.binding_id, populate_existing=True)
    db.get(Contact, conversation.contact_id, populate_existing=True)
    return bool(_scope(cfg, conversation, manual=manual) and conversation.contact_id
                and row.controls.get(PIN) == _pin(cfg, conversation)
                and db.scalar(select(ChatwootConnection.account_id).where(
                    ChatwootConnection.tenant_id == cfg.tenant_id)) == cfg.account_id)


def valid(db, row, release, *, sending=False):
    if (not row or row.environment != 'live' or row.engine_version != ENGINE
            or row.controls.get('pilot_retired') or row.controls.get('human')
            or row.controls.get('human_followup', {}).get('enabled')):
        return False
    cfg = current(read(db, unclaimed_state_id=row.conversation_state_id))
    return bool(cfg and (not sending or cfg.mode == 'automatic') and owned(db, row, cfg, release)
                and (not cfg.approval or not _changed_inputs(db, row) and pilot_market.parts_current(
                    db, row, [m for m in row.messages if m.get('status') in ('draft', 'submitting')])))


def _protected(row):
    owner = row and row.controls.get(PIN)
    return bool(isinstance(owner, dict) and owner.get('approval')
                and row.environment == 'live' and row.engine_version == ENGINE)


def _public_input(message):
    attrs = message.content_attributes or {}
    return (message.direction == 'incoming' and not message.private
            and message.status not in ('deleted', 'withdrawn', 'cancelled', 'failed')
            and attrs.get('deleted') is not True and not attrs.get('external_echo'))


def _inputs(db, row, *, detail=False):
    # Select current columns, not cached ORM instances from before an HTTP read.
    ev = MessageEvent
    fields = [ev.chatwoot_message_id, ev.direction, ev.private, ev.status, ev.content_attributes, ev.sender_id]
    if detail:
        fields.extend((ev.content, ev.content_type, ev.attachments))
    return db.execute(select(*fields).where(ev.conversation_state_id == row.conversation_state_id,
                                            ev.direction == 'incoming', ev.private.is_(False)))


def _changed_inputs(db, row):
    """Compare the accepted inputs to current mirror columns, including in-place corrections.

    Only dedicated sessions have this contract. The incumbent IG guard reconciles
    its own tombstones and may keep an independent later answer.
    """
    if not _protected(row):
        return {}
    from app.reception_pilot.customer_images import attachment_metadata
    sources = {m['id']: m for m in row.messages if m.get('direction') == 'incoming' and m.get('id')}
    if not sources:
        return {}
    conversation = db.get(ConversationState, row.conversation_state_id)
    changes = dict.fromkeys(sources, False)  # Missing or no longer public by default.
    for message in _inputs(db, row, detail=True):
        key = f'cw-{message.chatwoot_message_id}'
        if key not in sources or key in row.controls.get('pilot_withdrawn', ()):
            continue
        if conversation and ig_tombstone(conversation, message):
            changes.pop(key)
            continue
        if not _public_input(message) or message.sender_id not in (None, row.controls[PIN].get('remote_contact_id')):
            continue
        source = sources[key]
        if (source.get('content') != (message.content or '[客户发送附件]')
                or source.get('content_type') != message.content_type
                or (source.get('attachments') or []) != attachment_metadata(message.attachments)):
            changes[key] = True  # A corrected public question may still need an answer.
        else:
            changes.pop(key)
    return changes


def _unanswered(row, hidden=()):
    from app.reception_pilot import service
    if service.state(row).get('opt_out') or row.controls.get('human') or row.controls.get('pilot_retired'):
        return False
    if any(m['id'] not in hidden for m in service.pending_questions(row)):
        return True
    # Stop clears the answering list. A cancelled draft was never a public reply.
    for item in reversed(row.messages):
        if item.get('direction') == 'outgoing' and item.get('status') not in ('draft', 'cancelled', 'failed'):
            break
        if item.get('direction') == 'incoming' and not item.get('private') and item.get('id') not in hidden:
            return True
    return False


def reconcile_inputs(db, row):
    """Revoke derived permissions without copying customer text or touching a receipt."""
    changes = _changed_inputs(db, row)
    if not changes:
        return False
    hidden = set(row.controls.get('pilot_withdrawn', ()))
    hidden.update(key for key, public in changes.items() if not public)
    row.controls = {**row.controls, 'pilot_withdrawn': sorted(hidden)}
    row.controls.pop('pilot_review', None)
    if not row.controls.get('pilot_retired'):
        retire(db, row, 'intake_blocked' if _unanswered(row, hidden) else 'input_withdrawn')
    return True


def ig_tombstone(conversation, message):
    """Use the pinned incumbent's authenticated withdrawal contract on both lanes."""
    if getattr(conversation.inbox, 'channel_type', None) != 'Channel::Instagram':
        return False
    from app.reception_v3.live import ig_tombstone as recalled
    return recalled(conversation, message)


def reconcile_ig(db, conversation, row):
    if (not row or row.environment != 'live' or row.engine_version != ENGINE or not conversation
            or getattr(conversation.inbox, 'channel_type', None) != 'Channel::Instagram'):
        return False
    from app.reception_v3.live import reconcile_ig_recalls
    return reconcile_ig_recalls(db, conversation, row)


def recheck_ig_intent(db, row, part):
    """Only the sender still before POST knows this submitting part is safe to cancel."""
    plan = part.get('plan_id')
    if not plan or not part.get('run_id') or part.get('v3_kind') != 'reply':
        return
    withdrawn = {m['id'] for m in row.messages if m.get('direction') == 'withdrawn'}
    if not withdrawn:
        return
    snapshot = db.execute(select(AutomationRun.input_snapshot['messages'],
                                 AutomationRun.input_snapshot['buffered_questions']).where(
        AutomationRun.session_id == row.id, AutomationRun.id == part['run_id'])).one_or_none()
    if not snapshot or not any(m.get('id') in withdrawn for m in snapshot[0] or [] if isinstance(m, dict)):
        return
    from app.reception_pilot import service
    # The normal supersession path cancels this one local intent. A previous
    # part of the same plan may already be accepted or its result unknown.
    row.generation += 1
    others = [m for m in row.messages if m.get('plan_id') == plan and m.get('id') != part['id']]
    row.messages = [dict(m, status='cancelled', cancel_reason='ig_withdrawn')
                    if m.get('plan_id') == plan and m.get('status') == 'draft' else m for m in row.messages]
    value = service.state(row)
    if value.get('delivery_plan_id') == plan:
        value.update(delivery_plan_id=None, delivery_kind=None, delivery_due_at=None)
    questions = {m.get('id') for m in snapshot[1] or [] if isinstance(m, dict)}
    remaining = [m['id'] for m in row.messages if m.get('direction') == 'incoming'
                 and not m.get('private') and m.get('id') in questions]
    if (remaining and all(m.get('status') in ('draft', 'cancelled') for m in others)
            and not any(value.get(k) for k in ('handoff', 'opt_out', 'await_customer', 'pending_event',
                                                'buffered_questions', 'delivery_plan_id'))):
        value.update(buffered_questions=remaining, pending_event='customer_message')
        row.due_at = utcnow()
    service.save(row, value)


def after_guard_ig_recall(row, value, withdrawn, *, group_recalled):
    """Finish a matched guard withdrawal without cancelling independent work twice."""
    from app.reception_pilot import service
    row.controls = {k: v for k, v in row.controls.items() if k != 'pilot_review'}
    profile = dict(row.memory or {})
    if group_recalled:
        profile.pop('group_type', None)
    # The same contact may have been independently supplied again. Keep the
    # valid value retained by guard, never a pointer to the withdrawn input.
    if profile.get('contact_message_id') in withdrawn:
        profile.pop('contact_message_id', None)
        profile.pop('contact_evidence', None)
    row.memory = profile
    service.save(row, value)


def after_ig_recall(db, row, mid, *, current):
    """Complete a matched withdrawal in the same transaction as the shared mirror.

    The incumbent already replaced the input and revoked the current work.
    Invalidate candidate-only derived references. A withdrawn message cannot
    grant a different engine ownership or acknowledge a pending delivery.
    """
    from app.reception_pilot import consultation, service
    source = f'cw-{mid}'
    if (row.engine_version != ENGINE or row.environment != 'live' or not any(
            m.get('id') == source and m.get('direction') == 'withdrawn' for m in row.messages)):
        return
    row.controls = {k: v for k, v in row.controls.items() if k != 'pilot_review'}
    value = service.state(row)
    profile = dict(row.memory or {})
    def cited(item):
        return isinstance(item, dict) and item.get('message_id') == source
    needs = profile.get('_consultation_needs') or {}
    if cited(profile.get('_party_evidence')) or cited(needs.get('party')):
        for field in (*consultation.PARTY_FIELDS, '_party_evidence'):
            profile.pop(field, None)
    if cited(profile.get('group_type_evidence')):
        profile.pop('group_type', None)
        profile.pop('group_type_evidence', None)
    if profile.get('contact_message_id') == source:
        for field in ('contact_message_id', 'contact_status', 'contact_value', 'contact_channel', 'contact_evidence'):
            profile.pop(field, None)
    if any(cited(n) for n in needs.values()):
        profile['_consultation_needs'] = {k: n for k, n in needs.items() if not cited(n)}
    row.memory = profile
    if not current:
        # An older withdrawal may race a newer generation. Preserve the
        # new input but discard drafts based on the superseded transcript.
        row.generation += 1
        tail = row.messages[next(i for i,m in enumerate(row.messages) if m.get('id') == source) + 1:]
        drafts = [m for m in tail if m.get('status') == 'draft']
        if drafts:
            row.messages = [dict(m, status='cancelled', cancel_reason='ig_withdrawn')
                            if m in drafts else m for m in row.messages]
            if not any(m.get('status') == 'draft' for m in row.messages):
                value.update(delivery_plan_id=None, delivery_kind=None, delivery_due_at=None)
            # A conversation may have completed the model step and cleared
            # the buffer already. Never automatically replay an accepted send.
            last = next((m for m in reversed(tail) if m.get('direction') == 'incoming'
                         or m.get('status') in ('submitting', 'submitted', 'sent', 'delivered', 'read')), None)
            if (last and last.get('direction') == 'incoming' and not value.get('buffered_questions')
                    and row.controls.get('simulation', {}).get('status') == 'running'
                    and not (value.get('handoff') or row.controls.get('human') or row.controls.get('pilot_retired'))):
                value.update(buffered_questions=[last['id']], pending_event='customer_message')
                row.due_at = utcnow()
    service.save(row, value)


def withdrawn_inputs(db, row):
    """Read-only view for review and journey, including pre-callback tombstones."""
    hidden = {m['id'] for m in row.messages if m.get('direction') == 'withdrawn' and m.get('id')}
    hidden.update(row.controls.get('pilot_withdrawn', ()))
    if _protected(row):
        # Human-owned sessions stop appending to row.messages. The operator's
        # journey must also exclude later, unaccepted withdrawals and echoes.
        hidden.update(f'cw-{m.chatwoot_message_id}' for m in _inputs(db, row)
                      if not _public_input(m) or m.sender_id not in (None, row.controls[PIN].get('remote_contact_id')))
        return hidden
    conversation = db.get(ConversationState, row.conversation_state_id)
    if conversation and getattr(conversation.inbox, 'channel_type', None) == 'Channel::Instagram':
        for mid, attrs in db.execute(select(MessageEvent.chatwoot_message_id, MessageEvent.content_attributes).where(
                MessageEvent.conversation_state_id == conversation.id, MessageEvent.direction == 'incoming',
                MessageEvent.private.is_(False), MessageEvent.content_attributes['deleted'].as_boolean().is_(True))):
            if isinstance(attrs, dict) and attrs.get('deleted') is True:
                hidden.add(f'cw-{mid}')
    return hidden


def review_digest(db, row, parts):
    """Only the original, still-public customer input and the same frozen plan.

    A max(event.id) check misses in-place edits and privacy corrections.
    Review is a first-batch, non-sending mode: any real outgoing event wins.
    """
    events = db.execute(select(
        MessageEvent.id, MessageEvent.chatwoot_message_id, MessageEvent.direction,
        MessageEvent.content, MessageEvent.content_type, MessageEvent.attachments,
        MessageEvent.sender_id, MessageEvent.created_at
    ).where(MessageEvent.conversation_state_id == row.conversation_state_id,
            MessageEvent.private.is_(False),
            MessageEvent.direction.in_(('incoming', 'outgoing'))).order_by(MessageEvent.id)).all()
    hidden = withdrawn_inputs(db, row)
    events = [e for e in events if e.direction != 'incoming' or f'cw-{e.chatwoot_message_id}' not in hidden]
    inputs = {m.get('id'): m.get('content') for m in row.messages
              if m.get('direction') == 'incoming' and not m.get('private')}
    if (not events or not parts or any(m.get('proactive') for m in parts)
            or any(e.direction != 'incoming' for e in events)
            or inputs != {f'cw-{e.chatwoot_message_id}': e.content or '[客户发送附件]' for e in events}):
        return None
    drafts = [{k: v for k, v in m.items() if k not in ('status', 'cancel_reason')} for m in parts]
    data = [[list(e) for e in events], drafts]
    return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _new(db, conversation, message, created, cfg):
    if (not conversation.contact_id or not _scope(cfg, conversation)
            or message.conversation_state_id != conversation.id
            or message.direction != 'incoming' or message.private):
        return False
    try:
        now = _time(utcnow())
        if not (_time(cfg.started) <= _time(created) <= now
                and _time(cfg.started) <= _time(message.created_at) <= now
                and now - _time(message.created_at) < timedelta(minutes=5)):
            return False
    except (ValueError, OverflowError, OSError):
        return False
    # A new conversation for an existing customer does not qualify.
    if db.scalar(select(ConversationState.id).where(
            ConversationState.tenant_id == cfg.tenant_id, ConversationState.id != conversation.id,
            ConversationState.contact_id == conversation.contact_id).limit(1)):
        return False
    for model in (MessageEvent, HandoffTask, OutboundMessage):
        query = select(model.id).where(model.conversation_state_id == conversation.id)
        if model is MessageEvent:
            query = query.where(model.id != message.id)
        if db.scalar(query.limit(1)):
            return False
    return True


def _delayed_question(db, conversation, message, event, armed_at):
    """Only new public callbacks from this batch. Never open a backlog of imported history."""
    cfg = current(read(db))
    if (not cfg or not cfg.approval or cfg.account_id != event.account_id
            or not _scope(cfg, conversation, manual=True)
            or not pilot_market.authorized(db, conversation.inbox, cfg)):
        return False
    try:
        start = max(_time(armed_at), _time(cfg.started))
        now = _time(utcnow())
        if not (start <= _time(event.payload.get('created_at')) <= now
                and start <= _time(event.received_at) <= now):
            return False
    except (ValueError, OverflowError, OSError):
        return False
    return not db.scalar(select(MessageEvent.id).where(
        MessageEvent.conversation_state_id == conversation.id, MessageEvent.private.is_(False),
        MessageEvent.direction.in_(('incoming', 'outgoing')),
        MessageEvent.chatwoot_message_id > message.chatwoot_message_id).limit(1))


def protected_input(db, conversation, message, event, context, *, incoming, current, armed_at):
    """Handle the protected part of the existing mirror transaction only."""
    if not incoming and (conversation.ai_engine_version != ENGINE or message.direction != 'incoming'):
        return False
    if not pilot_market.reserved(db, conversation):
        return False
    from app.reception_v3.live import accept, session_for
    row = session_for(db, conversation.id)
    remote = context.get('conversation') or {}
    inbox_id = conversation.inbox.chatwoot_inbox_id
    contact_id = conversation.contact.chatwoot_contact_id if conversation.contact else None
    sender = (remote.get('meta') or {}).get('sender')
    sender_id = sender.get('id') if isinstance(sender, dict) else None
    conflict = (any(value not in (None, inbox_id) for value in (event.inbox_id, remote.get('inbox_id')))
                or contact_id is not None and any(value not in (None, contact_id)
                        for value in (message.sender_id, context.get('contact_id'), sender_id)))
    # The shared mirror retains its prior text on an empty update. An explicit
    # clearing of a nonempty body cannot keep authorizing the old reply.
    cleared = event.event == 'message_updated' and event.payload.get('content') == '' and message.content
    public = not cleared and _public_input(message)
    if _protected(row):
        if not public or conflict:
            hidden = set(row.controls.get('pilot_withdrawn', ()))
            hidden.add(f'cw-{message.chatwoot_message_id}')
            row.controls = {**row.controls, 'pilot_withdrawn': sorted(hidden)}
        if incoming and public and context.get('new_message') and row.controls.get('pilot_review'):
            # This draft must not reappear if the new question is later withdrawn.
            row.controls = {k: v for k, v in row.controls.items() if k != 'pilot_review'}
        if current and public and conflict and not row.controls.get('human'):
            retire(db, row, 'channel_scope_changed')
            return True
        if not context.get('new_message'):
            reconcile_inputs(db, row)
    if not incoming or not context.get('new_message') or not public:
        return True
    if current and not conflict:
        accept(db, conversation, message, created=remote.get('created_at'))
    elif current or _delayed_question(db, conversation, message, event, armed_at):
        if _protected(row) and not row.controls.get('human'):
            retire(db, row, 'intake_blocked')
        else:
            pilot_market.hold(db, conversation, row)
    return True


def route(db, conversation, message, row, created=None):
    """Only a normal inbox can ever fall through to incumbent admission."""
    reserved = pilot_market.reserved(db, conversation, row)
    if reserved and (message.private or message.direction != 'incoming' or message.conversation_state_id != conversation.id):
        return True
    if row is not None:
        if row.engine_version == 'v3' and PIN not in row.controls:
            return pilot_market.hold(db, conversation, row) if reserved else False
        if row.engine_version == ENGINE:
            from app.reception_pilot import live, service
            if valid(db, row, service.RUN_RELEASE):
                accepted = live.accept(db, conversation, message)
                if reserved and accepted is False:
                    # A valid membership is not permission to resume a paused
                    # conversation. Preserve the slot and the manual queue.
                    retire(db, row, 'intake_blocked')
            elif not row.controls.get('human'):
                # An old control panel can ask to resume a retired session.
                # Never let it appear active with nobody handling the enquiry.
                retire(db, row, 'revoked')
            elif reserved:
                # A genuinely new question may arrive after the prior manual
                # task was completed. Duplicate webhooks never enter this path.
                pilot_market.hold(db, conversation)
        return True
    previous = read(db)
    cfg = current(previous)
    if cfg and (cfg.continuous or cfg.members) and _scope(cfg, conversation):
        # A second thread for an enrolled contact should not be picked up
        # by the other engine or copy the first conversation's private state.
        sibling = db.scalar(select(AutomationSession).join(
            ConversationState, ConversationState.id == AutomationSession.conversation_state_id
        ).where(AutomationSession.environment == 'live', AutomationSession.engine_version == ENGINE,
                (AutomationSession.controls[PIN]['batch'].as_string() == cfg.batch if cfg.continuous
                 else ConversationState.id.in_(cfg.members)), ConversationState.id != conversation.id,
                ConversationState.tenant_id == conversation.tenant_id,
                ConversationState.inbox_binding_id == conversation.inbox_binding_id,
                ConversationState.contact_id == conversation.contact_id).limit(1))
        if sibling:
            retire(db, sibling, 'second_conversation')
            ensure_handoff(db, conversation, 'pilot_second_conversation', '该客户另有试点会话，请人工承接。', dispatch=False)
            return True
    if (not created or not cfg or cfg.status != 'running' or (not cfg.continuous and len(cfg.members) >= cfg.limit)
            or not _new(db, conversation, message, created, cfg)
            or not pilot_market.authorized(db, conversation.inbox, cfg)):
        return pilot_market.hold(db, conversation) if reserved else False
    from app.reception_pilot import live, service
    if not execution_matches(cfg, service.RUN_RELEASE) or not live.permitted(db, conversation):
        return pilot_market.hold(db, conversation) if reserved else False
    # A revoked approval rolls back the same transaction as the slot and
    # inbound mirror. The relay may retry it, but cannot inherit a partial pin.
    try:
        # Also compare-and-swap the unchanged page setting for continuous
        # admission: a concurrent drain/stop must still fence this transaction.
        _write(db, previous, previous if cfg.continuous else dict(previous, members=[*cfg.members, conversation.id]))
        conversation.ai_engine_version, conversation.ai_engine_release_id = ENGINE, cfg.release
        live.accept(db, conversation, message, pilot_owner=_pin(cfg, conversation))
        row = live.session_for(db, conversation.id)
        if not row or row.engine_version != ENGINE or row.controls.get(PIN) != _pin(cfg, conversation):
            raise RuntimeError('pilot_ownership_not_committed')
    except Exception:
        db.rollback()
        raise
    return True


def retire(db, row, reason):
    """Revoke drafts and timers. An unknown channel receipt stays unknown."""
    from app.reception_pilot import service
    already_human = row.controls.get('human') or service.state(row).get('handoff_created')
    if reason == 'review':
        from app.reception_pilot import pilot_advisor_inbox
        pilot_advisor_inbox.before_review(db, row)
        # Keep a read-only pointer to the original parts, never a sendable copy.
        drafts = [m for m in row.messages if m.get('status') == 'draft']
        row.controls = {**row.controls, 'pilot_review': {
            'at': utcnow(), 'digest': review_digest(db, row, drafts),
            'parts': [m['id'] for m in drafts]}}
    service.control(row, 'stop')
    row.controls = {**row.controls, 'pilot_retired': reason, 'human': True,
                    'auto_followup_paused': True, 'human_followup': {'enabled': False}}
    if not already_human:
        conversation = db.get(ConversationState, row.conversation_state_id)
        if reason == 'input_withdrawn':
            if conversation and conversation.effective_ai_state == 'AI_ACTIVE':
                conversation.effective_ai_state = 'AI_PAUSED_CONVERSATION'
                conversation.effective_state_reason = 'pilot:input_withdrawn'
            return
        if reason == 'intake_blocked' and conversation:
            pilot_market.hold(db, conversation)
            return
        owner = row.controls.get(PIN) or {}
        if (reason in ('channel_scope_changed', 'outgoing_origin_pending') or not conversation or not conversation.contact
                or not conversation.inbox or conversation.inbox.status != 'active'
                or owner.get('tenant_id') != conversation.tenant_id
                or owner.get('team_id') != conversation.team_id
                or owner.get('account_id') != db.scalar(select(ChatwootConnection.account_id).where(
                    ChatwootConnection.tenant_id == conversation.tenant_id))
                or owner.get('binding_id') != conversation.inbox_binding_id
                or owner.get('inbox_id') != conversation.inbox.chatwoot_inbox_id
                or owner.get('conversation_id') != conversation.chatwoot_conversation_id
                or owner.get('remote_contact_id') != conversation.contact.chatwoot_contact_id):
            # Normal handoff also queues a Chatwoot label write. If the
            # destination changed, restrict this to a local review task.
            if conversation:
                conversation.effective_ai_state = 'HUMAN_HANDOFF'
                conversation.effective_state_reason = 'pilot:identity_check'
                if not db.scalar(select(HandoffTask.id).where(
                        HandoffTask.conversation_state_id == conversation.id, HandoffTask.blocks_ai())):
                    detail = ('已有公开回复，发送方待核实。请先在原渠道核对，避免重复回复。'
                              if reason == 'outgoing_origin_pending' else '接待入口或联系人发生变化，请先在原渠道核实会话归属。')
                    db.add(HandoffTask(conversation_state_id=conversation.id, reason_code='pilot_identity_check',
                                       reason_detail=detail))
            return
        ensure_handoff(db, conversation, 'pilot_review' if reason == 'review' else 'pilot_stopped',
                       '试点回复待人工审核，系统不会代发。' if reason == 'review'
                       else '试点已停止，请核对最近消息并由人工接待。', dispatch=False)


def sessions(db):
    return db.scalars(select(AutomationSession).where(
        AutomationSession.environment == 'live', AutomationSession.engine_version == ENGINE)
        .execution_options(populate_existing=True)).all()


def _pending_sessions():
    # Keep full transcripts of retired sessions out of the periodic scan.
    return select(AutomationSession).where(
        AutomationSession.environment == 'live', AutomationSession.engine_version == ENGINE,
        (AutomationSession.controls['pilot_retired'].as_string().is_(None)
         | (AutomationSession.controls['simulation']['status'].as_string() == 'running'))
    ).execution_options(populate_existing=True)


def sweep_page(db, release, after_id, *, size=5):
    """Keep maintenance on the shared intake thread bounded even after weeks of ads.

    A send always checks its own current permission, independently of this scan.
    """
    stmt = _pending_sessions().where(AutomationSession.id > after_id).order_by(AutomationSession.id).limit(size)
    rows = db.scalars(stmt).all()
    _sweep_rows(db, release, rows)
    return rows[-1].id if len(rows) == size else 0


def sweep(db, release):
    # Explicit revocation and operator drain reconcile all affected rows now.
    return _sweep_rows(db, release, db.scalars(_pending_sessions()).all())


def _sweep_rows(db, release, rows):
    from app.reception_pilot import live
    count = 0
    for row in rows:
        if row.controls.get('pilot_retired') and (
                row.controls.get('simulation', {}).get('status') == 'stopped'
                and not any(m.get('status') == 'draft' for m in row.messages)):
            continue
        if not valid(db, row, release):
            owner = row.controls.get(PIN) or {}
            # The legacy inbox already has a durable operator decision. A
            # scheduled check must not rewrite it, relabel or open another task.
            # A subsequent real question still takes the normal manual route.
            claimed = (owner.get('started') and db.scalar(select(
                _advisor_active(row.conversation_state_id, owner['started']))))
            if claimed:
                # The old UI can request resume after a real claim. Reflect the
                # actual local pause, without queuing another channel label.
                if _protected(row) and task_owned(db, row):
                    conversation = db.get(ConversationState, row.conversation_state_id)
                    if conversation.effective_ai_state == 'AI_ACTIVE':
                        conversation.effective_ai_state = 'AI_PAUSED_CONVERSATION'
                        conversation.effective_state_reason = 'pilot:advisor_claim'
                        conversation.version += 1
                        conversation.updated_at = utcnow()
                row.controls = {**row.controls, 'human': True}
                retire(db, row, 'advisor_claim')
            elif not reconcile_inputs(db, row):
                retire(db, row, 'revoked')
            count += 1
        elif (_protected(row) and _unanswered(row)
              and (row.controls.get('simulation', {}).get('status') != 'running'
                   or not live.permitted(db, db.get(ConversationState, row.conversation_state_id)))):
            # A separate control callback can stop the scheduler before either
            # review or delivery runs. Do not wait for the customer to ask twice.
            retire(db, row, 'intake_blocked')
            count += 1
    from app.reception_pilot import pilot_advisor_inbox
    pilot_advisor_inbox.sweep(db, release)
    return count


def close(db, batch, *, drain=False):
    """Persist the fence first. A restarted worker also sweeps revoked rows."""
    from app.reception_pilot import service
    previous = read(db)
    if not isinstance(previous, dict) or not batch or previous.get('batch') != batch:
        raise ValueError('pilot_stale_operator_command')
    if drain and not current(previous):
        raise ValueError('pilot_batch_not_running')
    _write(db, previous, dict(previous, status='draining' if drain else 'stopped'))
    db.commit()
    count = sweep(db, service.RUN_RELEASE)
    db.commit()
    return count
