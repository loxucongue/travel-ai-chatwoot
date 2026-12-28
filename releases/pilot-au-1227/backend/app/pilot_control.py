"""Batch control for the combined worker. No HTTP endpoint or send action.

For a dedicated page, protect the identified inbox before enabling any AI.
Publish via the administrator review flow. Use the reviewed market, version and
digest to start a specific batch. Neither protect nor publish starts a batch.
Drain, then stop, leaving non-members with people. To return a page to the
incumbent, disable channel AI, roll back the active market, reconcile pending
work, then release-entry with the matching guard. AI stays off after release.
"""
import argparse
import json

from sqlalchemy import select, func

from app import pilot, pilot_market
from app.automation_models import AutomationRun, AutomationSession
from app.db import SessionLocal
from app.models import HandoffTask, InboxBinding, MessageEvent, OutboundMessage


def _review_parts(db, cfg, row, release):
    if (row.controls.get('pilot_retired') != 'review' or cfg.mode != 'review'
            or not row.controls.get('human') or row.controls.get('simulation', {}).get('status') != 'stopped'
            or not pilot.owned(db, row, cfg, release)):
        return []
    snapshot = row.controls.get('pilot_review') or {}
    ids = snapshot.get('parts') or []
    drafts = [m for m in row.messages if m.get('id') in ids and m.get('direction') == 'outgoing'
              and m.get('status') == 'cancelled']
    if (not snapshot.get('digest') or [m['id'] for m in drafts] != ids
            or pilot.review_digest(db, row, drafts) != snapshot['digest']
            or cfg.approval and not pilot_market.parts_current(db, row, drafts)):
        return []
    tasks = db.execute(select(HandoffTask.reason_code, HandoffTask.status).where(
        HandoffTask.conversation_state_id == row.conversation_state_id, HandoffTask.blocks_ai())).all()
    if tasks != [('pilot_review', 'pending')]:
        return []
    if any(m.get('advisor_check_notice') for m in drafts):
        from app.reception_pilot.quote_review import outstanding
        active = {(x['kind'], x['message_id']) for x in outstanding(db, row)}
        for part in drafts:
            if part.get('advisor_check_notice') and (not part.get('advisor_sources')
                    or any((x['kind'], x['message_id']) not in active for x in part['advisor_sources'])):
                return []
    from app.reception_pilot.service import reviewed_fares
    return reviewed_fares(db, row, drafts)


def _origin(db, row, drafts):
    ids = {m.get('run_id') for m in drafts} - {None}
    if not ids:
        return 'template'
    completed = db.scalars(select(AutomationRun.id).where(
        AutomationRun.id.in_(ids), AutomationRun.session_id == row.id, AutomationRun.status == 'completed')).all()
    if set(completed) != ids:
        return 'unverified'
    return 'decision'


def review(db, batch, state_id):
    """Local operator inspection only. Do not print content in aggregate status."""
    from app.reception_pilot.service import RUN_RELEASE
    cfg = pilot.current(pilot.read(db))
    if (not cfg or cfg.batch != batch or not pilot.execution_matches(cfg, RUN_RELEASE)
            or cfg.mode != 'review' or state_id not in cfg.members):
        raise ValueError('pilot_review_unavailable')
    row = _session(db, state_id)
    if not row or row.controls.get('pilot_retired') != 'review':
        raise ValueError('pilot_review_unavailable')
    drafts = _review_parts(db, cfg, row, RUN_RELEASE)
    if not drafts or pilot.current(pilot.read(db)) != cfg or not pilot.owned(db, row, cfg, RUN_RELEASE):
        raise ValueError('pilot_review_expired')
    return {'created_at': row.controls['pilot_review']['at'], 'send_enabled': False,
            'origin': _origin(db, row, drafts),
            'stale_price_parts': len(row.controls['pilot_review']['parts']) - len(drafts),
            'drafts': [{k: m[k] for k in ('content', 'content_type', 'media_id', 'plan_id') if k in m}
                       for m in drafts]}


def _session(db, state_id):
    return db.scalar(select(AutomationSession).where(
        AutomationSession.environment == 'live', AutomationSession.engine_version == pilot.ENGINE,
        AutomationSession.conversation_state_id == state_id).execution_options(populate_existing=True))


