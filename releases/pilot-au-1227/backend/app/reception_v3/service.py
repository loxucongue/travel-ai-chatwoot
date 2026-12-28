"""Shared durable V3 reception and delivery state."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.orm.exc import StaleDataError

from app.automation_models import AutomationRun, AutomationSession
from app.material_library import candidate_materials, resolve_materials, tenant_for_session
from app.models import utcnow
from app.model_metering import calls, metrics
from app.model_transport import EvaluationCallError, _retryable as model_transport_failure
from app.reception_v3.decision_recovery import RepeatedDecisionConflict, price_notice
from app.opening_messages import delivery_items, opening_media_info
from app.reception_v3 import release_id, LIVE_ENGINE
from app.reception_v3.runtime import TURN_SECONDS, run_agent
from app.reception_v3 import ali_campaign, ali_introduction, communication, context_gap, interaction_followup, markets, material_recovery
from app.reception_v3.context_notice import context_notice, context_notice_enabled
from app.reception_v3.contact_policy import (
    call_preference_error, can_invite, can_offer, is_invitation, phone_invitation, preview_invitation_error, third_party_invitation,
    fresh_questions, pacing_error, requested_channel,
)
from app.reception_v3.continuity import pending_questions, preserve_advisor_preference, resume_history_ids
from app.reception_v3.skills import compile_skills
from app.reception_v3.quotes import personalize_quotes, reserve_quoted_offers
from app.reception_v3.message_chunks import delivered_in_chunks, split_parts
from app.reception_v3.message_references import scripts, message_route
from app.reception_v3.seasonal_quotes import mentions_departure_time
from app.reception_v3.followup_window import FOLLOWUP_WINDOW, deadline, within_window
from app.reception_v3.route_choice import rejects_current_route
from app.reception_v3.route_understanding import from_run as route_understanding_from_run, contract_failure, DecisionContractError
from app.web_knowledge import active_web_facts
from app.reception_v3 import trip_budget, undecided_followup
from app.reception_v3 import post_quote
from app.reception_v3 import consultation
from app.reception_v3 import alternative_followup, reference_introduction


# A live session may span several releases. Identify the loaded worker code
# once, not the release that originally created this conversation.
RUN_RELEASE = release_id()


def date(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return result if result.tzinfo else result.replace(tzinfo=timezone.utc)


def later(value, seconds):
    return (date(value) + timedelta(seconds=seconds)).isoformat()


def state(row):
    return deepcopy((row.controls or {}).get('v3', {}))


def shared_au_automatic(row):
    """Timing only. Callers separately verify the live owner and active publication."""
    if LIVE_ENGINE != 'pilot3' or row.environment != 'live' or row.engine_version != LIVE_ENGINE:
        return False
    from app.pilot import PIN
    owner = (row.controls or {}).get(PIN) or {}
    approval = owner.get('approval') or {}
    return (owner.get('mode') == 'automatic' and approval.get('shared') is True
            and approval.get('market') == 'au_page')


def save(row, value):
    if LIVE_ENGINE == 'pilot3' and row.environment == 'live':
        # A customer reply and its introduction can continue, but silence
        # should never initiate an additional contact in this cohort.
        for key in ('post_quote_pending', 'alternative_pending', 'interaction_pending'):
            value.pop(key, None)
        if value.get('pending_event') in ('silence_due', 'interaction_due', 'intake_due'):
            value['pending_event'] = None
        value.update(next_check_at=None, next_check_minutes=None, appointment_pending=False, intake_deadline=None)
    row.controls = {**row.controls, 'v3': value}


def followup_response(messages):
    """Attribute only the first reply after an actually submitted proactive touch.

    A newer inbound or ordinary advisor/AI answer ends the attribution window.
    Draft/cancelled/failed messages never establish a touch.
    """
    for message in reversed(messages):
        if message.get('direction') == 'incoming':
            return None
        if (message.get('direction') == 'outgoing' and message.get('status') in
                ('simulated_delivered', 'submitted', 'sent', 'delivered', 'read')):
            return ({'message_id': message.get('id'), 'plan_id': message.get('plan_id'),
                     'sent_at': message.get('sent_at') or message.get('created_at')}
                    if message.get('proactive') else None)
    return None


def followup_materials(materials, messages, route, profile=None):
    """Offer new route photos, including deduplication across catalog aliases."""
    from app.reception_v3.material_rules import followup_media_allowed
    if rejects_current_route(route, profile or {}) or not followup_media_allowed(route, profile):
        return []
    discussion = (profile or {}).get('discussion_route')
    by_key = {m['key']: m for m in materials}
    sent_keys, sent_hashes, sent_ids = set(), set(), set()
    for message in messages:
        if (message.get('direction') != 'outgoing' or message.get('status') not in
                ('simulated_delivered', 'submitted', 'sent', 'delivered', 'read')):
            continue
        key = message.get('asset_key')
        if key:
            sent_keys.add(key)
        digest = message.get('media_hash') or by_key.get(key, {}).get('media_hash')
        if digest:
            sent_hashes.add(digest)
        if message.get('media_id'):
            sent_ids.add(message['media_id'])
    result, offered = [], set()
    # Prefer catalog entries with a useful caption over bare import aliases.
    for material in sorted(materials, key=lambda m: bool(m.get('what_it_shows')), reverse=True):
        identity = material.get('media_hash') or material.get('media_id') or material['key']
        if (route not in material.get('routes', []) or material.get('content_type') != 'image'
                or discussion and discussion != route and discussion not in material.get('routes', [])
                or material['key'] in sent_keys or material.get('media_hash') in sent_hashes
                or material.get('media_id') in sent_ids or identity in offered):
            continue
        offered.add(identity)
        result.append(material)
    return result


def opening_parts(db, row, bundle, *, text_only=False):
    if bundle.get('market') or not markets.has_copy(bundle, markets.reply_locale(bundle, row.memory)):
        return []
    reply = bundle['reply']
    texts = reply.get('opening_messages') or [reply.get('opening_message', '')]
    parts = []
    for item in delivery_items(reply.get('opening_items'), [t for t in texts if t]):
        if text_only and item['content_type'] != 'text':
            continue
        info = opening_media_info(db, item, tenant_for_session(db, row)) if item['content_type'] != 'text' else {}
        parts.append({**info, 'content': item.get('content', ''), 'content_type': item['content_type'],
                      'interval_seconds_after': reply.get('opening_interval_seconds', 2)})
    return parts


"""Present approved Tibet overviews before intake and first-quote illustrations."""
def overview_group(route, spec):
    if route and route.startswith(('tibet_', 'peach_')):
        return next((k for k in spec.get('introduction_sequence', ())
                     if k in ('itinerary_overview', 'itinerary')), None)


def quote_for_preview(message):
    return bool(message.get('is_trip_quote') or message.get('quote_options')
                or (message.get('script_id') or '').startswith('price') and not message.get('text'))


def first_look(db, row, bundle, route, materials=None):
    from app.material_library import candidate_materials, resolve_materials, tenant_for_session
    from app.reception_v3.material_rules import itinerary_previews
    from app.reception_v3.route_choice import rejects_current_route
    from app.reception_v3.seasonal_quotes import seasonal_group
    from app.reception_v3.traveler_documents import scoped_text

    spec = bundle['routes'].get(route, {})
    key = overview_group(route, spec)
    if not key or rejects_current_route(route, row.memory or {}):
        return []
    group = seasonal_group(spec['groups'][key], row.memory or {})
    tenant = tenant_for_session(db, row)
    if not tenant:
        return []
    text = scoped_text(group.get('text', ''), row.memory or {})
    result = []
    if group.get('assets'):
        if materials is None:
            materials = candidate_materials(db, tenant)
        assets = itinerary_previews(bundle, materials, row.messages, row.memory).get(route, {}).get('assets', [])
        approved = {a['key']: a for a in assets if a['key'] in group['assets']}
        if not approved:
            return []
        if any(a['already_delivered'] for a in approved.values()):
            # An incoming message may cancel the caption between the two sends.
            ours = [m for m in row.messages if m.get('overview_route') == route
                    and m.get('direction') == 'outgoing'
                    and m.get('status') in ('sent','submitted','delivered','read','simulated_delivered')]
            if text and any(m.get('asset_key') in approved for m in ours) and not any(m.get('content') for m in ours):
                return [{'content':text, 'content_type':'text', 'overview_route':route}]
            return []
        image = next(k for k in group['assets'] if k in approved)
        try:
            media = resolve_materials(db, [image], route, tenant)
        except ValueError as exc:
            import logging
            logging.getLogger(__name__).warning('overview_unavailable route=%s error=%s', route, type(exc).__name__)
            return []
        if not media:
            return []
        result.append({**media[0], 'content': '', 'overview_route': route})
    if text and not any(m.get('direction') == 'outgoing'
                        and m.get('status') in ('sent','submitted','delivered','read','simulated_delivered')
                        and (m.get('content') == text or (m.get('overview_route') == route and m.get('content')))
                        for m in row.messages):
        result.append({'content': text, 'content_type': 'text', 'overview_route': route})
    return result




def begin_intake(row, value, bundle, route, *, db=None, prepared=None, run_id=None):
    intake = {**bundle.get('intake', {}), **(bundle['routes'].get(route, {}).get('intake') or {})}
    field = intake.get('field', 'party_size')
    known = (row.memory.get('departure_window') or row.memory.get('departure_date_start')) if field == 'departure_window' else (row.memory.get('party_size') or row.memory.get('party_size_range'))
    if (not intake.get('enabled') or not markets.has_copy(bundle, markets.reply_locale(bundle, row.memory))
            or route not in bundle['routes'] or value.get('handoff') or value.get('opt_out') or value.get('intake_status') == 'done'
            or value.get('introduction_route') or value.get('completed_introductions')
            or known):
        return False
    row.controls = {**row.controls, 'route_variant': route}
    if value.get('intake_status') in ('sending', 'waiting'):
        return True
    value.update(intake_status='sending', intake_field=field, intake_wait_seconds=intake['wait_seconds'],
                 pending_event=None, intake_deadline=None)
    if prepared:
        append_plan(row, value, prepared, 'intake', 1, run_id)
        return True
    preview = first_look(db, row, bundle, route) if db is not None else []
    append_plan(row, value, preview + [{'content': intake['question'], 'content_type': 'input_select',
        'content_attributes': {'items': [{'title': option, 'value': option} for option in intake['options']]}}],
        'intake', 1)
    return True


def followup_intervals(value, silence):
    if silence.get('daily_at'):
        return [1440]
    initial = silence.get('initial_checkpoints_minutes')
    if initial is None:
        return silence.get('intervals_minutes', [])
    points = [] if value.get('followup_customer_replied') else list(initial)
    interval = silence.get('recurring_interval_minutes', 180)
    next_point = (points[-1] if points else 0) + interval
    while next_point <= FOLLOWUP_WINDOW.total_seconds() / 60:
        points.append(next_point)
        next_point += interval
    return [point - (points[i-1] if i else 0) for i, point in enumerate(points)]


def active_followup_time(moment, silence):
    clock = date(moment).astimezone(ZoneInfo(silence.get('timezone') or 'Asia/Taipei')).strftime('%H:%M')
    start, end = silence.get('active_start', '00:00'), silence.get('active_end', '23:59')
    return start <= clock < end if start < end else clock >= start or clock < end


def schedule_followup(value, bundle, now, *, reset=False):
    if (value.get('lead_assist') or value.get('await_customer') or
            ((bundle.get('market') or {}).get('release_version') and not bundle['silence']['enabled'])):
        value.update(next_check_at=None, next_check_minutes=None)
        return
    silence = bundle['silence']
    if silence.get('daily_at'):
        schedule_daily_followup(value, silence, now, reset=reset)
        return
    initial = silence.get('initial_checkpoints_minutes')
    intervals = followup_intervals(value, silence)
    if reset or not value.get('followup_anchor'):
        value['followup_anchor'] = (value.get('followup_entry_at', now)
            if initial is not None and not value.get('followup_customer_replied') else now)
    anchor = value['followup_anchor']
    customer = value.get('followup_last_customer_at') or value.get('followup_entry_at') or anchor
    value['followup_until'] = deadline(customer).isoformat()
    value['next_check_at'] = None
    for index in range(value.get('silence_step', 0), len(intervals)):
        target = later(anchor, sum(intervals[:index+1]) * 60)
        first_hour = initial is not None and not value.get('followup_customer_replied') and sum(intervals[:index+1]) <= 60
        if initial is not None and not first_hour and not active_followup_time(target, silence):
            continue  # Skip quiet-hour slots; do not batch them at opening time.
        if date(target) > date(now) and date(target) <= date(value['followup_until']):
            value.update(silence_step=index, next_check_at=target)
            break


def schedule_daily_followup(value, silence, now, *, reset=False):
    """Next local calendar day, at most once; never extend the customer window."""
    if reset or not value.get('followup_anchor'):
        value['followup_anchor'] = now
    zone = ZoneInfo(silence.get('timezone') or 'Asia/Taipei')
    anchor = date(value['followup_anchor']).astimezone(zone)
    current = date(now).astimezone(zone)
    customer = date(value.get('followup_last_customer_at') or value.get('followup_entry_at') or value['followup_anchor'])
    value['followup_until'] = deadline(customer.isoformat()).isoformat()
    hour, minute = map(int, silence['daily_at'].split(':'))
    target = (anchor + timedelta(days=1)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    # Missed dates are skipped, not replayed in a burst. A previously delivered
    # photo and caption count as one touch even if they cross midnight.
    last_touch = value.get('daily_last_touch_at')
    earliest = max(anchor.date() + timedelta(days=1), current.date())
    if last_touch:
        earliest = max(earliest, date(last_touch).astimezone(zone).date() + timedelta(days=1))
    target = target.replace(year=earliest.year, month=earliest.month, day=earliest.day)
    if target <= current:
        target += timedelta(days=1)
    value['next_check_at'] = target.isoformat() if target < date(value['followup_until']) else None
    if not value['next_check_at']:
        value['followup_skip_reason'] = 'outside_channel_window'
    else:
        value.pop('followup_skip_reason', None)


def start(db, row, entry, duration_minutes=525600):
    row.engine_release_id = release_id()
    row.controls = {**row.controls, 'simulation': {
        'status': 'running', 'start_virtual_at': row.virtual_now,
        'end_virtual_at': later(row.virtual_now, duration_minutes * 60),
        'last_wall_at': utcnow(), 'duration_minutes': duration_minutes, 'speed_multiplier': 1,
    }, 'v3': {'buffered_questions': [], 'opt_out': False, 'handoff': False}}
    add_message(db, row, entry, f'entry-{uuid4().hex}')


def pause_unavailable_market(db, row, value=None):
    if row.environment != 'live' or markets.validate_delivery(db, row):
        return False
    # Withdrawing outreach permission invalidates proactive drafts only.
    # The inbox and approved product scope may still be valid for a new question.
    if markets.validate_delivery(db, row, scope_only=True):
        row.messages = [{**m, 'status': 'cancelled', 'cancel_reason': 'market_followup_disabled'}
                        if m.get('status') == 'draft' and m.get('proactive') else m for m in row.messages]
        value = state(row) if value is None else value
        value.update(next_check_at=None, next_check_minutes=None, followup_skip_reason='market_followup_disabled')
        if not any(m.get('status') == 'draft' for m in row.messages):
            value.update(delivery_kind=None, delivery_due_at=None)
        save(row, value)
        return False
    from app.reception_v3.live import handoff
    handoff(db, row, 'market_scope_changed', '服务入口或资料已变化，请顾问确认。')
    return True


def add_message(db, row, content, client_key, content_type='text', attachments=None):
    existing = next((m for m in row.messages if m.get('client_key') == client_key or m.get('id') == client_key), None)
    if existing:
        if existing.get('direction') == 'outgoing':
            raise ValueError('client_key_conflict')
        return
    value = state(row)
    returned = followup_response(row.messages)
    if returned:
        value['followup_return'] = {**returned, 'reply_message_id': client_key,
                                    'replied_at': row.virtual_now}
    elif value.get('followup_return', {}).get('reply_message_id') not in value.get('buffered_questions', []):
        value.pop('followup_return', None)
    previous_incoming = [m for m in row.messages if m.get('direction') == 'incoming']
    value.setdefault('followup_entry_at', previous_incoming[0].get('created_at', row.virtual_now) if previous_incoming else row.virtual_now)
    if previous_incoming:
        value['followup_customer_replied'] = True
    # A reply stops an in-flight silence plan, including its unsent caption.
    proactive_plans = {m.get('plan_id') for m in row.messages if m.get('proactive') and m.get('status') == 'draft'}
    row.messages = [{**m, 'status': 'cancelled'} if m.get('proactive') and m.get('status') == 'draft' else m for m in row.messages]
    if value.get('delivery_plan_id') in proactive_plans:
        value.update(delivery_kind=None, delivery_due_at=None)
    interaction_followup.cancel(value)
    value.pop('interaction_round', None)
    value.pop('interaction_appointment', None)
    row.generation += 1
    for key in ('failed_event', 'attempts', 'retry_at', 'last_error', 'retry_truncated', 'retry_deadline'):
        value.pop(key, None)
    incoming = {'id': client_key, 'client_key': client_key, 'direction': 'incoming',
                'content': content, 'content_type': content_type, 'created_at': row.virtual_now,
                'timeline_sequence': len(row.messages) + 1}
    if attachments:
        from app.reception_v3.customer_images import attachment_metadata
        incoming['attachments'] = attachment_metadata(attachments)
    row.messages = [*row.messages, incoming]
    if pause_unavailable_market(db, row, value):
        return
    if row.environment == 'playground' and (value.get('handoff') or row.controls.get('human')):
        # Still record messages for the advisor. Even a handoff before opening
        # must never enqueue a welcome or turn the automatic clock back on.
        value['buffered_questions'] = [*value.get('buffered_questions', []), client_key]
        value.update(followup_last_customer_at=row.virtual_now, pending_event=None,
                     next_check_at=None, next_check_minutes=None)
        save(row, value)
        row.due_at = None
        return
    reply = value.get('delivery_kind') == 'reply'
    interrupted_company = (value.get('delivery_kind') == 'company_inquiry' and any(
        m.get('plan_id') == value.get('delivery_plan_id') and m.get('status') == 'draft' for m in row.messages))
    if (interrupted_company
            or ((row.environment == 'playground' or LIVE_ENGINE == 'pilot3')
                and (reply or not value.get('delivery_kind') and value.get('answering_questions')))
            or (LIVE_ENGINE == 'pilot3' and value.get('delivery_kind') == 'opening')
            or value.get('delivery_kind') == 'price_notice'
            or any(m.get('quote_review') and m.get('status') == 'draft' for m in row.messages)
            or (reply and reference_introduction.interrupted_plan(row.messages, value))):
        # A new turn may retract any of the assumptions in a multi-part reply.
        # Carry its unfinished request into the next decision with sent history.
        value['buffered_questions'] = [m['id'] for m in pending_questions(row)]
        value.pop('answering_questions', None)
        if interrupted_company:
            value.pop('company_handoff_pending', None)
        plan = value.get('delivery_plan_id')
        row.messages = [{**m, 'status': 'cancelled', 'cancel_reason': 'customer_interrupted'}
                        if m.get('plan_id') == plan and m.get('status') == 'draft' else m for m in row.messages]
        value.update(delivery_kind=None, delivery_due_at=None)
    # Clicking a second configured product card during intake is comparison,
    # not an answer to the intake question or permission to replay two tours.
    if (value.get('intake_status') in ('sending', 'waiting')
            and not value.get('introduction_route') and not value.get('completed_introductions')
            and not value.get('handoff') and not value.get('opt_out') and not row.memory):
        from app.reception_v3.route_choice import entry_comparison
        comparison = entry_comparison(row.messages, markets.compile_for_session(db, row, compile_skills)['routes'])
        if comparison:
            row.controls = {**row.controls, 'route_variant': comparison['preferred_route']}
            value['entry_comparison'] = comparison
            value['followup_last_customer_at'] = row.virtual_now
            value['buffered_questions'] = [*value.get('buffered_questions', []), client_key]
            value['pending_event'] = None
            save(row, value)
            row.due_at = None
            return
    if value.get('delivery_kind') == 'introduction' and mentions_departure_time(content):
        # The customer may answer after the 30-second intake timer fired. Stop
        # delivery immediately, before a model/network round trip can leak old media.
        value['departure_review_pending'] = True
    # Even a bare "7" may change the party size. Pause until the pending
    # classification completes, rather than guessing from units/keywords.
    if value.get('delivery_kind') in ('large_party', 'introduction'):
        value['route_review_pending'] = True
    value['buffered_questions'] = [*value.get('buffered_questions', []), client_key]
    value['next_check_at'] = None
    value['next_check_minutes'] = None
    value['silence_step'] = 0
    value['followup_last_customer_at'] = row.virtual_now
    for key in ('followup_anchor', 'followup_until', 'appointment_pending', 'post_quote_pending', 'alternative_pending'):
        value.pop(key, None)
    if value.get('intake_status') in ('sending', 'waiting'):
        value.update(intake_status='done', intake_deadline=None, intake_answered=True)
        row.messages = [{**m, 'status': 'cancelled'} if m.get('v3_kind') == 'intake' and m.get('status') == 'draft' else m for m in row.messages]
        if value.get('delivery_kind') == 'intake':
            value.update(delivery_kind=None, delivery_due_at=None)
    value['pending_event'] = 'customer_message'
    # Handoff remains terminal for automatic reception. A new user question
    # after opt-out is different: it may be answered without restoring outreach.
    if value.get('handoff'):
        value['pending_event'] = None
    if any(m.get('direction') == 'outgoing' and m.get('status') in ('submitted','sent','delivered','read','simulated_delivered')
           and (m.get('introduction_content') or m.get('reference_introduction_route') or m.get('v3_kind') in ('opening','introduction'))
           for m in row.messages):
        value['opening_started'] = True
    if not value.get('opening_started'):
        bundle = markets.compile_for_session(db, row, compile_skills)
        if bundle.get('intake', {}).get('enabled'):
            # Exact configured advertisement titles only; free text is understood by the Agent.
            from app.reception_v3.route_choice import advertisement_route
            route = advertisement_route(content, bundle['routes'])
            begin_intake(row, value, bundle, route, db=db)
        # Legacy bundles without intake have a separate opening plan. Current
        # free-form entries wait for the language in the first reception decision.
        elif 'intake' not in bundle or bundle.get('market'):
            value['opening_started'] = True
            append_plan(row, value, opening_parts(db, row, bundle), 'opening', bundle['reply'].get('opening_interval_seconds', 2))
    save(row, value)
    row.due_at = utcnow() if value.get('pending_event') else None


def _reply_interval(row, event, kind, parts, interval):
    # Delivery already rechecks the channel for each part. Keep one poll
    # between text replies and preserve any explicit interval_seconds_after.
    if (event == 'customer_message' and kind == 'reply' and shared_au_automatic(row)
            and all(p.get('content_type', 'text') == 'text' and not p.get('media_id')
                    and not p.get('contact_invitation') and not p.get('proactive') for p in parts)):
        return min(interval, 0.5)
    return interval


def append_plan(row, value, parts, kind, interval, run_id=None):
    if not parts:
        return
    parts = split_parts(parts)
    plan_id = uuid4().hex
    messages = list(row.messages)
    for index, part in enumerate(parts):
        if part.get('contact_invitation') and (getattr(row, 'memory', None) or {}).get('calls_declined'):
            part = {**part, 'calls_declined': True}
        messages.append({**part, 'id': f'v3-{uuid4().hex}', 'direction': 'outgoing',
                         'status': 'draft', 'created_at': row.virtual_now,
                         'timeline_sequence': len(messages) + 1, 'run_id': run_id,
                         'v3_kind': kind, 'plan_id': plan_id, 'preserve_delivery_timing': True})
    row.messages = messages
    value['delivery_kind'] = kind
    value['delivery_plan_id'] = plan_id
    value['delivery_interval'] = interval
    value['delivery_due_at'] = row.virtual_now


def quote_receipts(db, conversation_id, messages):
    """Only a receipt for this conversation can confirm a submitted offer.

    Keep the original transcript and invitation history intact. A channel
    callback updates OutboundMessage independently of the draft snapshot.
    """
    from app.models import OutboundMessage

    def needs_receipt(m):
        return (m.get('direction') == 'outgoing' and m.get('status') in ('submitted', 'sent')
                and (m.get('quote_template') or m.get('quote_offer') or m.get('reference_fare')
                     or m.get('checked_alternative') or m.get('rail_source') or m.get('room_source') or m.get('quote_scenario')
                     or m.get('air_context')))

    ids = {m['chatwoot_message_id'] for m in messages if needs_receipt(m) and m.get('chatwoot_message_id')}
    confirmed = set(db.scalars(select(OutboundMessage.chatwoot_message_id).where(
        OutboundMessage.conversation_state_id == conversation_id,
        OutboundMessage.chatwoot_message_id.in_(ids),
        OutboundMessage.status.in_(('delivered', 'read'))))) if ids and conversation_id else set()
    return [{k: v for k, v in m.items() if k not in ('quote_template', 'quote_offer', 'seasonal_quotes', 'party_quote',
                                                              'air_budget', 'air_context', 'reference_fare', 'checked_alternative', 'rail_source', 'room_source', 'quote_scenario')}
            if needs_receipt(m) and m.get('chatwoot_message_id') not in confirmed else m for m in messages]


def parts_for(db, row, bundle, decision, *, followup=False, followup_context=None):
    from app.reception_v3.seasonal_quotes import seasonal_group
    from app.reception_v3.party_quotes import comparison_text, delivery_markers, fare_view, scoped_quote_error, structured_quote
    from app.reception_v3.route_choice import reply_route
    route = decision['route_variant'] or row.controls.get('route_variant', '')
    content_route = reply_route(decision, row.memory, route)
    if (route and route not in bundle['routes']) or (content_route and content_route not in bundle['routes']):
        raise ValueError('v3_unknown_route')
    # Replayed drafts must satisfy the same checked departure as generation.
    from app.reception_v3 import room_terms
    decision = deepcopy(decision)
    review = decision.get('profile') or {}
    if any(m.get('text') for m in decision['messages']):
        delivery = dict(skills=bundle, profile=row.memory or {}, route_variant=route,
                        now=getattr(row, 'virtual_now', None), messages=row.messages,
                        event='silence_due' if followup else 'customer_message',
                        buffered_questions=[] if followup else pending_questions(row))
        from app.reception_v3 import supplier_terms
        supplier_terms.project(delivery, decision, {})
        windows = {q['route']: q for k in ('_departure_check', '_offered_departure_check')
                   if isinstance(q := review.get(k), dict) and q.get('route')}
        for part in decision['messages']:
            revised = room_terms.project(delivery, decision, part, checks=windows)
            if revised is not None:
                part['text'] = revised
    if reference_introduction.presentation_error(decision, route, review.get('_departure_check')):
        raise DecisionContractError('formal_introduction_unavailable')
    from app.reception_v3.departure_evidence import deliverable_fares
    checked = deliverable_fares(decision.get('_checked_seasonal_offers', []), decision, content_route)
    references, delivery_dates = {}, {}
    quote_context = {'messages': getattr(row, 'messages', [])}
    if scoped_quote_error(decision, bundle, row.memory or {}, content_route, checked=checked,
                          now=getattr(row, 'virtual_now', None), references=references,
                          context=quote_context, delivery_dates=delivery_dates):
        raise DecisionContractError('party_quote_not_validated')
    decision = fare_view(decision, bundle, content_route, context=quote_context)
    scenario = decision.get('_fare_scenario')
    if scenario:
        from app.reception_v3.fare_scenario import for_product
        if scenario.get('route') != content_route or bundle.get('market'):
            raise DecisionContractError('party_quote_not_validated')
        for_product(decision, content_route, row.memory or {}, bundle['routes'][content_route])
    error = markets.copy_error(bundle, row.memory, decision, content_route, references=references)
    if error:
        raise DecisionContractError(error)
    locale = markets.reply_locale(bundle, row.memory, decision.get('profile'))
    fixed_copy = markets.has_copy(bundle, locale)
    if (not bundle.get('market') and locale == 'en'
            and any(structured_quote(m) for m in decision['messages'])):
        from app.reception_v3.party_quotes import english_quotes, effective_profile
        bundle = english_quotes(bundle, effective_profile(row.memory or {}, decision.get('profile', {})))
    markers = delivery_markers(decision, bundle, row.memory or {}, content_route, route)
    if any(not marker for marker in markers.values()):
        raise DecisionContractError('party_quote_not_validated')
    parts = []
    tenant_id = tenant_for_session(db, row)
    materials = bundle.get('photos', {}) if bundle.get('market') else {m['key']: m for m in candidate_materials(db, tenant_id)}
    from app.reception_v3.material_rules import eligible_rules, selected_asset, conversation_labels, rule_digest
    allowed_materials = (followup_materials(list(materials.values()), row.messages, route, row.memory)
                         if followup else list(materials.values()))
    rules = {r['id']: r for r in eligible_rules(bundle, list(materials.values()), route,
        conversation_labels(db, row), 'silence_due' if followup else 'customer_message', row.messages, row.memory)}
    from app.reception_v3.route_followup import reference_preview_allowed
    alternative_task = alternative_followup.task({'state':state(row),'profile':row.memory or {},
        'messages':row.messages,'event':'silence_due' if followup else 'customer_message','now':row.virtual_now})
    reference_preview = followup and reference_preview_allowed({
        'skills':bundle,'route_variant':row.controls.get('route_variant',''),
        'profile':row.memory or {},'state':state(row),'event':'silence_due','now':row.virtual_now,'messages':row.messages},decision)
    configured_only = (followup and not reference_preview
                       and bundle.get('silence', {}).get('material_selection') == 'configured_rules')
    diagram = None if followup else material_recovery.select_diagram(
        db, row, bundle, decision, content_route, materials, followup_context)
    series = ali_campaign.choose(row, bundle, decision, rules, allowed_materials, materials, route,
                                 configured_only and not alternative_task, fixed_copy, followup_context)
    repaired = material_recovery.prepare(
        row, bundle, decision, route, content_route, rules, materials, followup_context,
    ) if configured_only and not alternative_task and not series else None
    for message in decision['messages']:
        rule_id = message.get('material_rule_id')
        if not rule_id:
            if configured_only and message['asset_keys']:
                raise DecisionContractError('followup_requires_material_rule')
            continue
        if rule_id not in rules or message['asset_keys']:
            raise DecisionContractError('material_rule_not_eligible')
        rule = rules[rule_id]
        message['asset_keys'] = list(ali_campaign.PICTURES) if series else selected_asset(rule, row.id, row.generation)
        message['text'] = message['text'] or rule['approved_text']
    if followup:
        # Outreach may use configured assets shared by the current discussion,
        # but cannot switch products or launch an introduction on its own.
        allowed = {m['key'] for m in allowed_materials}
        if reference_preview:
            from app.reception_v3.material_rules import itinerary_previews
            preview = itinerary_previews(bundle,list(materials.values()),row.messages,row.memory).get(content_route,{})
            allowed = {m['key'] for m in preview.get('assets',[]) if not m['already_delivered']}
        if alternative_task:
            spec = bundle['routes'][alternative_task['route']]
            allowed = {a for k in spec['introduction_sequence'] for a in
                       seasonal_group(spec['groups'][k],row.memory or {}).get('assets',[])}
        keys = [key for message in decision['messages'] for key in message['asset_keys']]
        if (route != row.controls.get('route_variant', '') or decision['start_introduction']
                or len(keys) > 1 and not (alternative_task or series) or any(key not in allowed for key in keys)):
            raise DecisionContractError('invalid_silence_followup_materials')
    delivered = [m for m in row.messages if m.get('direction') == 'outgoing'
                 and not m.get('private')
                 and m.get('status') in ('simulated_delivered','submitted','sent','delivered','read')]
    seen_keys = {m.get('asset_key') for m in delivered} - {None}
    seen_hashes = {m.get('media_hash') or materials.get(m.get('asset_key'), {}).get('media_hash')
                   for m in delivered} - {None}
    seen_ids = {m.get('media_id') for m in delivered} - {None}
    seen_texts = {m.get('content','').strip() for m in delivered if m.get('content')}

    def add(text, keys, mode='text_then_assets', deduplicate=False, route_hint=None, configured=False):
        from app.reception_v3.traveler_documents import scoped_text
        if configured:
            text = scoped_text(text, row.memory or {})
        deduplicate = deduplicate or followup
        if followup and (text.strip() in seen_texts or delivered_in_chunks(text, delivered)):
            text = ''
        media = []
        for key in keys:
            if key in ali_campaign.PICTURES and not series:
                raise DecisionContractError('ali_campaign_invalid_reference')
            # Comparing routes may reference a different route's image without
            # changing the customer's selected route.
            asset_routes = [r for r in materials.get(key, {}).get('routes', []) if r in bundle['routes']]
            if route_hint and asset_routes and route_hint not in asset_routes:
                raise DecisionContractError('message_asset_route_mismatch')
            asset_route = route_hint or (route if route in asset_routes or not asset_routes else asset_routes[0])
            scoped_groups = bundle['routes'].get(asset_route, {}).get('groups', {})
            excluded = {a for group in scoped_groups.values() for a in group.get('assets', [])
                        if a not in seasonal_group(group, row.memory or {}).get('assets', [])}
            if key in excluded:
                continue
            if bundle.get('market') and asset_route not in materials.get(key, {}).get('routes', []):
                raise DecisionContractError('out_of_scope_material')
            resolved = resolve_materials(db, [key], asset_route, tenant_id)
            for item in resolved:
                if bundle.get('market'):
                    if item.get('media_hash') != materials[key]['media_hash']:
                        raise DecisionContractError('photo_revision_changed')
                    item = {**item, 'name': materials[key]['name']}
                if (deduplicate or asset_route == 'harbin_tw_9d') and (key in seen_keys or item.get('media_hash') in seen_hashes
                                    or item.get('media_id') in seen_ids):
                    continue
                media.append(item)
                seen_keys.add(key)
                if item.get('media_hash'):
                    seen_hashes.add(item['media_hash'])
                if item.get('media_id'):
                    seen_ids.add(item['media_id'])
        media_parts = [{**m, 'content': ''} for m in media]
        text_parts = [{'content': text, 'content_type': 'text'}] if text else []
        parts.extend(media_parts + text_parts if mode == 'assets_then_text' else text_parts + media_parts)
        if text:
            seen_texts.add(text.strip())

    if series:
        return route, ali_campaign.render(db, tenant_id, series, add, parts)
    from app.reception_v3.material_rules import itinerary_previews
    previews = itinerary_previews(bundle, list(materials.values()), row.messages, row.memory)
    automatic_maps = set()
    # Only a single unambiguous route may move ahead of vehicle / hotel details.
    quoted = [m for m in decision['messages'] if quote_for_preview(m)]
    quote_routes = {message_route(bundle, m, content_route) for m in quoted}
    requested = next(iter(quote_routes)) if len(quote_routes) == 1 else content_route
    intro_key = overview_group(requested, bundle['routes'].get(requested, {}))
    permitted = (fixed_copy and not followup and not decision.get('opt_out')
                 and not decision.get('await_customer') and decision.get('action') == 'reply'
                 and (decision.get('route_choice') != 'recommend' or requested == row.controls.get('route_variant'))
                 and not decision.get('reference_introduction_route')
                 and all(m.get('include_itinerary', True) for m in (quoted or decision['messages'])))
    if (intro_key and permitted and len(quote_routes) <= 1
            and (quoted or decision['start_introduction'] or decision.get('route_choice') == 'selected')):
        overview = first_look(db, row, bundle, requested, list(materials.values()))
        parts.extend(overview)
        if quoted:
            automatic_maps.update(a['key'] for a in previews.get(requested, {}).get('assets', [])
                                  if a['already_delivered'])
        for part in overview:
            if part.get('asset_key'):
                automatic_maps.add(part['asset_key'])
                seen_keys.add(part['asset_key'])
            if part.get('content'):
                seen_texts.add(part['content'].strip())
    from app.reception_v3.fare_delivery import fare_lead
    from app.reception_v3.party_quotes import repair_amount
    preface = ''
    for index, message in enumerate(decision['messages']):
        scoped_route = message_route(bundle, message, content_route)
        if fare_lead(message.get('text')):
            # The same-route action was validated above. Never enqueue its
            # introduction on its own, even if a map precedes the fare.
            preface = message['text']
            continue
        if message.get('budget') == 'airfare_only':
            from app.reception_v3.action_output import airfare_text
            air = airfare_text(message, decision, bundle, locale, inbound=not followup,
                               active_route=content_route or (row.memory or {}).get('discussion_route', ''))
            offset = len(parts)
            add(air, [])
            for part in parts[offset:]:
                part['air_budget'] = trip_budget.source_marker(bundle, message.get('route', ''))
                part['air_context'] = {'selected': route, 'discussion': (row.memory or {}).get('discussion_route', '')}
            continue
        available = scripts(bundle, scoped_route)
        for key, group in bundle['routes'].get(scoped_route, {}).get('groups', {}).items():
            if group.get('seasonal_override') and key in available and group.get('audience', 'customer') == 'customer':
                effective = seasonal_group(group, row.memory or {})
                available[key] = {'text': effective['text'], 'assets': effective['assets']}
        script = available.get(message['script_id']) if message['script_id'] else None
        # Presentation order follows a real catalog quote, never customer keywords.
        full_quote = bool(message.get('quote_options') or
                          (message.get('script_id') or '').startswith('price') and not message.get('text'))
        if (fixed_copy and full_quote and not followup and not decision.get('await_customer')
                and message.get('include_itinerary', True)
                and (len(quote_routes) > 1 or not overview_group(scoped_route, bundle['routes'].get(scoped_route, {})))):
            maps = [m['key'] for m in previews.get(scoped_route, {}).get('assets', []) if not m['already_delivered']]
            if maps:
                add('', maps[:1], deduplicate=True, route_hint=scoped_route)
                automatic_maps.update(maps[:1])
        offset = len(parts)
        # A model-authored reply can contain date qualifications and answers to
        # other questions. References must never silently replace that reply.
        text = message['text']
        verified = []
        if full_quote and checked:
            from app.reception_v3.party_quotes import seasonal_applicable, seasonal_context, seasonal_markers, seasonal_text
            verified = seasonal_markers(checked, scoped_route, message, include_ambiguous=True)
        if verified:
            if not seasonal_applicable(verified, bundle, row.virtual_now, row.memory or {}):
                raise DecisionContractError('party_quote_not_validated')
            text = seasonal_text(bundle['routes'][scoped_route], message, verified, script['text'] if script else '',
                                 row.memory or {}, locale)
        elif not text and message['quote_options']:
            from app.reception_v3.party_quotes import reviewed_template
            spec = bundle['routes'][scoped_route]
            text = comparison_text(spec, message['quote_options'],
                                   show_difference=not bundle.get('market') and reviewed_template(spec, scoped_route))
        elif not text and script:
            from app.reception_v3.party_quotes import quote_heading
            text = quote_heading(bundle, markers.get(scoped_route), script['text']) if full_quote else script['text']
        if full_quote and text and index in delivery_dates:
            label = {'en': 'Proposed tour start', 'zh-Hant': '參考參團日', 'zh-Hans': '参考参团日'}.get(locale)
            if label:
                text += f'\n{label} · {delivery_dates[index]}'
        if scenario and structured_quote(message):
            from app.reception_v3.fare_scenario import qualifier
            if index in references:
                example = references[index]['examples'][0]['example_departure']
                text = f'以 {example} 出發試算，僅作起價參考。\n' + text
            else:
                text = qualifier(scenario) + text
        budget_text = ''
        if (full_quote and not followup and decision['action'] == 'reply'
                and (verified or scoped_route in markers)):
            budget_text = trip_budget.render(bundle, scoped_route, message, verified, locale, markers.get(scoped_route))
        # A follow-up about the combined cost need not repeat an identical
        # delivered tariff. The estimate contains the verified tour price.
        if preface:
            if not repair_amount(text):
                raise DecisionContractError('party_quote_not_validated')
            text = preface + '\n' + text
        if not preface and budget_text and any(m.get('quote_template') and m.get('content') == text
                               and m['status'] in ('simulated_delivered', 'delivered', 'read')
                               for m in delivered):
            text = ''
        add(text, [k for k in message['asset_keys'] if k not in automatic_maps],
            route_hint=message.get('route') or (scoped_route if decision.get('route_choice') == 'selected' else None),
            configured=not (message['text'] or verified))
        if room := message.get('_room_source'):
            for part in parts[offset:]:
                if part.get('content'):
                    if room['text'] != part['content']:
                        raise DecisionContractError('room_source_changed')
                    part['room_source'] = room
        rail = decision.get('_rail_reply')
        if rail and message.get('text') == rail['text']:
            for part in parts[offset:]:
                if part.get('content') == rail['text']:
                    part['rail_source'] = rail
        if preface:
            for part in parts[offset:]:
                if part.get('content'):
                    part['fare_with_preface'] = True
            preface = ''
        if budget_text:
            add(budget_text, [])
            parts[-1]['air_budget'] = trip_budget.source_marker(bundle, scoped_route)
        if (full_quote or message.get('is_trip_quote')) and row.environment == 'playground':
            for part in parts[offset:]:
                if part.get('content'):
                    part['is_trip_quote'] = True
        if index in references:
            from app.reception_v3.party_quotes import reference_marker
            source = reference_marker(bundle, scoped_route, route, row.memory or {}, references[index], scenario)
            for part in parts[offset:]:
                if part.get('content'):
                    part['reference_fare'] = source
                    if scenario:
                        part.update(quote_template=True, quote_scenario=dict(scenario))
        if verified:
            scope = seasonal_context(route, row.memory or {}, scoped_route, bool(message.get('quote_options')) and not scenario)
            for part in parts[offset:]:
                if part.get('content'):
                    part.update(seasonal_quotes=verified, seasonal_context=scope)
                    if len(verified) == len(message.get('quote_options') or [message['script_id']]):
                        part['quote_template'] = True
                        if scenario and scenario['route'] == scoped_route:
                            part['quote_scenario'] = dict(scenario)
        if scoped_route in markers and structured_quote(message):
            for part in parts[offset:]:
                if part.get('content'):
                    part['party_quote'] = markers[scoped_route]
                    if full_quote and not message['text']:
                        part['quote_template'] = True
        if message.get('question_topic'):
            for part in parts[offset:]:
                if part.get('content'):
                    part['question_topic'] = message['question_topic']
                    if message['question_topic'] == 'travel_scope' and message.get('question_traveler'):
                        part['question_traveler'] = message['question_traveler']
        if message.get('alternative_offer_route') and not followup:
            for part in parts[offset:]:
                if part.get('content'):
                    part.update(alternative_offer_route=message['alternative_offer_route'],
                                alternative_source_message_id=message['alternative_source_message_id'])
        lead = bundle.get('lead_capture', {})
        if (full_quote or message.get('is_trip_quote')) and not followup and lead.get('enabled') and lead.get('post_quote_invitation_minutes'):
            for part in parts[offset:]:
                if part.get('content'):
                    part['post_quote_minutes'] = lead['post_quote_invitation_minutes']
        if is_invitation(message):
            for part in parts[offset:]:
                if part.get('content'):
                    part['contact_invitation'] = True
                    if bundle.get('market', {}).get('same_channel_products'):
                        # Bind the service that authorized this invitation, not a
                        # stale selected route or an ID supplied on the invitation.
                        part['route_variant'] = content_route or (row.memory or {}).get('discussion_route', '')
                    part['contact_channels'] = bundle.get('lead_capture', {}).get('channels', [])
                    if followup:
                        if state(row).get('post_quote_pending'):
                            part['post_quote_contact_invitation'] = True
                        else:
                            part['next_day_contact_invitation'] = bool(bundle.get('lead_capture', {}).get('next_day_invitation_enabled'))
        if message.get('material_rule_id'):
            original = next(r for r in bundle['material_rules'] if r['id'] == message['material_rule_id'])
            for part in parts[offset:]:
                part.update(material_rule_id=original['id'], material_rule_digest=rule_digest(original))
        if diagram and diagram[0] == index:
            parts.append(diagram[1])
    if fixed_copy and (alternative_task or decision.get('reference_introduction_route')) and decision['action'] == 'reply':
        target = decision.get('reference_introduction_route') or alternative_task['route']
        spec = bundle['routes'][target]
        if target in ('tibet_overview_10d', 'tibet_ali_15d') and decision.get('reference_introduction_route'):
            check = review.get('_offered_departure_check') or review.get('_departure_check')
            preface = ('您詢問的時段這條線路未開放，以下行程僅供改期參考。'
                       if reference_introduction.closed_window(target, check)
                       else '先給您參考行程安排，實際可出發的日期還要再確認。')
            add(preface, [])
            parts[-1]['reference_preface_route'] = target
        excluded = {'advisor_greeting','entry_question','read_check','contact_request','contact_transition',
                    'price_reference','price_deferral','party_question','departure_question','travel_companions'}
        for key in spec['introduction_sequence']:
            if key in excluded:
                continue
            group = seasonal_group(spec['groups'][key],row.memory or {})
            offset = len(parts)
            add(group['text'],group['assets'],group.get('delivery_mode','assets_then_text'),
                deduplicate=True,route_hint=target,configured=True)
            for part in parts[offset:]:
                part.update(reference_introduction_route=target,reference_group=key)
        if not bundle.get('market') and decision.get('reference_introduction_route') == 'peach_11d_2027':
            add('以上先給您參考桃花＋珠峰11日；9日行程少了珠峰段兩天，不上珠峰，其他安排可依兩條行程表比較。', [])
            parts[-1]['reference_comparison_route'] = target
    if decision['start_introduction']:
        if not route:
            raise ValueError('v3_introduction_requires_route')
        spec = bundle['routes'][route]
        comparison = state(row).get('entry_comparison') or {}
        previous_route = row.controls.get('route_variant', '')
        switching = bool(previous_route and previous_route != route and (
            state(row).get('introduction_route') or state(row).get('completed_introductions')
            or any(m.get('v3_kind') == 'introduction' for m in delivered)))
        sequence = spec.get('switch_introduction_sequence') if switching else None
        from_reference = any(m.get('reference_introduction_route') == route for m in delivered)
        for key in sequence or spec['introduction_sequence']:
            if from_reference and key == 'advisor_greeting':
                continue
            group = seasonal_group(spec['groups'][key], row.memory or {})
            if key == overview_group(route, spec) and group['text'].strip() in seen_texts:
                group = {**group, 'text': ''}
            if route == 'harbin_tw_9d' and group['text'] in seen_texts:
                group = {**group, 'text': ''}
            intro_offset = len(parts)
            add(group['text'], group['assets'], group.get('delivery_mode', 'assets_then_text'),
                deduplicate=True, configured=True)
            for part in parts[intro_offset:]:
                part.update(introduction_content=True, introduction_route=route)
                if route == ali_introduction.ROUTE:
                    part['ali_intro_group'] = key
        if (comparison.get('preferred_route') == route
                and not any(m.get('entry_comparison_summary') for m in delivered)):
            add(comparison['summary'], [])
            parts[-1]['entry_comparison_summary'] = True
    if decision['start_introduction'] or decision.get('reference_introduction_route') or alternative_task:
        parts = reference_introduction.remaining_parts(parts, delivered, state(row).get('introduction_route'))
    if checked and not followup and decision['action'] == 'reply':
        from app.reception_v3.context_routes import mark_checked_alternatives
        mark_checked_alternatives(parts, checked, bundle, route)
    if repaired:
        material_recovery.verify_parts(db, row, route, rules[repaired], bundle, parts, delivered, materials)
    if followup and not alternative_task and any(p.get('asset_key') for p in parts):
        from app.reception_v3.material_rules import followup_media_allowed
        if not followup_media_allowed(route, row.memory):
            raise DecisionContractError('invalid_silence_followup_materials')
    if (not followup and decision['action'] == 'reply' and not decision.get('start_introduction')
            and not decision.get('reference_introduction_route') and markers
            and (bundle.get('market') or {}).get('id') == 'au_page'):
        from app.reception_v3 import au_fare_card
        dates = {message_route(bundle, decision['messages'][i], content_route): day
                 for i, day in delivery_dates.items()}
        parts = au_fare_card.present(parts, bundle, dates)
    return route, parts


def update_profile(db, row, run, decision, *, bundle=None):
    previous_memory = row.memory
    from app.reception_v3.route_choice import (preserve_selection, recommendation_contract_error,
                                               selection_source, selection_status, validate_selection_scope)
    understanding = route_understanding_from_run(run)
    # Replay can supply a prior raw decision. Apply the same verified route
    # scope before persisting memory, resolving templates or enqueueing a plan.
    checked = validate_selection_scope(decision, run.input_snapshot, understanding)
    scoped = preserve_selection(checked, run.input_snapshot, understanding)
    if scoped.get('route_choice') == 'recommend':
        # The actual selection and catalog must still match at execution.
        # Older snapshots may contain only the event.
        error = recommendation_contract_error(scoped, {
            'route_variant': row.controls.get('route_variant', ''),
            'skills': bundle if bundle is not None else run.input_snapshot.get('skills', {}),
            'profile': previous_memory or {},
        })
        if error:
            raise DecisionContractError(error)
    history = (quote_receipts(db, getattr(row, 'conversation_state_id', None), row.messages)
               if row.environment == 'live' else row.messages)
    customer_context = {
        **run.input_snapshot, 'messages': history, 'profile': previous_memory or {},
        'skills': bundle if bundle is not None else run.input_snapshot.get('skills', {}),
    }
    from app.reception_v3.departure_evidence import reconcile_reference_reply
    from app.reception_v3.party_quotes import completion_profile
    scoped = completion_profile(scoped, customer_context)
    scoped = reconcile_reference_reply(scoped, customer_context)
    scoped = consultation.reconcile_travel_scope(scoped, customer_context)
    scoped = consultation.reconcile_party(scoped, customer_context)
    if scoped is not decision:
        run.decision = scoped
        decision.update(scoped)
    from app.reception_v3 import fare_date_source, traveler_refs
    profile = {k:v for k,v in decision['profile'].items() if k not in (
        fare_date_source.KEY,
        traveler_refs.KEY, 'traveler_refs',
        'service_reply', 'service_scope', 'supplier_confirmations', 'service_review', '_service_review',
        'campaign_source', 'ad_id', 'ad_name', 'referral',
        '_route_offer', '_route_dialogue', '_consultation_needs', '_consultation_asked',
        '_consultation_previous_concern_id', '_party_evidence', '_route_checks', '_product_notes', communication.KEY)}
    if 'calls_declined' in profile or (previous_memory or {}).get('calls_declined'):
        # A replay must use the current permission and still-pending customer evidence.
        pending = {m.get('id') for m in run.input_snapshot.get('buffered_questions', [])}
        error = call_preference_error({
            **run.input_snapshot, 'skills': bundle if bundle is not None else run.input_snapshot.get('skills', {}),
            'profile': previous_memory or {}, 'state': state(row),
            'buffered_questions': [m for m in pending_questions(row) if m['id'] in pending],
        }, decision)
        if error:
            raise DecisionContractError(error)
    if (row.environment == 'playground' and ('contact_capture_declined' in profile or 'contact_preference' in profile)
            and preserve_advisor_preference(row, run.input_snapshot, decision)):
        profile.pop('contact_capture_declined', None)
        profile.pop('contact_preference', None)
    if (decision.get('route_choice','unchanged')!='recommend' and profile.get('discussion_route')
            and profile['discussion_route']!=(row.memory or {}).get('discussion_route')):
        profile.pop('discussion_route')
    memory = {**(row.memory or {}), **profile}
    if (customer_context.get('skills') or {}).get('market'):
        traveler_refs.remember(memory, customer_context, run)
    if memory.get('calls_declined') and memory.get('contact_preference') == '电话':
        memory.pop('contact_preference')
    from app.reception_v3.context_routes import remember_checks
    remember_checks(memory, run.input_snapshot, profile)
    fare_date_source.remember(memory, customer_context)
    if ((run.input_snapshot.get('skills') or {}).get(communication.KEY)
            and (row.environment == 'playground' or row.controls.get('_market_release'))):
        choice = communication.from_run(run)
        if choice:
            memory[communication.KEY] = choice
    party_changed = any(k in profile and profile[k] != (previous_memory or {}).get(k)
                        for k in consultation.PARTY_FIELDS)
    protected_party = (any((previous_memory or {}).get(k) for k in consultation.PARTY_FIELDS)
                       or (previous_memory or {}).get('_party_evidence')
                       or ((previous_memory or {}).get('_consultation_needs') or {}).get('party')
                       or profile.get('_departure_check') or profile.get('_offered_departure_check')
                       or (party_changed and (consultation.requires_trial_quantity(customer_context, profile)
                                              or consultation.unattributed_number_turn(customer_context))))
    if (any(decision.get(k) for k in ('party_evidence', 'need_evidence', 'asked_evidence'))
            or party_changed and protected_party):
        # A replayed decision must still match the latest customer corrections
        # before we commit either its raw profile fields or their provenance.
        error = consultation.validation_error({**decision, 'profile': profile}, customer_context)
        if error:
            raise ValueError(error)
        memory.update(consultation.memory_updates(decision, row.messages, memory))
        if any(n['topic'] == 'departure' and n['status'] in ('undecided', 'declined')
               and n['message_id'] in {m['id'] for m in customer_context.get('buffered_questions', [])}
               for n in decision.get('need_evidence', [])):
            from app.reception_v3.departure_evidence import without_departure
            memory = without_departure(memory)
        from app.reception_v3 import product_notes
        product_notes.remember(memory, customer_context, decision)
    if understanding:
        memory['_route_dialogue'] = {**understanding, 'updated_at': row.virtual_now,
                                    'run_id': run.id, 'generation': row.generation}
    latest = next((m for m in reversed(row.messages) if m.get('direction') == 'incoming'), {})
    choice = decision.get('route_choice', 'unchanged')
    offer = (row.memory or {}).get('_route_offer') or {}
    if choice == 'recommend':
        suggested = memory.get('discussion_route')
        if not suggested:
            raise ValueError('recommendation_missing_discussion_route')
        if '_offered_departure_check' not in profile:
            memory.pop('_offered_departure_check', None)
        memory['_route_offer'] = {'route':suggested, 'status':'offered',
            'source_message_id':latest.get('id'), 'updated_at':row.virtual_now}
        prior_selection = offer.get('route') if offer.get('status') == 'accepted' else offer.get('prior_selection')
        if prior_selection and prior_selection == run.input_snapshot.get('route_variant'):
            memory['_route_offer']['prior_selection'] = prior_selection
    elif (choice == 'selected' and decision.get('route_variant')
          and not (offer.get('status') == 'offered' and offer.get('route') != decision['route_variant']
                   and rejects_current_route(offer['route'],memory))):
        status = selection_status(decision, run.input_snapshot, understanding)
        # A follow-up about the same tour is not new evidence of acceptance.
        if not (offer.get('route') == decision['route_variant']
                and offer.get('status') == status == 'accepted'):
            source_id = selection_source(decision, run.input_snapshot, understanding) or latest.get('id')
            memory['_route_offer'] = {**offer, 'route':decision['route_variant'], 'status':status,
                'source_message_id':source_id, 'updated_at':row.virtual_now}
    elif offer and (rejects_current_route(offer['route'], memory)
                   or 'discussion_route' in profile and not profile['discussion_route']):
        memory['_route_offer'] = {**offer, 'status':'rejected',
            'source_message_id':latest.get('id'), 'updated_at':row.virtual_now}
        memory.pop('discussion_route', None)
        memory.pop('_offered_departure_check', None)
    if profile.get('party_size') is not None:
        memory.pop('party_size_range', None)
        memory.pop('party_size_min', None)
    elif profile.get('party_size_range'):
        memory.pop('party_size', None)
        if 'party_size_min' not in profile:
            memory.pop('party_size_min', None)
    row.memory = memory
    if row.environment == 'live' and any(
            row.memory.get(k) != (previous_memory or {}).get(k) for k in ('party_size', 'party_size_range', 'party_size_min', 'trip_days')):
        from app.advisor_assignment import emit
        from app.models import ConversationState
        conversation = db.get(ConversationState, row.conversation_state_id)
        assignment = emit(db, conversation, ['customer.profile'], f'profile:{run.id}',
                          {**row.memory, 'route_variant': decision['route_variant'] or row.controls.get('route_variant',''),
                           'summary': decision.get('handoff_reason') or '客户确认了人数或行程天数'})
        if assignment and assignment.rule_id and assignment.action == 'handoff':
            run.trace = {**(run.trace or {}), 'assignment_rule': assignment.rule_id}
            return True
    return False


def apply_pacing(row, value, snapshot, bundle, decision):
    """Keep the two customer permissions tied to their original message IDs."""
    if not (decision.get('await_customer') or value.get('await_customer') or value.get('contact_deferred')
            or decision.get('start_introduction') or decision.get('reference_introduction_route')):
        return
    pending = {m.get('id') for m in snapshot.get('buffered_questions', [])}
    context = {**snapshot, 'state': value, 'skills': bundle, 'messages': row.messages, 'profile': row.memory or {},
               'buffered_questions': [m for m in pending_questions(row) if m['id'] in pending]}
    error = pacing_error(context, decision)
    if error:
        raise DecisionContractError(error)
    questions = fresh_questions(context)
    if decision.get('await_customer'):
        value['await_customer'] = questions[-1]['id']
        if decision['await_customer'] == 'contact':
            value['contact_deferred'] = questions[-1]['id']
    elif decision.get('opt_out') or requested_channel(context, decision):
        value.pop('await_customer', None)
        value.pop('contact_deferred', None)
    elif questions and decision.get('substantive_reply') is True:
        value.pop('await_customer', None)
    if value.get('await_customer'):
        for key in ('handoff_after_plan', 'introduction_route', 'route_checkpoint', 'post_quote_pending',
                    'alternative_pending', 'interaction_pending', 'interaction_round'):
            value.pop(key, None)
        value.update(intake_status='done', intake_deadline=None, next_check_at=None, next_check_minutes=None)


def _sensitive_update(snapshot, decision):
    """Only an explicit classification of a current public customer turn can stop replies."""
    if snapshot.get('event') not in ('customer_message', 'introduction_completed'):
        return {}
    changes = decision.get('profile') or {}
    flags = {key: changes[key] for key, allowed in (
        ('reception_status', ('sensitive', 'abusive')),
        ('beijing_request_kind', ('sensitive',)),
        ('yunnan_request_kind', ('sensitive',)),
    ) if changes.get(key) in allowed}
    if flags and any(isinstance(m, dict) and m.get('direction') == 'incoming' and consultation.customer_input(m)
                     for m in snapshot.get('buffered_questions') or []):
        return flags
    return {}


def apply_decision(db, row, run, bundle, decision):
    from app.reception_v3.harbin_policy import review, source_review
    markets.validate_session(db, row, bundle)
    if flagged := _sensitive_update(run.input_snapshot, decision):
        # Stop before contact notices, price resolution or a queued introduction.
        # Do not include free-form customer text in advisor notifications.
        from app.reception_v3.profile_labels import apply as label_profile
        row.memory = {**row.memory, **flagged}
        label_profile(db, row, {'profile_labels': {k: {v: ['敏感・轉真人']} for k, v in flagged.items()}})
        value = state(row)
        value.update(handoff=True, handoff_type='sensitive', last_reason='sensitive',
                     handoff_reason='本輪涉及敏感話題，已暫停自動回覆，請顧問核對。', next_check_minutes=None)
        if decision.get('opt_out'):
            value['opt_out'] = True
        if row.environment != 'playground':
            value['buffered_questions'] = []
        save(row, value)
        run.trace = {**(run.trace or {}), 'execution_reason': 'sensitive_handoff',
                     'suppressed_handoff_messages': len(decision.get('messages', []))}
        if row.environment == 'live':
            from app.reception_v3.live import handoff_from_decision
            handoff_from_decision(db, row)
        else:
            row.controls = {**row.controls, 'human': True}
            control(row, 'stop')
        return
    # Recheck imported/replayed decisions before contact notices or sales plans.
    from app.reception_v3.lead_assist import resolve_requested
    from app.reception_v3.decision_recovery import clarify_queued_count
    review_log = {}
    requested = resolve_requested(run.input_snapshot, decision, log=review_log, replay=True)
    if bundle.get('market') and requested.get('action') == 'handoff':
        from app.reception_v3 import market_review
        if market_review.policy(bundle):
            from app.reception_v3 import traveler_refs
            live = {m.get('id'): m for m in pending_questions(row)}
            original = run.input_snapshot.get('buffered_questions', [])
            fresh = [m for m in original if m.get('id') in live and
                     live[m['id']].get('content') == m.get('content')]
            scope = dict(run.input_snapshot, skills=bundle, messages=row.messages, profile=row.memory or {},
                         route_variant=row.controls.get('route_variant'), now=row.virtual_now,
                         state=state(row), buffered_questions=fresh)
            refs = traveler_refs.decision_refs(run)
            requested = market_review.resolve(traveler_refs.pricing_context(scope, refs), requested, None,
                                              review_log, replay=True)
    resolved = clarify_queued_count(run.input_snapshot, requested)
    if review_log:
        run.trace = {**(run.trace or {}), **review_log}
    if resolved is not decision:
        decision = run.decision = resolved
    if (decision.get('reason') == 'requested_review_pending' and decision['action'] == 'wait'
            and not decision['messages']):
        # Unclear authority: neither revive an old presentation nor claim a
        # handover. Only a fresh inbound message or an operator may resume it.
        value = state(row)
        _keep_quote_evidence(row, value, run.input_snapshot, decision)
        _hold_sales(row, value, 'requested_review_pending', replied=False)
        run.trace = {**(run.trace or {}), 'execution_reason': 'requested_review_pending'}
        save(row, value)
        return
    if run.input_snapshot.get('event') != 'customer_message':
        decision.get('profile', {}).pop('reply_locale', None)
    locale = markets.reply_locale(bundle, row.memory, decision.get('profile'))
    if (state(row).get('delivery_kind') in ('introduction', 'large_party')
            and locale != markets.reply_locale(bundle, row.memory)):
        # The pending copy was authorized for the previous language.
        decision['interrupt'] = True
    if bundle.get('market'):
        error = markets.decision_error({**run.input_snapshot, 'skills': bundle, 'profile': row.memory or {}}, decision)
        if error:
            raise ValueError(error)
        if locale in markets.LOCALES and locale != bundle['market']['locale']:
            bundle = markets.localize(deepcopy(bundle), locale)
    if "harbin_tw_9d" in bundle["routes"]:
        decision = source_review(db, row, run.input_snapshot.get("event"), decision)
    if not bundle.get('market'):
        decision = review(decision, row, run.input_snapshot.get('event'))
    if decision is None:
        value = state(row)
        interaction_followup.cancel(value)
        value.pop('route_checkpoint', None)
        value.update(pending_event=None, next_check_at=None, next_check_minutes=None,
                     last_reason='harbin_followup_suppressed')
        save(row, value)
        row.due_at = None
        return
    from app.reception_v3 import company_inquiry
    if decision.get('company_inquiry') == 'identity':
        decision = run.decision = company_inquiry.resolve_identity(
            {**run.input_snapshot, 'skills': bundle, 'profile': row.memory or {}, 'state': state(row)}, decision)
    company_kind = None if bundle.get('market') else company_inquiry.requested_kind(run.input_snapshot, decision)
    if company_kind:
        if decision.get('opt_out') or state(row).get('opt_out'):
            # No automatic disclosure or free-form company details after refusal.
            decision = run.decision = dict(decision, action='handoff', handoff_type='knowledge',
                handoff_reason='公司咨询，客户已拒联，未自动发送说明。', company_inquiry='',
                notify_contact=False, messages=[], start_introduction=False)
        elif company_inquiry.begin(row, run, company_kind):
            return
    value = state(row)
    if run.input_snapshot.get('event') == 'interaction_due':
        error = interaction_followup.validation_error(decision, run.input_snapshot)
        if error:
            raise ValueError(error)
        interaction_followup.consume(value)
        value['pending_event'] = None
        parts = [{'content':m['text'], 'content_type':'text'} for m in decision['messages'] if m.get('text')]
        append_plan(row, value, parts, 'reply', 2, run.id)
        row.messages = [{**m, 'proactive':True, 'interaction_touch':True,
                         'interaction_revision':value.get('interaction_policy', {}).get('revision'),
                         'interaction_round':value.get('interaction_round')}
                        if m.get('run_id') == run.id else m for m in row.messages]
        if decision.get('opt_out'):
            value['opt_out'] = True
        save(row, value)
        row.due_at = None
        return
    post_quote_review = post_quote.due(run.input_snapshot)
    alternative_review = run.input_snapshot.get('event') == 'silence_due' and not post_quote_review and bool(value.get('alternative_pending'))
    if run.input_snapshot.get('event') == 'customer_message' and decision.get('substantive_reply') is not None:
        buffered = set(value.get('buffered_questions', []))
        row.messages = [{**m, 'substantive_customer': decision['substantive_reply']}
                        if m.get('direction') == 'incoming' and m.get('id') in buffered else m
                        for m in row.messages]
    if (run.input_snapshot.get('event') == 'silence_due' and not value.get('human_followup')
            and decision['action'] == 'wait' and not decision['messages']
            and any(log.get('node') == 'repetition_review' and log.get('followup_suppressed')
                    for log in (run.trace or {}).get('logs', []))):
        # A reviewed optional touch is skipped, not a fresh business decision.
        # Do not revalidate a required invitation, launch large-party intake or
        # apply profile changes after choosing not to communicate this turn.
        value.update(pending_event=None, next_check_at=None, silence_step=value.get('silence_step', 0)+1,
                     last_reason='followup_review_wait', followup_settings=deepcopy(bundle['silence']))
        if post_quote_review:
            post_quote.consume(value)
        if alternative_review:
            alternative_followup.consume(value)
        schedule_followup(value, bundle, row.virtual_now)
        save(row, value)
        row.due_at = None
        return
    value.pop('departure_review_pending', None)
    value.pop('route_review_pending', None)
    if value.get('human_followup') and decision['action'] != 'handoff':
        # Follow-up permission cannot reopen intake, reprice, or change profile.
        if decision['action'] not in ('reply','wait') or decision['start_introduction'] or len(decision['messages'])>1:
            raise ValueError('invalid_advisor_followup')
        parts=[{'content':m['text'],'content_type':'text'} for m in decision['messages'] if m['text']]
        if any(m['script_id'] or m.get('quote_options') or m['asset_keys'] for m in decision['messages']):
            raise ValueError('invalid_advisor_followup')
        value.update(pending_event=None,next_check_at=None,next_check_minutes=1440,appointment_pending=False,
                     last_reason=decision['reason'],followup_settings=deepcopy(bundle['silence']))
        append_plan(row,value,parts,'reply',2,run.id)
        row.messages=[{**m,'proactive':True} if m.get('run_id')==run.id else m for m in row.messages]
        if not parts:
            schedule_followup(value,bundle,row.virtual_now,reset=True)
        save(row, value)
        row.due_at = None
        return
    from app.reception_v3.lead_assist import resolve_contact_action
    resolved = resolve_contact_action(bundle, run.input_snapshot, decision)
    if resolved is not decision:
        decision = run.decision = resolved
        run.trace = {**(run.trace or {}), 'contact_policy_applied': 'handoff'}
    logs = (run.trace or {}).get('logs') or []
    quote_deferred = (decision['action'] == 'reply' and run.input_snapshot.get('event') == 'customer_message'
                      and logs and logs[-1].get('quote_deferred'))
    if quote_deferred:
        _cancel_party_plan(row, value)
    from_card = bool(logs and logs[-1].get('reference_from_card'))
    if decision.get('reference_introduction_route') == 'peach_9d_2027' or from_card:
        error = reference_introduction.validation_error(decision, {
            **run.input_snapshot, 'skills': bundle, 'profile': row.memory or {}, 'state': value,
            'messages': row.messages, 'route_variant': row.controls.get('route_variant', ''),
        }, from_card=from_card)
        if error:
            raise DecisionContractError(error)
    apply_pacing(row, value, run.input_snapshot, bundle, decision)
    previous_memory = row.memory
    if update_profile(db, row, run, decision, bundle=bundle):
        return
    if decision.get('route_choice') == 'selected' and decision.get('route_variant'):
        # Acceptance closes the offer; it does not erase any customer slots or
        # alter the human/AI owner controls.
        row.memory = {k:v for k,v in row.memory.items() if k not in ('discussion_route','_offered_departure_check')}
        if (row.memory.get('_departure_check') or {}).get('route') not in (None, decision['route_variant']):
            row.memory = {k:v for k,v in row.memory.items() if k != '_departure_check'}
    route_policy = bundle['routes'].get(decision['route_variant'] or row.controls.get('route_variant', ''), {})
    from app.reception_v3.profile_labels import apply as apply_profile_labels
    apply_profile_labels(db, row, route_policy, routes=bundle['routes'], updates=decision.get('profile'))
    from app.reception_v3.large_party import begin as begin_large_party
    save(row, value)
    if (not quote_deferred and not value.get('await_customer') and decision.get('reason') != 'unattributed_party_number'
            and begin_large_party(db, row, run, bundle, decision)):
        return
    value = state(row)
    if decision['action'] == 'handoff':
        # Handoff is an internal action, including this turn. Do not resolve
        # or enqueue the model's text/assets, even if it supplied a farewell.
        if decision.get('opt_out'):
            value['opt_out'] = True
        value.update(handoff=True, handoff_reason=decision['handoff_reason'],
                     handoff_type=decision.get('handoff_type', 'other'),
                     next_check_minutes=None, last_reason=decision['reason'])
        if row.environment != 'playground':
            value['buffered_questions'] = []
        row.controls = {**row.controls, 'human': True}
        if decision['route_variant']:
            row.controls = {**row.controls, 'route_variant': decision['route_variant']}
        save(row, value)
        control(row, 'stop')
        run.trace = {**(run.trace or {}), 'execution_reason': 'silent_handoff',
                     'handoff_type': value['handoff_type'],
                     'handoff_reason_provided': bool((decision.get('handoff_reason') or '').strip()),
                     'suppressed_handoff_messages': len(decision['messages'])}
        if row.environment == 'live':
            from app.reception_v3.live import handoff_from_decision
            handoff_from_decision(db, row)
        return
    if decision.get('notify_contact'):
        from app.reception_v3.lead_assist import notify
        notify(db, row, value, decision, bundle)
    selected_route = decision['route_variant'] or row.controls.get('route_variant', '')
    try:
        decision, ali_flow = ali_introduction.prepare_turn(row, value, run, decision, selected_route, bundle)
    except DecisionContractError:
        row.memory = previous_memory
        raise
    if (selected_route and not decision['messages']
            and decision['action'] != 'handoff' and decision['opt_out'] is not True
            and not decision['interrupt'] and row.memory.get('reception_status') != 'abusive'
            and decision.get('route_choice') != 'recommend'
            and not rejects_current_route(selected_route, row.memory)
            and (decision['start_introduction'] or (not decision['messages'] and decision['action'] == 'wait'
                 and run.input_snapshot.get('event') != 'silence_due'))):
        if begin_intake(row, value, bundle, selected_route, db=db):
            save(row, value)
            row.due_at = None
            return
    # Resolve references before changing state, so a missing image cannot leave
    # a half-installed plan or be recorded as delivered.
    try:
        route, parts = parts_for(db, row, bundle, decision,
                                followup=run.input_snapshot.get('event') == 'silence_due',
                                followup_context=run.input_snapshot)
    except Exception as exc:
        row.memory = previous_memory
        # A quote can still expire after validation. Hand this failure to
        # the same recovery path as generation, without sending draft text
        # or committing a product selection. Ownership is checked again
        # after rollback, before any notice enters the delivery queue.
        if (isinstance(exc, DecisionContractError) and str(exc) == 'party_quote_not_validated'
                and run.input_snapshot.get('event') == 'customer_message' and decision.get('action') == 'reply'):
            from app.reception_v3.decision_recovery import PriceRecovery, price_component
            from app.reception_v3.party_quotes import structured_quote
            if any(map(structured_quote, decision['messages'])):
                recovery = PriceRecovery()
                recovery.remember(dict(run.input_snapshot, skills=bundle), decision, party_verified=True)
                recovery.component = price_component(decision)
                recovery.attach(exc)
        raise
    if ali_flow == 'intake' and begin_intake(row, value, bundle, route, prepared=parts, run_id=run.id):
        save(row, value)
        row.due_at = None
        return
    if ali_flow == 'resume':
        parts = ali_introduction.remaining(parts, row.messages, bundle['routes'][route], decision, value)
    if decision['opt_out'] is True:
        value['opt_out'] = True
    # A direct reply owns the next delivery. Only queue/wait can leave the
    # existing introduction in control without discarding a customer answer.
    direct_reply = (value.get('delivery_kind') == 'introduction' and run.input_snapshot.get('event') == 'customer_message'
                    and decision['action'] == 'reply' and (decision['start_introduction'] or bool(parts)))
    if decision['interrupt'] or direct_reply or value.get('await_customer') or decision['opt_out'] is True:
        row.messages = [{**m, 'status': 'cancelled'} if m.get('status') == 'draft' else m for m in row.messages]
        value['delivery_kind'] = None
        value['delivery_due_at'] = None
        value['intake_deadline'] = None
    if value.get('delivery_kind') == 'introduction' and not decision['interrupt'] and decision['action'] != 'handoff':
        value['pending_event'] = None
        row.due_at = None
        save(row, value)
        return
    if route:
        row.controls = {**row.controls, 'route_variant': route}
    if parts and decision.get('pending_checks') and not bundle.get('market') and not quote_deferred:
        from app.reception_v3 import advisor_checks, quote_review
        checks = decision['pending_checks']
        quote_review.register_checks(db, row, run, decision, value)
        from app.reception_v3.transport_reply import CHECKS
        topics = (decision.get('_rail_reply') or {}).get('topics', [])
        other = [c for c in checks if CHECKS.get(c['kind']) not in topics]
        if other and parts[-1].get('content') == advisor_checks.notice(other):
            parts[-1].update(advisor_check_notice=True, advisor_sources=other)
        rail_items = [c for c in checks if c not in other]
        for part in parts:
            if rail_items and part.get('rail_source'):
                part.update(advisor_check_notice=True, advisor_sources=rail_items)
    # Free-form entry text needs the same-turn language decision before the welcome.
    intake = bundle.get('intake', {}).get('enabled')
    if (intake and parts and decision.get('substantive_reply') is True
            and run.input_snapshot.get('event') == 'customer_message' and not value.get('opening_started')):
        # A direct answer to a concrete question is already an opening. Do not
        # prepend the generic route-discovery question to it on free-form entry.
        value['opening_started'] = True
    if (not value.get('opening_started') and not decision['start_introduction']
            and not value.get('await_customer') and not value.get('opt_out')
            and (not route or not intake) and row.memory.get('reception_status') != 'abusive'):
        parts = opening_parts(db, row, bundle, text_only=bool(intake)) + parts
        value.update(opening_started=True, opening_media_pending=bool(intake) and markets.has_copy(bundle, locale))
    value['pending_event'] = None
    intake_answered = value.pop('intake_answered', False)
    # The pilot also cancels a draft when the customer interrupts. Preserve
    # the questions it was answering until the plan actually finishes.
    if ((row.environment == 'playground' or row.environment == 'live' and LIVE_ENGINE == 'pilot3')
            and parts and value.get('buffered_questions')
            and run.input_snapshot.get('event') in ('customer_message', 'introduction_completed')):
        value['answering_questions'] = list(value.get('buffered_questions', []))
    if ali_flow == 'resume' or not (decision['start_introduction'] and intake_answered):
        value['buffered_questions'] = []
    value['next_check_at'] = None
    from app.reception_v3.lead_priority import defer_until_next_day
    if not parts and defer_until_next_day(value, run.input_snapshot, decision, row.virtual_now):
        save(row, value)
        row.due_at = None
        return
    step = value.get('silence_step', 0) + (1 if run.input_snapshot.get('event') == 'silence_due' else 0)
    value['silence_step'] = step
    intervals = followup_intervals(value, bundle['silence'])
    configured_delay = 1440 if bundle['silence'].get('daily_at') else (intervals[step] if step < len(intervals) else None)
    stopped = (value.get('opt_out') or value.get('await_customer') or value.get('handoff')
               or value.get('lead_assist') or not bundle['silence']['enabled']
               or row.memory.get('reception_status') == 'abusive')
    appointment = decision['next_check_minutes'] if run.input_snapshot.get('event') == 'customer_message' else None
    from app.reception_v3.route_followup import apply as apply_checkpoint
    checkpoint_delay = apply_checkpoint(value, decision, bundle, route, row.memory)
    if post_quote_review:
        post_quote.consume(value)
        value.pop('route_checkpoint', None)
        checkpoint_delay = None
    if alternative_review:
        alternative_followup.consume(value)
        value.pop('route_checkpoint', None)
        checkpoint_delay = None
    if checkpoint_delay:
        appointment = checkpoint_delay
    if decision.get('stop_followup') and (bundle.get('market') or checkpoint_delay or route_policy.get('followup_policy') or
            (route_policy.get('large_party') or {}).get('followup_policy')):
        stopped = True
    if run.input_snapshot.get('event') == 'customer_message':
        value['interaction_policy'] = deepcopy(bundle.get('interaction_followup', {}))
        incoming = [m for m in row.messages if m.get('direction') == 'incoming']
        if (incoming and parts and not stopped and not decision['start_introduction']
                and decision.get('substantive_reply') is not False):
            value['interaction_round'] = incoming[-1]['id']
        else:
            value.pop('interaction_round', None)
        value['interaction_appointment'] = bool(decision.get('next_check_minutes'))
    value['appointment_pending'] = bool(appointment and not stopped)
    value['next_check_minutes'] = None if stopped else (appointment or configured_delay)
    value['last_reason'] = decision['reason']
    kind = 'introduction' if decision['start_introduction'] else 'reply'
    if decision['start_introduction']:
        value['introduction_route'] = route
        value.update(intake_status='done', intake_deadline=None)
        if not value.get('opening_started'):
            opening = opening_parts(db, row, bundle)
            if route_policy.get('opening_text_in_introduction'):
                opening = [p for p in opening if p['content_type'] != 'text']
            parts = opening + parts
            value['opening_started'] = True
        elif value.pop('opening_media_pending', False):
            parts = [p for p in opening_parts(db, row, bundle) if p['content_type'] != 'text'] + parts
    interval = bundle['routes'].get(route, {}).get('interval_seconds', bundle['reply']['opening_interval_seconds'])
    interval = _reply_interval(row, run.input_snapshot.get('event'), kind, parts, interval)
    reserve_quoted_offers(db, row, bundle, parts)
    append_plan(row, value, parts, kind, interval, run.id)
    if run.input_snapshot.get('event') == 'silence_due':
        initial = bundle['silence'].get('initial_checkpoints_minutes')
        first_hour = (initial is not None and not value.get('followup_customer_replied') and step <= len(initial)
                      and not post_quote_review and not alternative_review)
        row.messages = [{**m, 'proactive': True, 'first_hour_followup': first_hour,
                         'followup_topic': decision.get('followup_topic', '')} if m.get('run_id') == run.id else m for m in row.messages]
    if not parts and value['next_check_minutes']:
        if appointment:
            value['next_check_at'] = later(row.virtual_now, appointment * 60)
        else:
            schedule_followup(value, bundle, row.virtual_now, reset=run.input_snapshot.get('event') != 'silence_due')
    value['followup_intervals'] = intervals
    value['followup_settings'] = deepcopy(bundle['silence'])
    undecided_followup.enforce(row, value, bundle['silence'])
    if quote_deferred and value.get('delivery_kind') == 'reply':
        _defer_quote(db, row, value, run, replied=True, checks=decision.get('pending_checks'))
    save(row, value)
    row.due_at = None


def complete_delivery(row, target, status):
    value = state(row)
    part = next(m for m in row.messages if m.get('id') == target)
    if part.get('proactive') and not part.get('interaction_touch') and status in ('simulated_delivered', 'submitted', 'sent', 'delivered', 'read'):
        value['daily_last_touch_at'] = row.virtual_now
    row.messages = [{**m, 'status': status, 'created_at': row.virtual_now,
                     'confirmed_at': row.virtual_now} if m.get('id') == target else m for m in row.messages]
    if part.get('plan_id') != value.get('delivery_plan_id'):
        return
    if part.get('interaction_touch'):
        value.update(delivery_kind=None, delivery_due_at=None)
        save(row, value)
        return
    if any(m.get('status') == 'draft' for m in row.messages):
        value['delivery_due_at'] = later(row.virtual_now, part.get('interval_seconds_after', value['delivery_interval']))
    else:
        kind = value.pop('delivery_kind', None)
        value['delivery_due_at'] = None
        if kind in ('reply', 'introduction', 'company_inquiry') and not part.get('proactive'):
            value.pop('answering_questions', None)
        if kind == 'introduction' and part.get('ali_quoted_tail') and not value.get('buffered_questions'):
            ali_introduction.mark_completed(value)
            kind = 'reply'
        if kind == 'company_inquiry' and value.get('company_handoff_pending'):
            value['pending_event'] = 'company_handoff_after_delivery'
            row.due_at = utcnow()
        elif kind == 'large_party' and value.get('handoff_after_plan'):
            if not value.get('pending_event'):
                value['pending_event'] = 'handoff_after_delivery'
            row.due_at = utcnow()
        elif kind == 'introduction':
            value['completed_introductions'] = list(dict.fromkeys([
                *value.get('completed_introductions', []), value.get('introduction_route')]))
            value['pending_event'] = 'introduction_completed'
            row.due_at = utcnow()
        elif kind == 'intake' and value.get('intake_status') == 'sending':
            value.update(intake_status='waiting', intake_deadline=later(row.virtual_now, value['intake_wait_seconds']))
        elif kind != 'opening' and value.get('next_check_minutes'):
            if value.get('appointment_pending'):
                value['next_check_at'] = later(row.virtual_now, value['next_check_minutes'] * 60)
            else:
                schedule_followup(value, {'silence': value.get('followup_settings', {'intervals_minutes': value.get('followup_intervals', [])})},
                                  row.virtual_now, reset=not part.get('proactive'))
    if not part.get('interaction_touch'):
        undecided_followup.enforce(row, value, value.get('followup_settings', {}))
    if not any(m.get('status') == 'draft' for m in row.messages) and value.get('next_check_minutes') and not part.get('interaction_touch'):
        quote_time = ali_introduction.quote_time(value, part, row.messages, row.virtual_now, later)
        post_quote.arm(value, row.memory or {}, row.messages, part.get('plan_id'), quote_time)
        alternative_followup.arm(value, row.memory or {}, row.messages, part.get('plan_id'), row.virtual_now)
        if value.get('alternative_pending') and not alternative_followup.eligible(value,row.memory or {},row.messages):
            alternative_followup.consume(value)
        alternative_followup.schedule(value)
    if not part.get('interaction_touch'):
        # Pending delivery records may predate interaction scheduling.
        if value.get('interaction_policy', {}).get('enabled'):
            interaction_followup.arm(value, row.memory or {}, row.messages, row.virtual_now)
        else:
            interaction_followup.cancel(value)
    save(row, value)


def skip_quiet_delivery(row, part):
    """Recheck the clock after model/queue latency, before any channel submission."""
    value = state(row)
    silence = value.get('followup_settings', {})
    if (not part.get('proactive') or part.get('first_hour_followup')
            or (silence.get('initial_checkpoints_minutes') is None and not silence.get('daily_at'))
            or active_followup_time(row.virtual_now, silence)):
        return False
    row.messages = [{**m, 'status': 'cancelled'} if m.get('plan_id') == part.get('plan_id') and m.get('status') == 'draft' else m for m in row.messages]
    value.update(delivery_kind=None, delivery_due_at=None, pending_event=None, followup_skip_reason='quiet_hours_before_delivery')
    if not part.get('interaction_touch'):
        schedule_followup(value, {'silence': silence}, row.virtual_now)
    save(row, value)
    return True


def skip_undecided_delivery(row, part, silence):
    if not part.get('proactive') or part.get('interaction_touch'):
        return False
    value = state(row)
    revoked = bool(part.get('followup_topic')) and not silence.get('undecided_followup', {}).get('enabled')
    if not revoked and not undecided_followup.enforce(row, value, silence, exclude_plan=part.get('plan_id')):
        return False
    if revoked:
        value.update(next_check_at=None, next_check_minutes=None, followup_skip_reason='undecided_followup_disabled')
    row.messages = [{**m, 'status': 'cancelled'} if m.get('plan_id') == part.get('plan_id')
                    and m.get('status') == 'draft' else m for m in row.messages]
    value.update(delivery_kind=None, delivery_due_at=None, pending_event=None)
    save(row, value)
    row.due_at = None
    return True


def skip_revoked_contact(db, row, part):
    """Recheck revocable permissions just before queued messages go out."""
    if part.get('kora_series') and ali_campaign.revoked(db, row, part, markets.compile_for_session(db, row, compile_skills)):
        value = state(row)
        ali_campaign.cancel_revoked(row, part, value)
        save(row, value)
        return True
    if part.get('recovered_for_route') and material_recovery.skip_revoked(db, row, part):
        return True
    if not part.get('contact_invitation'):
        return False
    bundle = markets.compile_for_session(db, row, compile_skills)
    config = bundle.get('lead_capture', {})
    profile = row.memory or {}
    if (can_invite(config, state(row), profile)
            and (bundle.get('market') or not third_party_invitation(part))
            and (not profile.get('calls_declined') or part.get('calls_declined') and not phone_invitation(part))
            and not preview_invitation_error(bundle, part, profile.get('contact_preference'))
            and (not part.get('contact_channels') or part['contact_channels'] == config.get('channels', []))
            and (not part.get('post_quote_contact_invitation') or config.get('post_quote_invitation_minutes'))
            and (not part.get('next_day_contact_invitation') or config.get('next_day_invitation_enabled'))):
        return False
    row.messages = [{**m, 'status': 'cancelled', 'cancel_reason':'contact_permission_revoked'}
                    if m.get('id') == part['id'] else m for m in row.messages]
    value = state(row)
    value['last_reason'] = 'contact_invitation_permission_changed'
    if not any(m.get('status') == 'draft' for m in row.messages):
        if value.get('delivery_kind') == 'large_party' and value.get('handoff_after_plan'):
            value['pending_event'] = 'handoff_after_delivery'
            row.due_at = utcnow()
        value.update(delivery_kind=None, delivery_due_at=None)
        if value.get('next_check_minutes'):
            schedule_followup(value, bundle, row.virtual_now)
    save(row, value)
    return True


QUOTE_BINDINGS = ('party_quote', 'seasonal_quotes', 'air_budget', 'reference_fare', 'quote_review', 'rail_source', 'room_source')


def _unbound_supplement(part):
    """An old free-text amount without its proof is not a fresh quote."""
    from app.reception_v3.room_terms import requires_source
    return (not part.get('quote_template') and not any(k in part for k in QUOTE_BINDINGS)
            and requires_source(part.get('content')))


def stale_quote_marker(db, row, part, current, now):
    """Read-only comparison shared by the queue and the operator's frozen draft."""
    from app.reception_v3.party_quotes import seasonal_applicable, seasonal_context, still_applicable
    selected, profile = row.controls.get('route_variant', ''), row.memory or {}
    marker = part.get('party_quote')
    if isinstance(marker, dict) and ('shared_card' in marker or 'pair' in marker):
        from app.reception_v3 import au_fare_card
        if (part.get('quote_template') and part.get('content_type') == 'text' and part.get('content')
                and not any(k in part for k in QUOTE_BINDINGS if k != 'party_quote')
                and not {'quote_offer', 'quote_scenario', 'checked_alternative', 'air_context'}.intersection(part)
                and au_fare_card.current(marker, current, selected, profile, now, content=part['content'])):
            return None
        return 'party_quote', marker
    if 'room_source' in part:
        from app.reception_v3 import room_terms
        marker = part['room_source']
        if not room_terms.current(marker, part.get('content'), selected, profile, current, now):
            return 'room_source', marker
        if not any(k != 'room_source' and k in part for k in QUOTE_BINDINGS):
            return None
    elif _unbound_supplement(part):
        return 'room_source', None
    if 'rail_source' in part:
        from app.reception_v3 import transport_reply
        rail, knowledge = part['rail_source'], None
        if isinstance(rail, dict) and rail.get('assistance') and db is not None:
            facts, version = active_web_facts(db, tenant_for_session(db, row),
                                              '\n'.join(m.get('content') or '' for m in row.messages
                                                        if m.get('direction') == 'incoming' and not m.get('private')),
                                              environment=row.environment, candidate_pool=True)
            knowledge = dict(facts=facts, version=version)
        discussing = isinstance(rail, dict) and rail.get('discussion') is True
        route = profile.get('discussion_route', '') if discussing else selected
        if (isinstance(rail, dict) and rail.get('selected') == selected
                and transport_reply.current(rail, part.get('content'), route, current, knowledge,
                                            messages=row.messages)):
            return None
        return 'rail_source', rail
    if part.get('quote_review'):
        from app.reception_v3.quote_review import delivery_profile
        profile = delivery_profile(db, row, part)
    key = 'seasonal_quotes' if 'seasonal_quotes' in part else 'party_quote'
    marker = part.get(key)
    air = part.get('air_budget')
    if 'air_context' in part:
        if part['air_context'] != {'selected': selected, 'discussion': (profile or {}).get('discussion_route', '')}:
            return 'air_budget', air
        if db is not None and row.environment == 'live':
            facts, _ = active_web_facts(db, tenant_for_session(db, row),
                                        '\n'.join(m.get('content') or '' for m in row.messages
                                                  if m.get('direction') == 'incoming' and not m.get('private')),
                                        environment=row.environment, candidate_pool=True)
            if not trip_budget.table_current(current, facts):
                return 'air_budget', air
    if 'air_budget' in part and not trip_budget.current_source(
            current, air, active_route=selected or (profile or {}).get('discussion_route', '')):
        # Only the estimate depends on the service price table. A stale
        # airfare does not invalidate the underlying tour price or other text.
        key, marker = 'air_budget', air
    elif 'reference_fare' in part:
        from app.reception_v3.party_quotes import reference_valid
        key, marker = 'reference_fare', part.get('reference_fare')
        if profile is not None and reference_valid(marker, current, selected, now, profile):
            return None
    elif 'air_budget' in part and key not in part and not part.get('quote_review'):
        return None
    elif profile is not None and key == 'seasonal_quotes':
        scope = part.get('seasonal_context')
        from app.reception_v3.scheduled_departures import fare_issue
        if (isinstance(scope, dict) and seasonal_applicable(marker, current, now, profile)
                and not fare_issue(current, marker[0]['route'], marker, {'messages': row.messages})
                and scope == seasonal_context(selected, profile, marker[0]['route'], scope.get('comparison'))):
            return None
    elif profile is not None and still_applicable(marker, current, selected, profile, now=now):
        return None
    return key, marker


