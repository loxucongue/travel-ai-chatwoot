"""Atomic, forward-only market revisions. The caller owns the worker lock and the transaction."""
from sqlalchemy import select

from app import pilot, pilot_market
from app.automation_models import AutomationSession
from app.models import AppSetting, AuditLog, InboxBinding, utcnow
from app.reception_pilot import market_release as market, service, skills


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def preview(db, inbox, products, rates, expected):
    payload = market.Selection(inbox_binding_id=inbox.id, revision=0, market='au_page',
                               locale='en', products=products, channels=[], followup_enabled=False)
    bundle = skills.compile_skills(db)
    plan = market._prepare(inbox, payload, bundle)
    market._recheck(inbox, plan, bundle)
    require(plan['digest'] == expected and plan['shared_rates'] == rates
            and [v['product'] for v in plan['preview'] if v['auto_quote']] == rates
            and plan['channels'] == [] and not plan['followup_enabled']
            and not plan.get('campaigns') and plan['quote_wait'] is None, 'offer_scope')
    return plan


def planned_batch(raw, revision, digest):
    require(revision in (2, 3), 'change_out_of_order')
    old = pilot.current(raw)
    require(old and old.status == 'running' and old.continuous and old.mode == 'automatic'
            and old.approval and old.approval.shared and old.approval.market == 'au_page'
            and old.approval.revision == revision - 1 and old.approval.version == revision - 1,
            'stale_approval')
    return dict(raw, approval=dict(raw['approval'], revision=revision,
                                   version=2 if revision == 2 else 1, digest=digest))


def sessions(db, cfg):
    return db.scalars(select(AutomationSession).where(
        AutomationSession.environment == 'live', AutomationSession.engine_version == pilot.ENGINE,
        AutomationSession.inbox_binding_id == cfg.binding_id,
        AutomationSession.engine_release_id == cfg.release).order_by(AutomationSession.id)).all()


def apply(db, inbox, raw, revision, plan, commit_id):
    """No channel I/O. Do not stop, replace or re-admit a conversation or alter its transcript."""
    prior = pilot.current(raw)
    data = planned_batch(raw, revision, plan['digest'])
    target = pilot.current(data)
    require(pilot.execution_matches(target, service.RUN_RELEASE)
            and (inbox.id, inbox.tenant_id, inbox.chatwoot_inbox_id) ==
            (prior.binding_id, prior.tenant_id, prior.inbox_id), 'execution_not_approved')
    require(pilot.read(db) == raw and market._state(db, inbox) == dict(
        revision=revision-1, active=revision-1, latest=revision-1, draft=None), 'admission_changed')
    version = target.approval.version
    operator = 'deployment:' + commit_id
    publication = revision == 2
    stamp = utcnow()
    if publication:
        key = market.settings_key(inbox) + ':v:2'
        require(db.get(AppSetting, key) is None, 'already_published')
        db.add(AppSetting(key=key, value=dict(plan, version=2, author_id=operator, reviewer_id=operator,
                                              saved_at=stamp, published_at=stamp)))
    else:
        require(market._version(db, inbox, version)['digest'] == plan['digest'], 'restore_digest')
    market._write(db, inbox, dict(active=version, latest=2, draft=None), revision-1)
    db.add(AuditLog(tenant_id=inbox.tenant_id, action='market.publish' if publication else 'market.rollback',
                    resource_type='inbox_binding', resource_id=str(inbox.id), details=dict(
                        revision=revision, previous=revision-1, active=version,
                        purpose='au_continuous_reception', principal=operator, digest=plan['digest'])))
    db.flush()
    require(pilot_market.approval(db, inbox, prior.account_id, 'au_page', version,
                                  plan['digest']) == target.approval, 'read_back_approval')
    rows = sessions(db, prior)
    for row in rows:
        controls = row.controls
        owner = controls[pilot.PIN]
        pin = controls[market.PIN]
        require(owner['batch'] == prior.batch and owner['approval'] == raw['approval']
                and owner['state_id'] == row.conversation_state_id and pin == {
                    **market._scope(inbox), 'version': prior.approval.version, 'digest':prior.approval.digest,
                    'conversation_state_id':row.conversation_state_id}, 'member_changed')
        values = {**controls, pilot.PIN: dict(owner, approval=data['approval']),
                  market.PIN: dict(pin, version=version, digest=plan['digest'])}
        # A rollback retires eligibility, not the original enquiry. Preserve
        # the new subject for review, not as a selection of the old product.
        if not publication and values.get('route_variant') and values['route_variant'] not in plan['products']:
            values['_au_prior_discussion'] = values['route_variant']
            values['route_variant'] = ''
        row.controls = values
    pilot._write(db, raw, data)
    db.add(AuditLog(tenant_id=inbox.tenant_id, action='pilot.market_revision', resource_type='inbox_binding',
                    resource_id=str(inbox.id), details=dict(revision=revision, principal=operator,
                        members=len(rows), offer=plan['digest'], execution=service.RUN_RELEASE)))
    db.flush()
    require(pilot.current(pilot.read(db)) == target and pilot_market.authorized(db, inbox, target)
            and all(pilot_market.authorized(db, inbox, target, row) for row in rows), 'recheck_members')
    return len(rows)