def _run_history(db, row):
    run = AutomationRun
    trace = run.trace
    rows = db.execute(select(
        run.id, run.created_at, run.completed_at, run.status, trace['model_http_calls'],
        trace['model_http_request_count'].as_integer(), trace['quote_review']['kind'].as_string(),
        trace['quote_review']['status'].as_string(), trace['advisor_review']['status'].as_string(),
        trace['turn_budget']['elapsed_ms'].as_integer()
    ).where(run.session_id == row.id).order_by(run.id))
    result = []
    for rid, at, done, status, calls, count, kind, quote, advisor, elapsed in rows:
        checks = {}
        if quote in ('pending', 'claimed'):
            checks['service' if kind == 'advisor' else 'quote'] = quote
        if advisor in ('pending', 'claimed'):
            checks['service'] = advisor
        # A missing meter is unknown, including an in-flight request. Runs
        # and attempts are different units and are never inferred from drafts.
        metered = len(calls) if isinstance(calls, list) else None
        if type(count) is int and count >= 0:
            metered = count if metered in (None, count) else None
        result.append(dict(run_id=rid, started=at, finished=done, status=status,
                           requests=metered, turn_ms=elapsed, open_checks=checks))
    return result


def journey(db, batch, state_id, *, show_masked=False):
    """Inspect a single active batch member, never conversations outside the pinned channel."""
    from app.reception_pilot import service
    from app.reception_pilot.reception_review import CONFIRMED, INVALID, masked
    cfg = pilot.current(pilot.read(db))
    if not cfg or cfg.batch != batch or (not cfg.continuous and state_id not in cfg.members):
        raise ValueError('pilot_journey_unavailable')
    row = _session(db, state_id)
    if not pilot.owned(db, row, cfg, service.RUN_RELEASE):
        raise ValueError('pilot_journey_unavailable')
    runs = _run_history(db, row)
    by_id = {item['run_id']: item for item in runs}
    parts = {m['chatwoot_message_id']: m for m in row.messages if m.get('chatwoot_message_id')
             and not m.get('private') and m.get('direction') == 'outgoing' and m.get('status') not in INVALID}
    receipts = {mid: status for mid, status in db.execute(select(
        OutboundMessage.chatwoot_message_id, OutboundMessage.status).where(
            OutboundMessage.conversation_state_id == state_id, OutboundMessage.source_id == row.id,
            OutboundMessage.source_type == 'ai', OutboundMessage.chatwoot_message_id.is_not(None)))}
    event = MessageEvent
    fields = [event.chatwoot_message_id, event.created_at, event.direction, event.attribution, event.status]
    if show_masked:
        fields.append(event.content)
    timeline = []
    withdrawn = pilot.withdrawn_inputs(db, row)
    for record in db.execute(select(*fields).where(
            event.conversation_state_id == state_id, event.private.is_(False),
            event.direction.in_(('incoming', 'outgoing'))).order_by(event.created_at, event.id)):
        mid, at, direction, attribution, status = record[:5]
        if status in INVALID or (direction == 'incoming' and f'cw-{mid}' in withdrawn):
            continue
        entry = dict(at=at, status=status, actor='customer')
        if direction == 'outgoing':
            if mid in receipts:
                receipt = receipts[mid]
                if receipt in INVALID:
                    continue
                part = parts.get(mid)
                source = by_id.get((part or {}).get('run_id'))
                origin = 'decision' if source and source['status'] == 'completed' else (
                    'template' if part and not part.get('run_id') else 'unverified')
                entry.update(actor='pilot', origin=origin, run_id=source['run_id'] if source else None,
                             status=status if status in CONFIRMED else receipt,
                             confirmed=receipt in CONFIRMED or status in CONFIRMED)
            else:
                entry['actor'] = 'human' if attribution in ('human', 'inferred_human') else 'unverified'
        if show_masked:
            entry['text'] = masked(record[5])[:600]
        timeline.append(entry)
    # Do not call a review queue a human reply, or a submitted part a receipt.
    result = dict(mode=cfg.mode, state_id=state_id, release=service.RUN_RELEASE, owner_release=cfg.release, read_only=True,
                  automation_paused=bool(row.controls.get('human') or row.controls.get('pilot_retired')),
                  review_available=bool(_review_parts(db, cfg, row, service.RUN_RELEASE)),
                  public_inbound=sum(e['actor'] == 'customer' for e in timeline),
                  confirmed_decision_parts=sum(e.get('confirmed') and e.get('origin') == 'decision'
                                               for e in timeline if e['actor'] == 'pilot'),
                  recorded_requests=sum(r['requests'] or 0 for r in runs),
                  unmetered_runs=sum(r['requests'] is None for r in runs), runs=runs, timeline=timeline)
    if pilot.current(pilot.read(db)) != cfg or not pilot.owned(db, row, cfg, service.RUN_RELEASE):
        raise ValueError('pilot_journey_unavailable')
    return result