def reviewed_fares(db, row, parts):
    """Re-price at inspection time without changing the stopped session or the plan."""
    priced = [p for p in parts if any(k in p for k in QUOTE_BINDINGS) or _unbound_supplement(p)]
    if not priced:
        return parts
    now = utcnow()
    current = personalize_quotes(db, row, markets.compile_for_session(db, row, compile_skills), as_of=now)
    stale = [p for p in priced if p.get('quote_review') or stale_quote_marker(db, row, p, current, now)]
    return [p for p in parts if p not in stale]


def _dependent_draft(message, part, key, marker):
    """An absent message id is never a shared identity or a source binding."""
    plan = part.get('plan_id')
    if message.get('status') != 'draft' or message.get('plan_id') != plan:
        return False
    if message is part or (part.get('id') and message.get('id') == part['id']):
        return True
    review = part.get('quote_review')
    return bool(plan and ((marker and message.get(key) == marker)
                          or (review and message.get('quote_review') == review)))


def skip_stale_party_quote(db, row, part):
    """Hold during a new customer turn. Cancel stale prices without cancelling other answers."""
    if part.get('advisor_check_notice'):
        from sqlalchemy.orm import object_session
        from app.reception_v3.quote_review import outstanding

        value = state(row)
        if value.get('pending_event') == 'customer_message':
            return True
        db = db or object_session(row)
        pending = outstanding(db, row) if db is not None else []
        active = {(x['kind'], x['message_id']) for x in pending}
        sources = part.get('advisor_sources')
        if not sources or not active or not all((x['kind'], x['message_id']) in active for x in sources):
            row.messages = [{**m, 'status': 'cancelled', 'cancel_reason': 'advisor_check_changed'}
                            if _dependent_draft(m, part, 'advisor_sources', sources) else m for m in row.messages]
            if not any(m.get('status') == 'draft' for m in row.messages):
                value.update(delivery_kind=None, delivery_due_at=None)
                value.pop('answering_questions', None)
            save(row, value)
            return True
    if not any(k in part for k in QUOTE_BINDINGS) and not _unbound_supplement(part):
        return False
    value = state(row)
    if value.get('pending_event') == 'customer_message':
        return True
    if db is None:
        # The background playground delivery worker advances a bound row directly.
        from sqlalchemy.orm import object_session
        db = object_session(row)
    current = personalize_quotes(db, row, markets.compile_for_session(db, row, compile_skills))
    invalid = stale_quote_marker(db, row, part, current, row.virtual_now)
    if invalid is None:
        return False
    key, marker = invalid
    # All dependent parts carry the same marker. Keep unrelated replies.
    reason = f'{key}_changed' if key in ('rail_source', 'room_source') else 'party_quote_changed'
    row.messages = [{**m, 'status': 'cancelled', 'cancel_reason': reason}
                    if _dependent_draft(m, part, key, marker) else m for m in row.messages]
    value['last_reason'] = reason
    if not any(m.get('status') == 'draft' for m in row.messages):
        value.update(delivery_kind=None, delivery_due_at=None)
    save(row, value)
    return True


