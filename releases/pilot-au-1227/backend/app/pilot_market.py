"""A dedicated inbox stays human outside a pilot. Shared pilots own only enrolled chats.

Only the combined worker changes these settings. A batch may expire, be replaced
or be stopped without releasing an inbox to the incumbent. No channel switch,
outbound request or customer transcript is stored by these commands.
"""
from hashlib import sha256
import os
from pathlib import Path
import re
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update

from app.automation_models import AutomationRun, AutomationSession
from app.models import (AppSetting, AuditLog, ChatwootConnection, ConversationState,
                        HandoffTask, InboxBinding, OutboundMessage)

PREFIX = 'pilot_entry:'
PIN = "_market_release"


def catalog_dir():
    """Only the isolated live worker mounts its app over the incumbent app.

    Do not replace the shared knowledge tree or write additional files into it.
    The four immutable pilot assets remain part of the staged release.
    """
    home = os.environ.get('CHINA2GO_PILOT_BUNDLE')
    if not home:
        return Path(__file__).resolve().parents[2] / 'data/knowledge/china2go'
    if (not re.fullmatch(r'/opt/china2go-ai/releases/pilot-au-[a-f0-9]{12}/worker', home)
            or Path(home).resolve() != Path(home)
            or not (Path(home) / 'backend/app/pilot_market.py').samefile(__file__)):
        raise ValueError('pilot_asset_root_mismatch')
    return Path(home) / 'data/knowledge/china2go'


def settings_key(inbox):
    """Look up an entry's fence without importing or starting a second engine."""
    return f"market:{inbox.tenant_id}:{inbox.id}:{inbox.chatwoot_inbox_id}"