def _entry_observation(db, cfg, release, approved):
    """Current local indicators, never first-message evidence or permission.

    Protected handoffs have a creation time but no batch or label snapshot.
    Count distinct conversations still pending for this binding in this time
    window. A missing local flag says nothing about the original cause.
    """
    from sqlalchemy import case
    from app.models import ConversationState, utcnow
    from app.reception_rollout import reception_inbox_allowed

    result = dict(worker_release_matches=pilot.execution_matches(cfg, release), approval_current=approved)
    try:
        inbox = pilot_market._binding(db, tenant_id=cfg.tenant_id, account_id=cfg.account_id,
                                      binding_id=cfg.binding_id, inbox_id=cfg.inbox_id)
    except ValueError:
        return dict(result, binding_matches=False)
    reserved, fence, _ = pilot_market._settings(db, inbox)
    result.update(binding_matches=True, channel_enabled=inbox.status == 'active' and inbox.ai_enabled,
                  in_reception_scope=reception_inbox_allowed(db, cfg.inbox_id))
    if not reserved or not fence or fence.get('guard') != cfg.approval.guard:
        return dict(result, guard_matches=False)
    state = ConversationState
    missing = case((state.ai_label_present.is_(False), state.id))
    total, absent = db.execute(select(func.count(func.distinct(state.id)), func.count(func.distinct(missing)))
        .select_from(HandoffTask).join(state, state.id == HandoffTask.conversation_state_id)
        .where(state.tenant_id == cfg.tenant_id, state.inbox_binding_id == cfg.binding_id,
               HandoffTask.reason_code == 'pilot_protected_entry', HandoffTask.status.in_(('pending', 'claimed')),
               HandoffTask.created_at >= cfg.started, True if cfg.continuous else HandoffTask.created_at < cfg.expires,
               HandoffTask.created_at <= utcnow())).one()
    return dict(result, guard_matches=True, window_open_handoffs=total, currently_without_ai_flag=absent)