def clock_at(row, now):
    baseline = row.controls.get('simulation', {}).get('last_wall_at', now)
    return later(row.virtual_now, max(0, (date(now) - date(baseline)).total_seconds()))


def set_clock(row, stamp, *, wall_at=None):
    """Reset both anchors so the next tick never adds a previous idle gap again."""
    row.virtual_now = stamp
    simulation = {**row.controls.get('simulation', {}), 'last_wall_at': wall_at or stamp}
    row.controls = {**row.controls, 'simulation': simulation}


def _tick_clock(row, wall_now):
    simulation = row.controls.get('simulation', {})
    if simulation.get('status') != 'running':
        return False
    now = wall_now or utcnow()
    set_clock(row, clock_at(row, now), wall_at=now)
    if simulation.get('end_virtual_at') and date(row.virtual_now) >= date(simulation['end_virtual_at']):
        control(row, 'stop')
    return True


def advance(row, wall_now=None, *, deliver=True, db=None):
    """Advance wall clock; deliver at most one message, never burst after a stall."""
    if not _tick_clock(row, wall_now):
        return False
    if row.controls['simulation']['status'] != 'running':
        return True
    value = state(row)
    drafts = [m for m in row.messages if m.get('status') == 'draft']
    if drafts:
        if value.get('departure_review_pending') or value.get('route_review_pending'):
            save(row, value)
            return True
        if not deliver:
            save(row, value)
            return True
        if date(value['delivery_due_at']) > date(row.virtual_now):
            return True
        if drafts[0].get('proactive'):
            # Evaluation may start within the window and finish too late. Check
            # again for every part, including delayed photo captions.
            latest = next((m.get('created_at') for m in reversed(row.messages)
                           if m.get('direction') == 'incoming' and not m.get('private') and m.get('created_at')), None)
            expired = latest and not within_window(latest, row.virtual_now)
            if expired or value.get('opt_out') or value.get('await_customer') or value.get('handoff') or row.controls.get('human'):
                reason = ('outside_channel_window' if expired else
                          'await_customer' if value.get('await_customer') else
                          'customer_opt_out' if value.get('opt_out') else 'human_handoff')
                row.messages = [{**m, 'status': 'cancelled', 'cancel_reason': reason}
                                if m.get('status') == 'draft' and m.get('proactive') else m for m in row.messages]
                value.update(delivery_kind=None, delivery_due_at=None, next_check_at=None,
                             next_check_minutes=None, followup_skip_reason=reason)
                interaction_followup.cancel(value)
                save(row, value)
                return True
        if any(drafts[0].get(k) for k in ('contact_invitation', 'recovered_for_route', 'kora_series')):
            if value.get('pending_event') == 'customer_message':
                return True
            if db is None:
                from sqlalchemy.orm import object_session
                db = object_session(row)
            if skip_revoked_contact(db, row, drafts[0]):
                return True
        if skip_stale_party_quote(db, row, drafts[0]):
            return True
        if skip_undecided_delivery(row, drafts[0], value.get('followup_settings', {})) or skip_quiet_delivery(row, drafts[0]):
            return True
        target = drafts[0]['id']
        complete_delivery(row, target, 'simulated_delivered')
        value = state(row)
    elif value.get('intake_deadline') and date(value['intake_deadline']) <= date(row.virtual_now):
        value.update(intake_status='done', intake_deadline=None, pending_event='intake_due')
        row.due_at = utcnow()
    elif not value.get('pending_event') and interaction_followup.due(value, row.virtual_now):
        if interaction_followup.eligible(value, row.memory or {}):
            value['pending_event'] = 'interaction_due'
            row.due_at = utcnow()
        else:
            interaction_followup.cancel(value)
    elif value.get('next_check_at') and date(value['next_check_at']) <= date(row.virtual_now):
        value['next_check_at'] = None
        if not value.get('opt_out') and not value.get('await_customer') and not value.get('handoff') and not value.get('lead_assist'):
            value['pending_event'] = 'silence_due'
            row.due_at = utcnow()
    save(row, value)
    return True


