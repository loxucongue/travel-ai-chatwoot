"""A single protected page's market approval API. No listener, login, channel or batch operations.

The deployment caller supplies pins from a separate host preflight, never from
HTTP. Use a clean, immutable bundle for comparison and import app from the
matching installation with its approved runtime knowledge mounts.
"""
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path
import re
import sys

if __package__:
    from . import pilot_preflight as preflight
else:
    import pilot_preflight as preflight


MARKET = 'au_page'
PRODUCTS = ('peach_9d_2027', 'peach_11d_2027')
PREFIX = '/v1/automation/market-release'


def _installed(bundle_root, output_sha):
    """Check the clean receipt before importing any candidate or database module."""
    preflight.check_bundle(bundle_root, output_sha)
    manifest = preflight._document(Path(bundle_root) / 'worker-manifest.json', 1024 * 1024)
    files = manifest['files']
    if preflight.fingerprint(files) != output_sha:
        raise ValueError('pilot_admin_bundle_changed')
    spec = find_spec('app')
    if not spec or not spec.origin:
        raise ValueError('pilot_admin_package_missing')
    package = preflight._local(spec.origin).parent
    if package.parts[-2:] != ('backend', 'app'):
        raise ValueError('pilot_admin_package_mismatch')
    sources = {key[len(preflight.APP):]: digest for key, digest in files.items() if key.startswith(preflight.APP)}
    inventory = len(sources), preflight.fingerprint(sources)

    def verify():
        if preflight.source_inventory(package) != inventory:
            raise ValueError('pilot_admin_source_changed')
        for name in preflight.ASSETS:
            key = preflight.DATA + name
            if sha256(preflight._local(package.parents[1] / key).read_bytes()).hexdigest() != files[key]:
                raise ValueError('pilot_admin_assets_changed')
        for name, module in tuple(sys.modules.items()):
            if name == 'app' or name.startswith('app.'):
                origin = getattr(module, '__file__', None)
                if not origin or Path(origin).relative_to(package).as_posix() not in sources:
                    raise ValueError('pilot_admin_mixed_sources')

    verify()
    return verify


def _limited(data):
    products = data['products']
    return (data['market'] == MARKET and isinstance(products, list) and 1 <= len(products) <= 2
            and len(set(products)) == len(products) and set(products) <= set(PRODUCTS)
            and data['channels'] == [] and data['followup_enabled'] is False
            and data.get('campaigns', []) == [])


def _entry_busy(db, binding_id, first):
    """Check the original session binding and the current conversation independently."""
    from sqlalchemy import select
    from app.automation_models import AutomationSession as Session
    from app.models import ConversationState as State, HandoffTask, OutboundMessage

    conversations = select(State.id).where(State.inbox_binding_id == binding_id)
    live = select(Session.id).where(Session.environment == 'live',
                                    (Session.inbox_binding_id == binding_id)
                                    | Session.conversation_state_id.in_(conversations))
    if not first:
        # Retired pilots persist after a batch. Incumbent rows, even stopped
        # ones, always block a new selection or publication.
        live = live.where(Session.engine_version != 'pilot3')
    active = conversations.where(State.effective_ai_state == 'AI_ACTIVE')
    tasks = select(HandoffTask.id).where(HandoffTask.conversation_state_id.in_(conversations),
                                         HandoffTask.status.in_(('pending', 'claimed', 'assigning')))
    outgoing = select(OutboundMessage.id).where(
        OutboundMessage.conversation_state_id.in_(conversations),
        OutboundMessage.status.in_(('planned', 'pending', 'sending', 'submitting', 'submitted',
                                    'submission_unknown', 'unknown')))
    return db.scalar(select(live.exists() | active.exists() | tasks.exists() | outgoing.exists()))