def status(db):
    from app.reception_pilot import quote_review, service
    raw = pilot.read(db)
    cfg = pilot.current(raw)
    market_current = None
    observation = None
    if cfg and cfg.approval:
        inbox = db.get(InboxBinding, cfg.binding_id, populate_existing=True)
        approved = bool(inbox and pilot_market.authorized(db, inbox, cfg))
        market_current = bool(approved and inbox.ai_enabled and inbox.status == 'active')
        observation = _entry_observation(db, cfg, service.RUN_RELEASE, approved)
    rows = pilot.sessions(db)
    ids = [r.id for r in rows]
    active = [r for r in rows if pilot.member(r, cfg)]
    reviews = {}
    for row in active:
        drafts = _review_parts(db, cfg, row, service.RUN_RELEASE)
        if drafts:
            reviews[row.conversation_state_id] = _origin(db, row, drafts)
    def count(model, *criteria):
        return db.scalar(select(func.count()).select_from(model).where(*criteria))
    return {
        'release': service.RUN_RELEASE,
        'owner_release': cfg.release if cfg else None,
        'protected_entries': pilot_market.entries(db),
        **({'local_entry_observation': observation} if observation is not None else {}),
        'approval': cfg.approval.model_dump() if cfg and cfg.approval else None,
        'batch': raw.get('batch') if isinstance(raw, dict) else None,
        'state': ('market_blocked' if market_current is False else 'disabled' if not cfg
                  else cfg.status if pilot.execution_matches(cfg, service.RUN_RELEASE) else 'execution_blocked'),
        'mode': cfg.mode if cfg else None,
        'scope': [cfg.tenant_id, cfg.account_id, cfg.binding_id, cfg.inbox_id] if cfg else None,
        'expires': cfg.expires if cfg else None,
        'continuous': bool(cfg and cfg.continuous),
        'members': len(active) if cfg and cfg.continuous else len(cfg.members) if cfg else 0,
        'limit': cfg.limit if cfg else 0,
        'review_ids': sorted(reviews),
        'pending_answer_ids': quote_review.pending_answer_ids(db, active),
        'review_origins': {kind: sum(v == kind for v in reviews.values())
                           for kind in ('template', 'decision', 'unverified')},
        'batch_human_owned': sum(bool(r.controls.get('human')) for r in active),
        'batch_model_runs': count(AutomationRun, AutomationRun.session_id.in_([r.id for r in active]),
                                  AutomationRun.trace['model_http_calls'][0]['model'].as_string().is_not(None)),
        'running': sum(r.controls.get('simulation', {}).get('status') == 'running' for r in rows),
        'drafts': sum(m.get('status') == 'draft' for r in rows for m in r.messages),
        'inference_pending': count(AutomationRun, AutomationRun.session_id.in_(ids),
                                   AutomationRun.status == 'processing'),
        'unconfirmed': count(OutboundMessage, OutboundMessage.source_id.in_(ids),
                             OutboundMessage.source_type == 'ai',
                             OutboundMessage.status.in_(['submission_unknown', 'unknown', 'submitted'])),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    ops = parser.add_subparsers(dest='op', required=True)
    ops.add_parser('status')
    for name in ('review', 'journey'):
        preview = ops.add_parser(name)
        preview.add_argument('--batch', required=True)
        preview.add_argument('--state-id', type=int, required=True)
        if name == 'journey':
            preview.add_argument('--show-masked', action='store_true')
    for name in ('drain', 'stop'):
        ops.add_parser(name).add_argument('--batch', required=True)
    protect = ops.add_parser('protect', help='Reserve one dedicated inbox without starting AI or a batch')
    release = ops.add_parser('release-entry', help='After stop, disable channel AI, roll back the market and resolve open work')
    release.add_argument('--guard', required=True)
    start = ops.add_parser('start')
    for command in (protect, release, start):
        for key in ('tenant-id', 'account-id', 'binding-id', 'inbox-id'):
            command.add_argument('--' + key, type=int, required=True)
    for key in ('minutes', 'limit'):
        start.add_argument('--' + key, type=int, required=True)
    start.add_argument('--market', help='Required with --market-version and --market-digest on a protected inbox')
    start.add_argument('--market-version', type=int)
    start.add_argument('--market-digest')
    start.add_argument('--release', required=True)
    start.add_argument('--mode', choices=('review', 'automatic'), required=True)
    args = vars(parser.parse_args())
    action = args.pop('op')
    with SessionLocal() as db:
        if action in ('review', 'journey'):
            inspect = review if action == 'review' else journey
            print(json.dumps(inspect(db, **args), ensure_ascii=False))
            return
        if action in ('protect', 'release-entry'):
            change = pilot_market.protect if action == 'protect' else pilot_market.release_entry
            change(db, **args)
            db.commit()
        if action == 'start':
            from app.live_reply import assert_armed
            from app.reception_pilot.runtime import settings
            assert_armed(db)
            if (not settings.deepseek_api_key or settings.deepseek_model not in ('deepseek-flash', 'deepseek-v4-flash')
                    or settings.gemini_fallback_enabled or settings.reception_route_understanding_enabled):
                raise ValueError('pilot_flash_configuration_required')
            pilot.start(db, **args)
            db.commit()
        if action in ('stop', 'drain'):
            pilot.close(db, **args, drain=action == 'drain')
        print(json.dumps(status(db), sort_keys=True))


if __name__ == '__main__':
    main()