def _playground_handoff(row, *, taking_over=False):
    if row.environment != 'playground' or row.mode != 'journey' or row.engine_version != 'v3':
        raise ValueError('playground_journey_required')
    value = state(row)
    if taking_over:
        if value.get('handoff') or row.controls.get('human'):
            raise ValueError('journey_human_owned')
        if row.controls.get('simulation', {}).get('status') not in ('running', 'paused'):
            raise ValueError('journey_not_running')
    elif not (value.get('handoff') and row.controls.get('human')):
        raise ValueError('journey_not_handed_off')
    return value


def take_over(row):
    """Claim a simulated journey and supersede in-flight model and delivery work."""
    value = _playground_handoff(row, taking_over=True)
    value.update(handoff=True, handoff_type='operator', handoff_reason='顾问主动接管演练')
    row.controls = {**row.controls, 'human': True}
    save(row, value)
    control(row, 'stop')


def record_current_channel_only(row, message_id):
    """An advisor may record a customer's channel preference without closing a question."""
    _playground_handoff(row)
    source = consultation.source(row.messages, message_id, 'incoming')
    if not source:
        raise ValueError('invalid_contact_evidence')
    if source.get('advisor_contact_preference') == 'current_channel_only':
        return
    row.messages = [{**m, 'advisor_contact_preference': 'current_channel_only'} if m is source else m
                    for m in row.messages]
    row.memory = {**(row.memory or {}), 'contact_capture_declined': True,
                  'contact_preference': 'current_channel_only'}