def create_app(*, bundle_root, output_sha, release, tenant_id, account_id, binding_id, inbox_id, guard):
    """Build an isolated ASGI application. Every operation rechecks the guard and the installed build."""
    scope = dict(tenant_id=tenant_id, account_id=account_id, binding_id=binding_id, inbox_id=inbox_id)
    if (any(type(i) is not int or i <= 0 for i in scope.values())
            or not isinstance(guard, str) or not re.fullmatch('[a-f0-9]{32}', guard)
            or not isinstance(output_sha, str) or not re.fullmatch('[a-f0-9]{64}', output_sha)
            or not isinstance(release, str) or not re.fullmatch('reception-v3-[a-f0-9]{16}', release)
            or not isinstance(bundle_root, (str, Path)) or not Path(bundle_root).is_absolute()):
        raise ValueError('pilot_admin_pins_required')
    verify = _installed(bundle_root, output_sha)
    from fastapi import Depends, FastAPI, HTTPException
    from sqlalchemy import select
    from app import automation_api, pilot_market
    from app.db import get_db
    from app.models import ChatwootConnection, InboxBinding
    from app.operations import is_admin
    from app.reception_pilot import LIVE_ENGINE, market_release as market, release_id, service, skills

    def build():
        verify()
        if LIVE_ENGINE != 'pilot3' or service.RUN_RELEASE != release or release_id() != release:
            raise ValueError('pilot_admin_release_changed')

    build()
    api = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)

    def binding(db, user, writing):
        automation_api.scope(db, user, binding_id)
        inbox = pilot_market._binding(db, **scope)
        # Re-use of an external id, reconnects and released/replaced guards
        # invalidate the host check. Never expose the guard to browser clients.
        rows = db.execute(select(InboxBinding.id, ChatwootConnection.status)
                          .outerjoin(ChatwootConnection, ChatwootConnection.tenant_id == InboxBinding.tenant_id)
                          .where(InboxBinding.chatwoot_inbox_id == inbox_id)).all()
        reserved, fence, state = pilot_market._settings(db, inbox)
        if (rows != [(binding_id, 'connected')] or inbox.channel_type != 'Channel::FacebookPage'
                or inbox.status != 'active' or writing and inbox.ai_enabled
                or not reserved or not state or fence != {**scope, 'guard': guard}
                or any(type(fence[key]) is not int for key in scope)):
            raise ValueError('pilot_admin_guard_changed')
        return inbox, state

    def record(inbox, item, bundle):
        if item is None:
            return None
        if not _limited(item):
            raise ValueError('pilot_admin_record_out_of_scope')
        # A draft may have originated in another admin UI. Verify all terms,
        # including the default style, source and preview, before publishing it.
        selection = market.Selection(inbox_binding_id=binding_id, revision=0, market=MARKET,
                                     products=item['products'], locale=item['locale'], channels=[])
        expected = market._prepare(inbox, selection, bundle)
        metadata = ('version', 'author_id', 'saved_at', 'reviewer_id', 'published_at')
        if {k: v for k, v in item.items() if k not in metadata} != expected:
            raise ValueError('pilot_admin_record_changed')
        return {key: item[key] for key in ('market', 'products', 'locale', 'channels', 'followup_enabled',
                                           'version', 'digest', 'preview', 'style', 'shared_rates')}

    def view(db, user, bundle, payload):
        inbox, state = binding(db, user, payload is not None)
        if isinstance(payload, (market.Selection, market.Publish)) and _entry_busy(db, binding_id, not state['latest']):
            raise market.ReleaseError('pilot_admin_entry_busy')
        if state['active'] > state['latest']:
            raise ValueError('pilot_admin_bad_pointer')
        active = pilot_market._record(db, inbox, state) if state['active'] else None
        draft = state.get('draft')
        if draft is not None and draft['version'] != state['latest'] + 1:
            raise ValueError('pilot_admin_bad_draft')
        return inbox, dict(inbox_binding_id=binding_id, revision=state['revision'], market=MARKET,
                           products=list(PRODUCTS), channels=[], followup_enabled=False, can_publish=is_admin(user),
                           active=record(inbox, active, bundle), draft=record(inbox, draft, bundle))

    def apply(db, user, requested, payload=None):
        if requested != binding_id:
            raise HTTPException(403, 'pilot_admin_scope_forbidden')
        if isinstance(payload, market.Selection):
            if payload.style is not None or not _limited(payload.model_dump()):
                raise HTTPException(422, 'pilot_admin_selection_forbidden')
        elif payload is not None:
            if not is_admin(user):
                raise HTTPException(403, 'pilot_admin_publish_forbidden')
            if isinstance(payload, market.Rollback) and payload.version != 0:
                raise HTTPException(422, 'pilot_admin_disable_only')
        try:
            build()
            bundle = skills.compile_skills(db)
            inbox, result = view(db, user, bundle, payload)
            if payload is not None:
                market.change(db, inbox, user, payload, bundle)
                # Re-read the fence under the same write transaction. A
                # concurrent change rolls back the market pointer and audit.
                _, result = view(db, user, bundle, payload)
                db.commit()
            return result
        except market.ReleaseError as exc:
            db.rollback()
            raise HTTPException(exc.status, str(exc)) from exc
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
            db.rollback()
            raise HTTPException(409, 'pilot_admin_preflight_changed') from exc

    @api.get(PREFIX)
    def read_market(inbox_binding_id: int, user=Depends(automation_api.manager), db=Depends(get_db)):
        return apply(db, user, inbox_binding_id)

    @api.put(PREFIX + '/draft')
    def draft(payload: market.Selection, user=Depends(automation_api.manager_write), db=Depends(get_db)):
        return apply(db, user, payload.inbox_binding_id, payload)

    @api.post(PREFIX + '/publish')
    def publish(payload: market.Publish, user=Depends(automation_api.manager_write), db=Depends(get_db)):
        return apply(db, user, payload.inbox_binding_id, payload)

    @api.post(PREFIX + '/rollback')
    def rollback(payload: market.Rollback, user=Depends(automation_api.manager_write), db=Depends(get_db)):
        return apply(db, user, payload.inbox_binding_id, payload)

    return api