class Approval(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', frozen=True)
    market: str = Field(min_length=1, max_length=40)
    version: int = Field(gt=0)
    digest: str = Field(pattern='^[0-9a-f]{64}$')
    guard: str = Field(pattern='^[0-9a-f]{32}$')
    revision: int = Field(gt=0)
    shared: bool | None = None


def _keys(inbox):
    # Either identifier can survive a rebind. A partial pair always blocks.
    return (f'{PREFIX}{inbox.id}', f'pilot_page:{inbox.tenant_id}:{inbox.chatwoot_inbox_id}')


def _activation_changed(db, inbox, state, revision):
    # Draft edits are harmless. Even a brief rollback followed by restoring
    # the exact same version requires fresh operator admission.
    if type(revision) is not int or state['revision'] < revision:
        return True
    return state['revision'] != revision and bool(db.scalar(select(AuditLog.id).where(
        AuditLog.tenant_id == inbox.tenant_id, AuditLog.resource_type == 'inbox_binding',
        AuditLog.resource_id == str(inbox.id), AuditLog.action.in_(['market.publish', 'market.rollback']),
        AuditLog.details['revision'].as_integer() > revision).limit(1)))


def _settings(db, inbox):
    local, remote = _keys(inbox)
    source = settings_key(inbox)
    values = dict(db.execute(select(AppSetting.key, AppSetting.value).where(
        AppSetting.key.in_([local, remote, source]))).all())
    state = values.get(source, {'active': 0, 'latest': 0, 'revision': 0})
    if not isinstance(state, dict) or any(type(state.get(k)) is not int or state[k] < 0
                                          for k in ('active', 'latest', 'revision')):
        return True, None, None
    if local not in values and remote not in values:
        # Publishing a market without installing the guard must never open
        # the old engine. A personal rehearsal or an unpublished draft is inert.
        return bool(state['active'] or state['latest']), None, state
    guard = values.get(local)
    if (not isinstance(guard, dict) or guard != values.get(remote)
            or guard.get('tenant_id') != inbox.tenant_id or guard.get('binding_id') != inbox.id
            or guard.get('inbox_id') != inbox.chatwoot_inbox_id or type(guard.get('account_id')) is not int
            or not isinstance(guard.get('guard'), str) or len(guard['guard']) != 32
            or 'shared' in guard and guard['shared'] is not True):
        return True, None, None
    released = (type(guard.get('released_through')) is int and guard['released_through'] == state['latest']
                and state['active'] == 0 and not _activation_changed(db, inbox, state, guard.get('released_revision')))
    return not released, guard, state


def reserved(db, conversation, row=None):
    """Use the durable owner on ingress, old scheduled jobs and every submit boundary.

    A shared guard restricts who may join the new market. It must never freeze
    every conversation on a page that already serves incumbent customers.
    """
    ids = {getattr(conversation, 'inbox_binding_id', None), getattr(row, 'inbox_binding_id', None)} - {None}
    for binding_id in ids:
        inbox = db.get(InboxBinding, binding_id)
        if not inbox:
            return True
        protected, fence, _ = _settings(db, inbox)
        if not protected:
            continue
        if not fence or not fence.get('shared') or len(ids) != 1:
            return True
        if (getattr(conversation, 'ai_engine_version', None) == 'pilot3'
                or row is not None and (row.engine_version == 'pilot3' or '_pilot_owner' in (row.controls or {}))):
            return True
    return False


def _binding(db, *, tenant_id, account_id, binding_id, inbox_id):
    from app.config import settings
    inbox = db.get(InboxBinding, binding_id, populate_existing=True)
    if (not inbox or any(type(i) is not int or i < 1 for i in (tenant_id, account_id, binding_id, inbox_id))
            or (inbox.tenant_id, inbox.chatwoot_inbox_id) != (tenant_id, inbox_id)
            or settings.live_reply_account_id != account_id
            or db.scalar(select(ChatwootConnection.account_id).where(
                ChatwootConnection.tenant_id == tenant_id)) != account_id):
        raise ValueError('pilot_scope_mismatch')
    return inbox


def _store(db, inbox, previous, value, action):
    for key in _keys(inbox):
        if previous is None:
            db.add(AppSetting(key=key, value=value))
        elif db.execute(update(AppSetting).where(AppSetting.key == key, AppSetting.value == previous)
                        .values(value=value).execution_options(synchronize_session=False)).rowcount != 1:
            raise RuntimeError('pilot_guard_concurrent_change')
    db.add(AuditLog(tenant_id=inbox.tenant_id, action=action, resource_type='inbox_binding',
                    resource_id=str(inbox.id), details=value))
    db.flush()


def protect(db, *, shared=False, **scope):
    """May be installed while AI is still off, before a market is selected."""
    inbox = _binding(db, **scope)
    if type(shared) is not bool or shared and (inbox.status != 'active'
            or inbox.channel_type != 'Channel::FacebookPage' or not inbox.ai_enabled):
        raise ValueError('pilot_shared_entry_invalid')
    _, previous, state = _settings(db, inbox)
    if state is None or previous and previous['account_id'] != scope['account_id']:
        raise ValueError('pilot_guard_scope_changed')
    if previous and 'released_through' not in previous:
        if previous.get('shared', False) != shared:
            raise ValueError('pilot_guard_mode_changed')
        return previous
    value = {**scope, 'guard': uuid4().hex}
    if shared:
        value['shared'] = True
    _store(db, inbox, previous, value, 'pilot.protect')
    return value


def entries(db):
    """Operator summary only. Never expose the publication body or any messages."""
    result = []
    for value in db.scalars(select(AppSetting.value).where(AppSetting.key.startswith(PREFIX, autoescape=True))):
        if not isinstance(value, dict) or type(value.get('binding_id')) is not int:
            result.append({'status': 'invalid'})
            continue
        inbox = db.get(InboxBinding, value['binding_id'])
        reserved_page, fence, state = _settings(db, inbox) if inbox else (True, None, None)
        item = {k: value.get(k) for k in ('tenant_id', 'account_id', 'binding_id', 'inbox_id', 'guard')}
        item['status'] = 'invalid' if not fence else 'protected' if reserved_page else 'released'
        if state and state['active']:
            try:
                record = _record(db, inbox, state)
                item['active'] = {k: record[k] for k in ('market', 'version', 'digest')}
            except (ValueError, KeyError, TypeError, AttributeError):
                item['status'] = 'invalid'
        result.append(item)
    return result


def release_entry(db, *, guard, **scope):
    """Explicit exit only after disabling AI, stopping the batch and resolving work."""
    from app import pilot
    inbox = _binding(db, **scope)
    # On SQLite a deferred transaction does not yet exclude a concurrent
    # channel reactivation. Take the write lock before checking outstanding work.
    local, _ = _keys(inbox)
    if db.execute(update(AppSetting).where(AppSetting.key == local, AppSetting.value['guard'].as_string() == guard)
                  .values(value=AppSetting.value).execution_options(synchronize_session=False)).rowcount != 1:
        raise ValueError('pilot_guard_scope_changed')
    inbox = _binding(db, **scope)
    _, fence, state = _settings(db, inbox)
    if (not fence or fence.get('guard') != guard or 'released_through' in fence
            or fence['account_id'] != scope['account_id']):
        raise ValueError('pilot_guard_scope_changed')
    if inbox.ai_enabled or state['active']:
        raise ValueError('pilot_disable_channel_and_rollback_market')
    batch = pilot.read(db)
    if batch and batch.get('binding_id') == inbox.id and batch.get('status') != 'stopped':
        raise ValueError('pilot_stop_existing_batch_first')
    # A conversation may move after the original inbox accepted a request.
    # Its manual work and outstanding receipts still block this release.
    original = select(AutomationSession.conversation_state_id).where(
        AutomationSession.environment == 'live', AutomationSession.inbox_binding_id == inbox.id)
    ids = select(ConversationState.id).where(ConversationState.tenant_id == inbox.tenant_id,
        (ConversationState.inbox_binding_id == inbox.id) | ConversationState.id.in_(original))
    sessions = select(AutomationSession.id).where(AutomationSession.environment == 'live',
        (AutomationSession.inbox_binding_id == inbox.id) | AutomationSession.conversation_state_id.in_(ids))
    # A completed inference may still own two independent manual checks.
    outstanding = ('pending', 'claimed', 'verified')
    if (db.scalar(select(AutomationRun.id).where(AutomationRun.session_id.in_(sessions),
            AutomationRun.status.in_(['pending', 'processing'])
            | AutomationRun.trace['quote_review']['status'].as_string().in_(outstanding)
            | AutomationRun.trace['advisor_review']['status'].as_string().in_(outstanding)).limit(1))
            or db.scalar(select(OutboundMessage.id).where(OutboundMessage.conversation_state_id.in_(ids),
                OutboundMessage.status.in_(['planned', 'submitting', 'submission_unknown', 'unknown', 'submitted'])).limit(1))
            or db.scalar(select(HandoffTask.id).where(HandoffTask.conversation_state_id.in_(ids),
                HandoffTask.status.in_(['pending', 'claimed'])).limit(1))):
        raise ValueError('pilot_entry_has_pending_work')
    for controls, messages in db.execute(select(AutomationSession.controls, AutomationSession.messages)
                                          .where(AutomationSession.id.in_(sessions))):
        if (controls.get('simulation', {}).get('status') == 'running'
                or any(m.get('status') in ('draft', 'submitting') for m in messages)):
            raise ValueError('pilot_entry_has_pending_work')
    _store(db, inbox, fence, {**fence, 'released_through': state['latest'],
                              'released_revision': state['revision']}, 'pilot.release_entry')


def _check_assets(record):
    """The catalog is cached in memory. Check deployed bytes against this build."""
    from app.reception_pilot import build_identity
    root = catalog_dir()
    manifest = getattr(build_identity, 'MARKET_ASSETS', {})
    source = getattr(build_identity, 'MARKET_FILES', {}).get(record.get('market'))
    if not source or not manifest.get(source):
        raise ValueError('pilot_missing_market_manifest')
    required = {source, 'market-previews.json', 'communication-styles.json'}
    if record.get('shared_rates'):
        required.add('peach-quotes-en.json')
    for name in required:
        checksum = manifest.get(name)
        path = root / name
        try:
            if not checksum or sha256(path.read_bytes()).hexdigest() != checksum:
                raise ValueError('pilot_market_files_changed')
        except OSError as exc:
            raise ValueError('pilot_market_files_changed') from exc


def _record(db, inbox, state):
    from app.reception_pilot import market_release as release
    record = release._version(db, inbox, state['active'])
    _check_assets(record)
    metadata = ('version', 'author_id', 'saved_at', 'reviewer_id', 'published_at')
    if (not record.get('published_at') or not record.get('reviewer_id')
            or record.get('digest') != release._hash({k: v for k, v in record.items()
                                                      if k not in (*metadata, 'digest')})
            or record.get('source') != release._source(record)):
        raise ValueError('pilot_unverified_market')
    return record


def approval(db, inbox, account_id, market, market_version, market_digest):
    """The operator confirms exactly the reviewed scope, not a mutable alias."""
    from app.reception_pilot import market_release
    from app.reception_pilot.skills import compile_skills
    reserved_page, fence, state = _settings(db, inbox)
    if not reserved_page and all(v is None for v in (market, market_version, market_digest)):
        return None
    if (not fence or 'released_through' in fence or fence['account_id'] != account_id
            or not state['active'] or not market or not market_version or not market_digest):
        raise ValueError('pilot_approved_market_required')
    record = _record(db, inbox, state)
    if (record['market'], record['version'], record['digest']) != (market, market_version, market_digest):
        raise ValueError('pilot_market_mismatch')
    market_release._recheck(inbox, record, compile_skills(db))
    return Approval(market=market, version=market_version, digest=market_digest,
                    revision=state['revision'], guard=fence['guard'], shared=fence.get('shared'))


def authorized(db, inbox, cfg, row=None):
    reserved_page, fence, state = _settings(db, inbox)
    pin = cfg.approval
    if pin is None:
        return not reserved_page and (row is None or PIN not in row.controls)
    from app.reception_pilot import market_release
    if (not fence or fence.get('guard') != pin.guard or 'released_through' in fence
            or fence.get('shared') != pin.shared
            or fence.get('account_id') != cfg.account_id or state['active'] != pin.version
            or _activation_changed(db, inbox, state, pin.revision)):
        return False
    try:
        record = _record(db, inbox, state)
        if (record['market'], record['digest']) != (pin.market, pin.digest):
            return False
        if row is not None and row.controls.get('route_variant') and row.controls['route_variant'] not in record['products']:
            return False
        return row is None or (not row.controls.get('market_preview') and row.controls.get(market_release.PIN) == {
            **market_release._scope(inbox), 'version': pin.version, 'digest': pin.digest,
            'conversation_state_id': row.conversation_state_id,
        })
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def parts_current(db, row, parts):
    """Recheck revocable collateral and invitations for preview and delivery."""
    if not any(p.get('route_variant') or p.get('media_id') or p.get('asset_key') or p.get('contact_invitation')
               or p.get('content_type', 'text') != 'text' for p in parts):
        return True
    from app.material_library import material_info
    from app.reception_pilot import markets, service
    from app.reception_pilot.contact_policy import can_invite, phone_invitation, preview_invitation_error
    from app.reception_pilot.skills import compile_skills
    try:
        bundle = markets.for_session(db, row, compile_skills(db))
        tenant_id = db.get(InboxBinding, row.inbox_binding_id).tenant_id
        profile = row.memory or {}
        lead = bundle['lead_capture']
        for part in parts:
            if part.get('route_variant') and part['route_variant'] not in bundle['routes']:
                return False
            if part.get('contact_invitation') and (
                    not can_invite(lead, service.state(row), profile)
                    or profile.get('calls_declined') and (not part.get('calls_declined') or phone_invitation(part))
                    or preview_invitation_error(bundle, part, profile.get('contact_preference'))
                    or part.get('contact_channels') and part['contact_channels'] != lead['channels']
                    or part.get('post_quote_contact_invitation') and not lead.get('post_quote_invitation_minutes')
                    or part.get('next_day_contact_invitation') and not lead.get('next_day_invitation_enabled')):
                return False
            if part.get('media_id') or part.get('asset_key') or part.get('content_type', 'text') != 'text':
                route = part.get('route_variant')
                asset = bundle.get('photos', {}).get(part.get('asset_key'))
                if (not asset or route not in asset['routes']
                        or any(part.get(k) != asset[k] for k in ('media_id', 'media_hash', 'content_type'))):
                    return False
                material_info(db, part, route, tenant_id)
        return True
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def hold(db, conversation, row=None):
    """Local manual queue only. No label dispatch, transcript copy or AI restart."""
    if row is not None and row.engine_version == 'v3':
        from app.reception_v3 import service
        if (row.controls.get('simulation', {}).get('status') == 'running'
                or any(m.get('status') == 'draft' for m in row.messages)):
            service.control(row, 'stop')
        row.controls = {**row.controls, 'human': True, 'auto_followup_paused': True,
                        'human_followup': {'enabled': False}}
    conversation.effective_ai_state = 'HUMAN_HANDOFF'
    conversation.effective_state_reason = 'pilot:protected_entry'
    task = db.scalar(select(HandoffTask).where(HandoffTask.conversation_state_id == conversation.id,
                                                HandoffTask.status.in_(['pending', 'claimed'])))
    if task:
        # Preserve a claimed task or existing lead notice, including its owner.
        task.ai_assist_allowed = False
    else:
        db.add(HandoffTask(conversation_state_id=conversation.id, reason_code='pilot_protected_entry',
                           reason_detail='专属入口当前不能自动接待，请先核对最新公开消息、人工归属与回执，在原平台人工承接。'))
        db.flush()
    return True


def stop_incumbent(db, row):
    """Cover scheduled work and old drafts even if no new message arrives."""
    if row.environment != 'live' or row.engine_version != 'v3':
        return False
    conversation = db.get(ConversationState, row.conversation_state_id)
    if not conversation or not reserved(db, conversation, row):
        return False
    if (row.controls.get('simulation', {}).get('status') == 'stopped'
            and not any(m.get('status') == 'draft' for m in row.messages)):
        return True  # A stale clock job must not reopen a completed handoff.
    return hold(db, conversation, row)


def revoke_intent(db, row, part, out):
    """Only the worker still before POST can cancel this specific local intent."""
    conversation = db.get(ConversationState, row.conversation_state_id, populate_existing=True)
    if conversation and not reserved(db, conversation, row):
        return False
    db.refresh(row)
    out.status, out.error_code = 'cancelled', 'pilot_protected_before_post'
    row.messages = [dict(m, status='cancelled', cancel_reason=out.error_code)
                    if m.get('id') == part['id'] and m.get('status') == 'submitting' else m for m in row.messages]
    if conversation:
        hold(db, conversation, row)
    db.commit()
    return True