def advisor_reply(row, content, client_key, *, answered_ids=()):
    """Record one public simulated message. Only the advisor chooses which requests it resolves."""
    value = _playground_handoff(row)
    if not content.strip():
        raise ValueError('text_required')
    answered = list(answered_ids)
    previous = next((m for m in row.messages if m.get('id') == client_key or m.get('client_key') == client_key), None)
    if previous:
        if (previous.get('attribution') == 'human' and previous.get('content') == content
                and previous.get('answered_ids') == answered):
            return
        raise ValueError('client_key_conflict')
    pending = [m['id'] for m in pending_questions(row)]
    if not set(answered).issubset(pending) or len(set(answered)) != len(answered):
        raise ValueError('invalid_answered_ids')
    row.messages = [*row.messages, {
        'id': client_key, 'client_key': client_key, 'direction': 'outgoing', 'attribution': 'human',
        'status': 'simulated_delivered', 'v3_kind': 'advisor', 'content_type': 'text', 'content': content,
        'created_at': row.virtual_now, 'confirmed_at': row.virtual_now, 'answered_ids': answered,
        'timeline_sequence': len(row.messages) + 1,
    }]
    value['buffered_questions'] = [key for key in pending if key not in answered]
    value.pop('answering_questions', None)
    save(row, value)


def return_to_ai(row):
    """Return a simulated journey without replaying the opening or a pre-handoff timer."""
    from app.reception_v3.lead_assist import remember_contact
    value = _playground_handoff(row)
    if value.get('opt_out'):
        raise ValueError('journey_opted_out')
    pending = pending_questions(row)
    if pending and not within_window(pending[-1].get('created_at'), row.virtual_now):
        raise ValueError('journey_reply_window_expired')
    control(row, 'stop')
    value = state(row)
    for key in ('handoff_reason', 'handoff_type', 'failed_event', 'last_error', 'retry_at', 'attempts', 'retry_truncated', 'retry_deadline',
                'departure_review_pending', 'route_review_pending', 'answering_questions', 'followup_return',
                'route_checkpoint', 'followup_anchor', 'followup_until', 'followup_skip_reason',
                'interaction_round', 'interaction_appointment', 'delivery_plan_id', 'model_not_before'):
        value.pop(key, None)
    remember_contact(value, row.memory or {})
    value.update(handoff=False, lead_assist=False, opening_started=True, opening_media_pending=False,
                 intake_status='done', intake_answered=False, appointment_pending=False, silence_step=0,
                 last_reason='operator_ai_return', operator_resume_at=row.virtual_now,
                 operator_resume_history_ids=resume_history_ids(row),
                 buffered_questions=[m['id'] for m in pending],
                 pending_event='customer_message' if pending else None)
    row.controls = {**row.controls, 'human': False}
    row.controls.pop('v3_lease', None)
    save(row, value)
    control(row, 'resume')
    row.due_at = utcnow() if pending else None


def control(row, action):
    if (action != 'stop' and row.environment == 'playground'
            and (row.controls.get('human') or state(row).get('handoff'))):
        raise ValueError('journey_human_owned')
    simulation = deepcopy(row.controls.get('simulation', {}))
    simulation['status'] = {'pause': 'paused', 'resume': 'running', 'stop': 'stopped'}[action]
    simulation['last_wall_at'] = utcnow()
    row.controls = {**row.controls, 'simulation': simulation}
    if action == 'stop':
        row.generation += 1
        row.due_at = None
        row.messages = [{**m, 'status': 'cancelled'} if m.get('status') == 'draft' else m for m in row.messages]
        value = state(row)
        value.pop('handoff_after_plan', None)
        value.pop('company_handoff_pending', None)
        value.pop('post_quote_pending', None)
        value.pop('alternative_pending', None)
        interaction_followup.cancel(value)
        if row.environment == 'playground' and value.get('handoff'):
            value.update(next_check_minutes=None, appointment_pending=False,
                         buffered_questions=[m['id'] for m in pending_questions(row)])
            value.pop('answering_questions', None)
        elif row.environment == 'live' and getattr(row, 'engine_version', LIVE_ENGINE) == 'pilot3':
            # An advisor or operator now owns continuity. Do not carry a
            # cancelled answer into a later return to AI.
            value.pop('answering_questions', None)
        value.update(pending_event=None, delivery_kind=None, delivery_due_at=None, next_check_at=None, intake_deadline=None)
        save(row, value)


def advance_next(row):
    value = state(row)
    if value.get('pending_event') or any(m.get('status') == 'draft' for m in row.messages):
        raise ValueError('journey_busy')
    targets = [t for t in (value.get('intake_deadline'), value.get('next_check_at'),
               (value.get('interaction_pending') or {}).get('due_at')) if t]
    target = min(targets, key=date) if targets else None
    if not target:
        raise ValueError('journey_next_touch_missing')
    row.virtual_now = target
    advance(row)


def _cancel_party_plan(row, value):
    """A pending group presentation is not an advisor claim."""
    from app.reception_v3.large_party import cancel_pending

    value.pop('large_party_intake', None)
    if value.get('handoff_after_plan'):
        cancel_pending(row, value)
        value.pop('delivery_plan_id', None)
        value.pop('introduction_route', None)


def _keep_quote_evidence(row, value, context, evidence):
    """Keep only restrictions and verified headcounts, never a rejected sales action."""
    if not evidence:
        return
    if evidence.get('opt_out') is True:
        value['opt_out'] = True
    profile = evidence.get('profile') or {}
    memory = dict(row.memory or {})
    for key in ('calls_declined', 'contact_capture_declined'):
        if profile.get(key) is True:
            memory[key] = True
    if profile.get('contact_preference') == 'current_channel_only':
        memory['contact_preference'] = 'current_channel_only'
    elif memory.get('calls_declined') and memory.get('contact_preference') == '电话':
        memory.pop('contact_preference')
    party = evidence.get('party_evidence') or {}
    pending = {m.get('id') for m in context.get('buffered_questions', [])}
    if party.get('kind') == 'actual' and party.get('message_id') in pending:
        sizes = {k: profile[k] for k in consultation.PARTY_FIELDS if profile.get(k) is not None}
        decision = {'profile': sizes, 'party_evidence': party}
        latest = {**context, 'messages': row.messages, 'profile': memory}
        if sizes and not consultation.validation_error(decision, latest):
            for key in consultation.PARTY_FIELDS:
                memory.pop(key, None)
            memory.update(sizes)
            memory.update(consultation.memory_updates(decision, row.messages, memory))
    row.memory = memory


def _hold_contact_conflict(db, row, value, run, context, cause):
    """No safe text survived. Save restrictions and keep an explicit unanswered task."""
    from app.reception_v3 import quote_review

    evidence = getattr(cause, 'contact_customer_state', None)
    if not (isinstance(cause, RepeatedDecisionConflict) and str(cause) == 'restricted_contact_reply'
            and evidence and not value.get('handoff') and not row.controls.get('human')
            and not value.get('company_handoff_pending')):
        return False
    _keep_quote_evidence(row, value, context, evidence)
    if not quote_review.unanswered(db, row, run, context):
        # Never leave a customer waiting without an identifiable owner or task.
        return False
    _hold_sales(row, value, 'contact_conflict_pending', replied=False)
    value['has_advisor_checks'] = True
    run.trace = {**run.trace, 'execution_reason': 'contact_conflict_pending'}
    return True


def _pending_price_notice(row, value, run, context, cause):
    """Acknowledge an unresolved customer price, without consuming the original question."""
    locale = getattr(cause, 'quote_locale', None)
    notice = price_notice(locale, getattr(cause, 'quote_component', 'tour'))
    if (not notice or not context.get('buffered_questions') or value.get('opt_out')
            or value.get('await_customer') or row.controls.get('human') or value.get('handoff')
            or value.get('company_handoff_pending') or not pending_questions(row)):
        return
    from app.reception_v3.decision_recovery import price_guidance
    advice = getattr(cause, 'quote_advice', None)
    if guidance := price_guidance(advice, locale, pending_questions(row), context):
        notice = guidance + '\n' + notice
        run.trace = {**run.trace, 'pending_comparison': advice[0]}
    # Nothing from the failed output is used as customer copy. The normal queue
    # rechecks ownership and generation, and records actual delivery separately.
    append_plan(row, value, [dict(content=notice, content_type='text', quote_pending=True)],
                'price_notice', 1, run.id)
    run.trace = {**run.trace, 'price_notice_queued': True}


def _defer_quote(db, row, value, run, *, replied, checks=None):
    """Stop this price attempt, not the conversation. Never resume a stale plan."""
    from app.reception_v3.quote_review import register, save_checks
    run.trace = {**run.trace, 'quote_outcome': 'independent_reply' if replied else 'pending'}
    register(db, row, run)
    if checks:
        save_checks(db, row, run, checks, value)
    _hold_sales(row, value, 'quote_pending', replied=replied)


def _hold_sales(row, value, reason, *, replied):
    """Keep the owner's status while preventing an unverified sale or reminder."""
    interaction_followup.cancel(value)
    for key in ('appointment_pending', 'route_checkpoint', 'post_quote_pending', 'alternative_pending',
                'interaction_round', 'interaction_appointment'):
        value.pop(key, None)
    value.update(next_check_at=None, next_check_minutes=None, pending_event=None, intake_deadline=None)
    row.due_at = None
    if not replied:
        # Keep the customer's unanswered requests in view.
        _cancel_party_plan(row, value)
        row.messages = [{**m, 'status': 'cancelled', 'cancel_reason': reason}
                        if m.get('status') == 'draft' else m for m in row.messages]
        value.update(delivery_kind=None, delivery_due_at=None, last_reason=reason)
        for key in ('retry_at', 'retry_deadline', 'attempts', 'retry_truncated', 'route_review_pending',
                    'departure_review_pending'):
            value.pop(key, None)


def tick(db, *, session_id=None, wall_now=None, advance_clock=True, environment='playground', model_only=False):
    engine = LIVE_ENGINE if environment == 'live' else 'v3'
    query = select(AutomationSession).where(AutomationSession.engine_version == engine, AutomationSession.environment == environment)
    if session_id is not None:
        query = query.where(AutomationSession.id == session_id)
    rows = db.scalars(query.order_by(AutomationSession.id)).all()
    if engine == 'pilot3':
        from app.pilot import valid
        ready = []
        for row in rows:
            if not valid(db, row, RUN_RELEASE):
                continue
            value = state(row)
            # A second message may have extended the merge window after scheduling.
            # Leave that generation's clock and revision alone until it is due.
            if (model_only and value.get('pending_event') == 'customer_message' and shared_au_automatic(row)
                    and value.get('model_not_before') and date(value['model_not_before']) > date(wall_now or utcnow())):
                continue
            if value.get('pending_event') in ('silence_due', 'interaction_due', 'intake_due'):
                save(row, value)
            ready.append(row)
        rows = ready
    if advance_clock:
        for row in rows:
            if model_only:
                # Recheck time after queueing without consuming a timer, draft,
                # or incoming event that belongs to the delivery worker.
                if state(row).get('pending_event'):
                    _tick_clock(row, wall_now)
            else:
                advance(row, wall_now, db=db)
    db.commit()
    for row in rows:
        value = state(row)
        event = value.get('pending_event')
        if not event or row.controls.get('simulation', {}).get('status') != 'running':
            continue
        if value.get('await_customer') and event in ('silence_due', 'interaction_due', 'intake_due', 'introduction_completed'):
            value.update(pending_event=None, next_check_at=None, next_check_minutes=None, intake_deadline=None)
            interaction_followup.cancel(value)
            save(row, value)
            row.due_at = None
            db.commit()
            continue
        if environment == 'live':
            from app.models import ConversationState
            from app.reception_v3.live import permitted
            from app.reception_v3.human_followup import activate_due
            if engine == 'pilot3':
                from app.pilot import reconcile_ig
                if reconcile_ig(db, db.get(ConversationState, row.conversation_state_id), row):
                    db.commit()
                    continue
            if pause_unavailable_market(db, row, value):
                db.commit()
                continue
            if row.controls.get('human_followup',{}).get('enabled'):
                activate_due(db,db.get(ConversationState,row.conversation_state_id),row)
                db.commit()
            purpose = 'followup' if row.controls.get('human_followup',{}).get('enabled') else 'reply'
            if not permitted(db,db.get(ConversationState,row.conversation_state_id),purpose=purpose):
                continue
        if value.get('failed_event') or (value.get('retry_at') and date(value['retry_at']) > date(utcnow())):
            continue
        from app.reception_v3.company_inquiry import finish as finish_company_inquiry
        if finish_company_inquiry(db, row):
            db.commit()
            continue
        if value.get('company_handoff_pending'):
            # Wait for the existing send/receipt path; do not generate a second answer.
            continue
        if event == 'handoff_after_delivery':
            from app.reception_v3.large_party import finish
            finish(db, row)
            db.commit()
            continue
        # Opening is sent once, verbatim, before asking the model to continue.
        if value.get('delivery_kind') == 'opening':
            continue
        active = db.scalar(select(AutomationRun).where(AutomationRun.session_id == row.id, AutomationRun.status == 'processing'))
        if active and active.lease_until and date(active.lease_until) > date(utcnow()):
            continue
        if active:
            active.status, active.error_code = 'cancelled', 'lease_expired'
        bundle = personalize_quotes(db, row, markets.compile_for_session(db, row, compile_skills))
        if event == 'interaction_due':
            policy = bundle.get('interaction_followup', {})
            pending = value.get('interaction_pending') or {}
            allowed_inbox = environment != 'live' or db.get(ConversationState, row.conversation_state_id).inbox.chatwoot_inbox_id in policy.get('inbox_ids', [])
            incoming = [m for m in row.messages if m.get('direction') == 'incoming' and m.get('created_at')]
            current_round = incoming[-1].get('id') if incoming else None
            channel_open = True
            if environment == 'live':
                conversation = db.get(ConversationState, row.conversation_state_id)
                from app.history_sync import message_timestamp
                last = conversation.last_customer_message_at
                channel_open = undecided_followup.meta_window_open(conversation.inbox.channel_type,
                    message_timestamp(last) if last else None, utcnow())
            valid = (policy.get('enabled') and allowed_inbox and pending.get('round_id') == current_round
                     and channel_open
                     and pending.get('revision') == policy.get('revision')
                     and interaction_followup.eligible(value, row.memory or {})
                     and incoming and date(row.virtual_now) < deadline(incoming[-1]['created_at'])
                     and bundle['silence']['enabled']
                     and (environment != 'live' or bundle['silence'].get('live_enabled'))
                     and active_followup_time(row.virtual_now, bundle['silence']))
            if not valid:
                interaction_followup.consume(value)
                value['pending_event'] = None
                value['followup_skip_reason'] = 'interaction_no_longer_eligible'
                save(row, value)
                row.due_at = None
                db.commit()
                continue
        if event == 'silence_due' and value.get('lead_assist'):
            value.update(pending_event=None, next_check_at=None, next_check_minutes=None)
            save(row, value)
            row.due_at = None
            db.commit()
            continue
        if event == 'silence_due':
            silence = bundle['silence']
            if value.get('alternative_pending') and not alternative_followup.eligible(value,row.memory or {},row.messages):
                alternative_followup.consume(value)
                value.update(pending_event=None,next_check_at=None,followup_skip_reason='alternative_no_longer_eligible')
                schedule_followup(value,bundle,row.virtual_now)
                save(row,value)
                row.due_at=None
                db.commit()
                continue
            if value.get('post_quote_pending') and (
                    not can_offer({'skills': bundle, 'route_variant': row.controls.get('route_variant',''),
                                   'state': value, 'profile': row.memory or {}, 'messages': row.messages})
                    or not bundle.get('lead_capture', {}).get('post_quote_invitation_minutes')
                    or not post_quote.eligible(value, row.memory or {}, row.messages)):
                post_quote.consume(value)
                value.update(pending_event=None, next_check_at=None, followup_skip_reason='post_quote_no_longer_eligible')
                schedule_followup(value, bundle, row.virtual_now)
                save(row, value)
                row.due_at = None
                db.commit()
                continue
            if undecided_followup.enforce(row, value, silence):
                value['pending_event'] = None
                row.due_at = None
                save(row, value)
                db.commit()
                continue
            if environment == 'live' and undecided_followup.policy(silence,
                    row.controls.get('route_variant', ''), row.controls, row.memory):
                conversation = db.get(ConversationState, row.conversation_state_id)
                from app.history_sync import message_timestamp
                last = conversation.last_customer_message_at
                if not undecided_followup.meta_window_open(conversation.inbox.channel_type,
                        message_timestamp(last) if last else None, utcnow()):
                    value.update(pending_event=None, next_check_at=None, next_check_minutes=None,
                                 followup_skip_reason='automated_channel_window_closed')
                    row.due_at = None
                    save(row, value)
                    db.commit()
                    continue
            if not silence.get('daily_at') and not value.get('appointment_pending') and value.get('followup_anchor'):
                customer = value.get('followup_last_customer_at') or value.get('followup_entry_at') or value['followup_anchor']
                value['followup_until'] = deadline(customer).isoformat()
            incoming_times = [date(m['created_at']) for m in row.messages
                              if m.get('direction') == 'incoming' and m.get('created_at')]
            customer_until = max(incoming_times) + FOLLOWUP_WINDOW if incoming_times else None
            if customer_until:
                value['followup_until'] = customer_until.isoformat()
            expired = (value.get('followup_until')
                       and date(row.virtual_now) >= date(value['followup_until']))
            if value.get('opt_out') or value.get('handoff') or expired or not silence['enabled'] or (environment == 'live' and not silence.get('live_enabled')):
                value.update(pending_event=None, next_check_at=None)
                value['followup_skip_reason'] = ('customer_opt_out' if value.get('opt_out') else
                    'human_handoff' if value.get('handoff') else 'outside_channel_window' if expired else
                    'silence_disabled' if not silence['enabled'] else 'live_silence_disabled')
                row.due_at = None
                save(row, value)
                db.commit()
                continue
            local = date(row.virtual_now).astimezone(ZoneInfo(silence.get('timezone') or 'Asia/Taipei'))
            initial = silence.get('initial_checkpoints_minutes')
            first_hour = (initial is not None and not value.get('followup_customer_replied')
                and value.get('silence_step', 0) < len(initial)
                and value.get('followup_entry_at')
                and date(row.virtual_now) <= date(value['followup_entry_at']) + timedelta(minutes=61)
                and not value.get('appointment_pending'))
            allowed = active_followup_time(row.virtual_now, silence) or first_hour
            today = {m.get('run_id') for m in row.messages if m.get('proactive') and not m.get('interaction_touch') and m.get('status') in ('simulated_delivered','submitted','sent','delivered','read')
                     and date(m['created_at']).astimezone(ZoneInfo(silence.get('timezone') or 'Asia/Taipei')).date() == local.date()}
            if len(today) >= silence.get('max_proactive_messages_per_day', 6):
                was_post_quote = bool(value.get('post_quote_pending'))
                if was_post_quote:
                    post_quote.consume(value)
                value.update(pending_event=None, next_check_at=None, followup_skip_reason='daily_limit')
                from app.reception_v3.route_followup import policy_for as followup_policy
                if was_post_quote or followup_policy(bundle,row.controls.get('route_variant',''),row.memory):
                    schedule_daily_followup(value,{**silence,'daily_at':silence.get('daily_at') or '09:00'},row.virtual_now)
                row.due_at = None
                save(row, value)
                db.commit()
                continue
            if not allowed:
                if initial is not None and not value.get('appointment_pending'):
                    value.update(pending_event=None, silence_step=value.get('silence_step', 0) + 1)
                    schedule_followup(value, bundle, row.virtual_now)
                    value['followup_skip_reason'] = 'quiet_hours_slot_skipped'
                    row.due_at = None
                    save(row, value)
                    db.commit()
                    continue
                start = silence.get('active_start', '00:00')
                opening = local.replace(hour=int(start[:2]), minute=int(start[3:]), second=0, microsecond=0)
                if opening <= local:
                    opening += timedelta(days=1)
                within_window = value.get('followup_until') and opening <= date(value['followup_until'])
                value.update(pending_event=None, next_check_at=opening.isoformat() if within_window else None)
                value['followup_skip_reason'] = 'deferred_to_active_hours' if within_window else 'outside_channel_window'
                row.due_at = None
                save(row, value)
                db.commit()
                continue
        if event == 'silence_due':
            value.pop('followup_skip_reason', None)
        context = {'event': event, 'now': row.virtual_now, 'route_variant': row.controls.get('route_variant', ''),
                   'skills': bundle, 'profile': row.memory, 'state': value,
                   'messages': [m for m in row.messages if m.get('direction') == 'incoming' or m.get('status') in ('simulated_delivered','submitted','sent','delivered','read')],
                   'buffered_questions': [m for m in row.messages if m.get('id') in value.get('buffered_questions', [])],
                   'available_materials': list(bundle.get('photos', {}).values()) if bundle.get('market') else candidate_materials(db, tenant_for_session(db, row))}
        if event == 'customer_message' and not bundle.get('market'):
            if value.get('has_advisor_checks'):
                from app.reception_v3.quote_review import outstanding
                context['open_checks'] = outstanding(db, row)
            pending = reference_introduction.interrupted_plan(row.messages, value)
            if pending and pending['route'] in bundle['routes']:
                context['interrupted_introduction'] = pending
        if 'harbin_tw_9d' not in bundle['routes']:
            context['available_materials'] = [m for m in context['available_materials']
                if 'harbin_tw_9d' not in m.get('routes', [])]
        if environment == 'live':
            conversation = db.get(ConversationState, row.conversation_state_id)
            context['messages'] = quote_receipts(db, row.conversation_state_id, context['messages'])
            from app.reception_rollout import manual_activation_required
            context['channel_context'] = {
                'type': conversation.inbox.channel_type,
                'manual_activation': manual_activation_required(db, conversation.inbox.chatwoot_inbox_id),
            }
            # Only the original public enquiry can carry a reviewed advertising
            # hint. Later replies and human returns continue from actual dialogue.
            if (event == 'customer_message' and bundle.get('market') and not context['route_variant']
                    and not (row.memory or {}).get('discussion_route')
                    and not any(m.get('direction') == 'outgoing' for m in context['messages'])):
                from app.reception_v3.campaign_source import hint
                if origin := hint(db, row):
                    context['campaign_source'] = origin
        if event == 'silence_due':
            context['followup_materials'] = followup_materials(
                context['available_materials'], row.messages, context['route_variant'], row.memory)
        from app.reception_v3.material_rules import eligible_rules, conversation_labels
        context['material_rules'] = eligible_rules(bundle,
            context['available_materials'],
            context['route_variant'], conversation_labels(db, row), event, context['messages'], row.memory)
        material_recovery.answer_context(db, row, context)
        if event == 'silence_due' and bundle['silence'].get('material_selection') == 'configured_rules':
            ali_campaign.filter_context(row, bundle, context, db)
            context['followup_materials'] = []
            context['skills'] = deepcopy(bundle)
            for route in context['skills']['routes'].values():
                route['scripts'] = [s for s in route.get('scripts', []) if 'silence_followup' not in s.get('topics', [])]
        intervals = followup_intervals(value, bundle['silence'])
        next_step = value.get('silence_step', 0) + (event == 'silence_due')
        context['followup_schedule'] = {
            'daily_at': bundle['silence'].get('daily_at'),
            'remaining_intervals_minutes': intervals[next_step:],
            'next_configured_minutes': intervals[next_step] if next_step < len(intervals) else None,
            'checkpoints_minutes': [sum(intervals[:i+1]) for i in range(len(intervals))],
            'window_until': value.get('followup_until'),
            'elapsed_since_reply_minutes': round((date(row.virtual_now)-date(value['followup_anchor'])).total_seconds()/60, 1) if value.get('followup_anchor') else None,
            'anchor_kind': ('customer_entry' if bundle['silence'].get('initial_checkpoints_minutes') is not None and not value.get('followup_customer_replied') else 'reply_completed'),
            'elapsed_since_entry_minutes': round((date(row.virtual_now)-date(value['followup_entry_at'])).total_seconds()/60, 1) if value.get('followup_entry_at') else None,
        }
        for direction, label in (('incoming', 'customer'), ('outgoing', 'outgoing')):
            timestamps = [date(m['created_at']) for m in context['messages']
                          if m.get('direction') == direction and m.get('created_at')]
            context['followup_schedule'][f'minutes_since_last_{label}'] = round(
                (date(row.virtual_now)-max(timestamps)).total_seconds()/60, 1) if timestamps else None
        context['website_facts'], context['website_version'] = ([], None) if bundle.get('market') else active_web_facts(
            db, tenant_for_session(db, row), '\n'.join(m.get('content', '') for m in context['messages']
                if m.get('direction') == 'incoming'), environment=environment, candidate_pool=True)
        run = AutomationRun(session_id=row.id, generation=row.generation, module='silence_touch' if event == 'silence_due' else 'reply',
                            idempotency_key=f'v3:{row.id}:{uuid4().hex}', status='processing', input_snapshot=context,
                            lease_until=later(utcnow(), 90))
        # Claim the session generation as well as the event. The API may add a
        # message while this model request is in flight.
        expected = deepcopy(row.controls)
        if event == 'silence_due':
            expected['v3'] = value
        generation = row.generation
        claimed_controls = {**expected, 'v3_lease': uuid4().hex}
        claimed = db.execute(update(AutomationSession).where(AutomationSession.id == row.id,
            AutomationSession.generation == generation, AutomationSession.revision == row.revision)
            .values(due_at=None, controls=claimed_controls, revision=row.revision + 1).execution_options(synchronize_session=False))
        if not claimed.rowcount:
            db.rollback()
            continue
        db.add(run)
        db.commit()
        db.refresh(row)
        run_id = run.id
        # Charge worker retries and their backoff to one customer budget.
        # The simulated conversation clock can jump days during replay.
        attempt_start = utcnow()
        attempt_number = value.get('attempts', 0) + 1
        turn_expires = (value.get('retry_deadline') if event == 'customer_message'
                        and attempt_number > 1 else None) or later(attempt_start, TURN_SECONDS)
        remaining = min(TURN_SECONDS, (date(turn_expires) - date(attempt_start)).total_seconds())
        http_calls = []
        meter_token = calls.set(http_calls)
        decision, logs = None, []

        def finish_run(record):
            # A completed run becomes claimable immediately. Persist metering
            # in that transaction, never overwrite later review events.
            record.completed_at, record.lease_until = utcnow(), None
            if event == 'customer_message':
                record.trace = {**(record.trace or {}), 'turn_budget': {
                    'attempt': attempt_number, 'limit_seconds': TURN_SECONDS,
                    'remaining_at_start_ms': max(0, round(remaining * 1000)),
                    'elapsed_ms': round((date(record.completed_at) - date(attempt_start)).total_seconds() * 1000)}}

        try:
            gap, prefix = 'normal', []
            if (environment == 'live' and context_gap.candidate(context)
                    and not row.controls.get('human_followup', {}).get('enabled')
                    and not any(m.get('status') == 'draft' for m in row.messages)
                    and context_notice_enabled(db, conversation)):
                gap, prefix = context_gap.check(db, conversation, context)
            if gap in ('missing', 'unavailable', 'newer'):
                from app.reception_v3.runtime import Decision
                decision = Decision(action='wait', reason='context_' + gap).model_dump()
                logs, digest = [{'node': 'messenger_context', 'status': gap}], bundle['digest']
            elif event == 'intake_due':
                from app.reception_v3.runtime import Decision
                decision = Decision(route_variant=row.controls['route_variant'], start_introduction=True,
                                    reason='开场问题等待到期，开始配置介绍。').model_dump()
                if value.get('handoff') or value.get('opt_out'):
                    decision = Decision(action='wait').model_dump()
                logs, digest = [], bundle['digest']
            elif event == 'customer_message':
                # The history read consumes the same per-turn budget as generation.
                model_budget = min(remaining, (date(turn_expires) - date(utcnow())).total_seconds())
                if model_budget <= 0:
                    raise TimeoutError('v3_model_timeout')
                if prefix:
                    context = {**context, 'messages': prefix + context['messages'],
                               'state': {**context['state'], 'opening_started': True}}
                decision, logs, digest = run_agent({**context, '_turn_budget_seconds': model_budget})
                if prefix:
                    logs = [{'node': 'messenger_context', 'status': 'recovered'}] + logs
            else:
                decision, logs, digest = run_agent(context)
            # Reapply the same model result to fresh state after a delivery CAS conflict.
            # Generation and permission checks run on every attempt; no model retry.
            for persistence_attempt in range(3):
                try:
                    db.refresh(row)
                    allowed = True
                    if environment == 'live':
                        # Settings/labels can change while the model is running. A
                        # disabled inbox must not apply a stale profile or handoff.
                        from app.models import Tenant
                        conversation = db.get(ConversationState, row.conversation_state_id)
                        db.refresh(conversation)
                        db.refresh(conversation.inbox)
                        db.refresh(db.get(Tenant, conversation.tenant_id))
                        if conversation.contact:
                            db.refresh(conversation.contact)
                        allowed = permitted(db, conversation, purpose=(
                            'followup' if row.controls.get('human_followup', {}).get('enabled') else 'reply'))
                    run = db.get(AutomationRun, run_id)
                    run.trace = {'engine_version': engine, 'release_id': RUN_RELEASE, 'event': event, 'skill_digest': bundle['digest'],
                                 'logs': logs, 'request_hash': digest, 'outbound': False,
                                 'loaded_skills': logs[-1].get('loaded_skills', {}) if logs else {},
                                 'skill_tool_calls': [call for log in logs for call in log.get('tool_calls', [])],
                                 **metrics(http_calls)}
                    run.decision = decision
                    if allowed and row.generation == generation and row.controls.get('simulation', {}).get('status') != 'stopped':
                        from app.reception_v3.customer_reactions import remember_reactions
                        row.messages = remember_reactions(row.messages, logs)
                    if row.generation != generation or row.controls.get('simulation', {}).get('status') == 'stopped':
                        run.status, run.error_code = 'cancelled', 'superseded'
                    elif not allowed:
                        run.status, run.error_code = 'cancelled', 'reception_blocked'
                        control(row, 'stop')
                    elif gap in ('missing', 'unavailable', 'newer'):
                        expected_ids = {int(m['id'][3:]) for m in context['messages']}
                        value = state(row)
                        if gap != 'newer' and not context_notice(db, conversation, expected_ids=expected_ids):
                            # History or notification settings changed after the read.
                            # Keep the unanswered turn and re-evaluate it once. A stale
                            # mirror must not cause polling forever or pose as a notice.
                            run.error_code = 'context_changed'
                            if value.get('last_error') == run.error_code:
                                run.status = 'failed'
                                value.update(failed_event=event, pending_event=None)
                                value.pop('retry_at', None)
                                row.due_at = None
                            else:
                                run.status = 'cancelled'
                                row.due_at = later(utcnow(), 1)
                                value.update(last_error=run.error_code, retry_at=row.due_at)
                        else:
                            run.status = 'completed'
                            context_gap.hold(value, gap, context['messages'][-1]['id'])
                            row.due_at = None
                        save(row, value)
                    elif (decision['action'] == 'queue' and context['state'].get('delivery_kind') == 'introduction'
                          and state(row).get('delivery_kind') != 'introduction'
                          and not _sensitive_update(context, decision)):
                        # Delivery can finish while this classification call is running.
                        # Keep the buffered questions for the completion turn.
                        if not update_profile(db, row, run, decision):
                            value = state(row)
                            value['pending_event'] = 'introduction_completed'
                            save(row, value)
                            row.due_at = utcnow()
                        run.status = 'completed'
                    else:
                        # Account for model time without delivering a draft here. This
                        # also anchors a wait decision to evaluation completion.
                        advance(row, wall_now=wall_now, deliver=False)
                        if prefix or state(row).get('context_notice'):
                            value = state(row)
                            context_gap.restore(row, value, context, prefix)
                            save(row, value)
                            if prefix:
                                run.input_snapshot = context
                        apply_decision(db, row, run, bundle, decision)
                        value = state(row)
                        for key in ('last_error', 'retry_at', 'attempts', 'failed_event', 'retry_truncated', 'retry_deadline'):
                            value.pop(key, None)
                        save(row, value)
                        run.status = 'completed'
                    finish_run(run)
                    db.commit()
                    return True
                except StaleDataError:
                    db.rollback()
                    if persistence_attempt == 2:
                        raise
        except Exception as exc:
            db.rollback()
            db.refresh(row)
            run = db.get(AutomationRun, run_id)
            error = str(exc) or type(exc).__name__
            run.status, run.error_code = 'failed', error[:120]
            run.decision = decision or {}
            run.trace = {'engine_version': engine, 'release_id': RUN_RELEASE, 'event': event, 'outbound': False,
                         'skill_digest': bundle.get('digest'),
                         'logs': logs or getattr(exc, 'logs', []),
                         'request_hash': getattr(exc, 'digest', None), **metrics(http_calls)}
            blocked = environment == 'live' and not permitted(db,
                db.get(ConversationState, row.conversation_state_id), purpose=(
                    'followup' if row.controls.get('human_followup', {}).get('enabled') else 'reply'))
            if blocked:
                run.status, run.error_code = 'cancelled', 'reception_blocked'
                if row.generation == generation:
                    control(row, 'stop')
            elif row.generation == generation:
                value = state(row)
                cause = exc.__cause__ if isinstance(exc, EvaluationCallError) else exc
                contract = contract_failure(exc)
                transport = model_transport_failure(cause)
                # Delivery checks run after generation, so a second rejection of
                # the same decision contract may span two durable attempts.
                repeated = isinstance(cause, RepeatedDecisionConflict) or (
                    contract and decision is not None and attempt_number > 1 and value.get('last_error') == error[:200])
                value['last_error'] = error[:200]
                if error == 'deepseek_output_token_limit' or any(
                        log.get('node') == 'reception_v3' and log.get('error_code') == 'deepseek_output_token_limit'
                        for log in run.trace['logs']):
                    value['retry_truncated'] = event
                value['attempts'] = value.get('attempts', 0) + 1
                # A malformed provider response already used the in-turn retry
                # budget. Keep normal worker retries for unrelated transport errors.
                exhausted = any(log.get('protocol_exhausted') for log in run.trace['logs'])
                terminal = repeated or exhausted or error in ('v3_context_too_large', 'party_quote_not_validated')
                maximum_attempts = 1 if terminal else 3
                failure_kind = 'decision_contract' if contract else 'transport' if transport else 'runtime'
                run.trace = {**run.trace, 'failure_kind': failure_kind, 'repeated_conflict': repeated}
                optional_transport_failure = (event == 'silence_due' and not context.get('buffered_questions')
                                              and transport)
                if event == 'interaction_due':
                    interaction_followup.consume(value)
                    value.update(pending_event=None, retry_at=None)
                    value.pop('attempts', None)
                    value.pop('failed_event', None)
                    value['followup_skip_reason'] = 'interaction_evaluation_failed'
                    row.due_at = None
                elif (event == 'customer_message' and contract and repeated
                      and _hold_contact_conflict(db, row, value, run, context, cause)):
                    run.decision = {}
                elif (event == 'customer_message' and contract and error == 'party_quote_not_validated'
                      and not value.get('handoff') and not row.controls.get('human')
                      and not value.get('company_handoff_pending')):
                    _keep_quote_evidence(row, value, context, getattr(cause, 'quote_customer_state', None))
                    _defer_quote(db, row, value, run, replied=False, checks=getattr(cause, 'quote_checks', None))
                    _pending_price_notice(row, value, run, context, cause)
                elif optional_transport_failure:
                    # Optional outreach is not an unanswered customer. Preserve
                    # AI ownership and try the next normal slot, without a retry
                    # storm or a batch of spurious human handoffs.
                    value.update(pending_event=None, retry_at=None, next_check_at=None)
                    value.pop('attempts', None)
                    value.pop('failed_event', None)
                    value['silence_step'] = value.get('silence_step', 0) + 1
                    schedule_followup(value, bundle, row.virtual_now)
                    value['followup_skip_reason'] = 'model_transport_unavailable'
                    run.trace['failure_kind'] = 'optional_outreach_transport'
                    row.due_at = None
                elif (contract and event in ('silence_due', 'introduction_completed')
                        and not context.get('buffered_questions')):
                    # Optional outreach may wait, while a real unanswered customer
                    # turn must remain visible to an advisor if output cannot be repaired.
                    value.update(pending_event=None, retry_at=None, next_check_at=None)
                    value.pop('attempts', None)
                    value.pop('failed_event', None)
                    value['silence_step'] = value.get('silence_step', 0) + int(event == 'silence_due')
                    schedule_followup(value, bundle, row.virtual_now)
                    value['followup_skip_reason'] = 'decision_contract_failed'
                    row.due_at = None
                elif (value['attempts'] < maximum_attempts and
                      (event != 'customer_message'
                       or date(later(utcnow(), 2 ** value['attempts'])) < date(turn_expires))):
                    if event == 'customer_message':
                        value['retry_deadline'] = turn_expires
                    value['retry_at'] = later(utcnow(), 2 ** value['attempts'])
                    row.due_at = value['retry_at']
                else:
                    value['failed_event'] = event
                    value.pop('retry_at', None)
                    row.due_at = None
                    duplicate_incident = False
                    if contract:
                        from app.reception_v3.route_understanding import incident_key
                        key = incident_key(context, error, release_id())
                        duplicate_incident = value.get('last_contract_incident', {}).get('key') == key
                        value['last_contract_incident'] = {'key': key, 'at': utcnow(), 'run_id': run_id}
                        run.trace = {**run.trace, 'duplicate_contract_incident': duplicate_incident}
                    save(row, value)
                    if environment == 'live':
                        from app.reception_v3.live import handoff
                        handoff(db, row, 'model_failed', error[:200], dispatch=not duplicate_incident)
                        value = state(row)
                    else:
                        # Match live terminal behavior without notifying a real
                        # advisor or sending anything from a simulated session.
                        value.update(handoff=True, handoff_type='model_failed',
                                     handoff_reason=error[:200], next_check_at=None,
                                     pending_event=None, delivery_kind=None)
                        row.controls = {**row.controls, 'human': True}
                        save(row, value)
                        control(row, 'stop')
                        value = state(row)
                save(row, value)
        finally:
            calls.reset(meter_token)
        finish_run(run)
        db.commit()
        return True
    return False
