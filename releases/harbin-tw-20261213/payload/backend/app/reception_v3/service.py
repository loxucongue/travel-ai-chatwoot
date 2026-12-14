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
from app.model_transport import _retryable as model_transport_failure
from app.opening_messages import delivery_items, opening_media_info
from app.reception_v3 import release_id
from app.reception_v3.runtime import run_agent
from app.reception_v3 import interaction_followup
from app.reception_v3.skills import compile_skills
from app.reception_v3.quotes import personalize_quotes, reserve_quoted_offers
from app.reception_v3.message_chunks import split_parts
from app.reception_v3.message_references import scripts, message_route
from app.reception_v3.seasonal_quotes import mentions_departure_time
from app.reception_v3.followup_window import FOLLOWUP_WINDOW, deadline
from app.reception_v3.route_choice import rejects_current_route
from app.reception_v3.route_understanding import from_run as route_understanding_from_run, contract_failure, DecisionContractError
from app.web_knowledge import active_web_facts
from app.reception_v3 import undecided_followup
from app.reception_v3 import post_quote
from app.reception_v3 import consultation
from app.reception_v3 import alternative_followup


def date(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return result if result.tzinfo else result.replace(tzinfo=timezone.utc)


def later(value, seconds):
    return (date(value) + timedelta(seconds=seconds)).isoformat()


def state(row):
    return deepcopy((row.controls or {}).get('v3', {}))


def save(row, value):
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
    if rejects_current_route(route, profile or {}):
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


def begin_intake(row, value, bundle, route):
    intake = {**bundle.get('intake', {}), **(bundle['routes'].get(route, {}).get('intake') or {})}
    field = intake.get('field', 'party_size')
    known = (row.memory.get('departure_window') or row.memory.get('departure_date_start')) if field == 'departure_window' else (row.memory.get('party_size') or row.memory.get('party_size_range'))
    if (not intake.get('enabled') or route not in bundle['routes'] or value.get('handoff') or value.get('opt_out') or value.get('intake_status') == 'done'
            or value.get('introduction_route') or value.get('completed_introductions')
            or known):
        return False
    row.controls = {**row.controls, 'route_variant': route}
    if value.get('intake_status') in ('sending', 'waiting'):
        return True
    value.update(intake_status='sending', intake_field=field, intake_wait_seconds=intake['wait_seconds'],
                 pending_event=None, intake_deadline=None)
    append_plan(row, value, [{'content': intake['question'], 'content_type': 'input_select',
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
    clock = date(moment).astimezone(ZoneInfo('Asia/Taipei')).strftime('%H:%M')
    start, end = silence.get('active_start', '00:00'), silence.get('active_end', '23:59')
    return start <= clock < end if start < end else clock >= start or clock < end


def schedule_followup(value, bundle, now, *, reset=False):
    if value.get('lead_assist'):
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
    zone = ZoneInfo('Asia/Taipei')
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


def add_message(db, row, content, client_key, content_type='text', attachments=None):
    if any(m.get('client_key') == client_key for m in row.messages):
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
    for key in ('failed_event', 'attempts', 'retry_at', 'last_error'):
        value.pop(key, None)
    incoming = {'id': client_key, 'client_key': client_key, 'direction': 'incoming',
                'content': content, 'content_type': content_type, 'created_at': row.virtual_now,
                'timeline_sequence': len(row.messages) + 1}
    if attachments:
        from app.reception_v3.customer_images import attachment_metadata
        incoming['attachments'] = attachment_metadata(attachments)
    row.messages = [*row.messages, incoming]
    # Clicking a second configured product card during intake is comparison,
    # not an answer to the intake question or permission to replay two tours.
    if (value.get('intake_status') in ('sending', 'waiting')
            and not value.get('introduction_route') and not value.get('completed_introductions')
            and not value.get('handoff') and not value.get('opt_out') and not row.memory):
        from app.reception_v3.route_choice import entry_comparison
        comparison = entry_comparison(row.messages, compile_skills(db)['routes'])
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
        bundle = compile_skills(db)
        if bundle.get('intake', {}).get('enabled'):
            # Exact configured advertisement titles only; free text is understood by the Agent.
            from app.reception_v3.route_choice import advertisement_route
            route = advertisement_route(content, bundle['routes'])
            begin_intake(row, value, bundle, route)
        else:
            value['opening_started'] = True
            append_plan(row, value, opening_parts(db, row, bundle), 'opening', bundle['reply'].get('opening_interval_seconds', 2))
    save(row, value)
    row.due_at = utcnow() if value.get('pending_event') else None


def append_plan(row, value, parts, kind, interval, run_id=None):
    if not parts:
        return
    parts = split_parts(parts)
    plan_id = uuid4().hex
    messages = list(row.messages)
    for index, part in enumerate(parts):
        messages.append({**part, 'id': f'v3-{uuid4().hex}', 'direction': 'outgoing',
                         'status': 'draft', 'created_at': row.virtual_now,
                         'timeline_sequence': len(messages) + 1, 'run_id': run_id,
                         'v3_kind': kind, 'plan_id': plan_id, 'preserve_delivery_timing': True})
    row.messages = messages
    value['delivery_kind'] = kind
    value['delivery_plan_id'] = plan_id
    value['delivery_interval'] = interval
    value['delivery_due_at'] = row.virtual_now


def parts_for(db, row, bundle, decision, *, followup=False):
    from app.reception_v3.seasonal_quotes import seasonal_group
    from app.reception_v3.party_quotes import comparison_text
    from app.reception_v3.route_choice import reply_route
    route = decision['route_variant'] or row.controls.get('route_variant', '')
    content_route = reply_route(decision, row.memory, route)
    if (route and route not in bundle['routes']) or (content_route and content_route not in bundle['routes']):
        raise ValueError('v3_unknown_route')
    parts = []
    tenant_id = tenant_for_session(db, row)
    materials = {m['key']: m for m in candidate_materials(db, tenant_id)}
    from app.reception_v3.material_rules import eligible_rules, selected_asset, conversation_labels, rule_digest
    allowed_materials = (followup_materials(list(materials.values()), row.messages, route, row.memory)
                         if followup else list(materials.values()))
    rules = {r['id']: r for r in eligible_rules(bundle, list(materials.values()), route,
        conversation_labels(db, row), 'silence_due' if followup else 'customer_message', row.messages, row.memory)}
    decision = deepcopy(decision)
    from app.reception_v3.route_followup import reference_preview_allowed
    alternative_task = alternative_followup.task({'state':state(row),'profile':row.memory or {},
        'messages':row.messages,'event':'silence_due' if followup else 'customer_message','now':row.virtual_now})
    reference_preview = followup and reference_preview_allowed({
        'skills':bundle,'route_variant':row.controls.get('route_variant',''),
        'profile':row.memory or {},'state':state(row),'event':'silence_due','now':row.virtual_now,'messages':row.messages},decision)
    configured_only = (followup and not reference_preview
                       and bundle.get('silence', {}).get('material_selection') == 'configured_rules')
    for message in decision['messages']:
        rule_id = message.get('material_rule_id')
        if not rule_id:
            if configured_only and message['asset_keys']:
                raise DecisionContractError('followup_requires_material_rule')
            continue
        if rule_id not in rules or message['asset_keys']:
            raise DecisionContractError('material_rule_not_eligible')
        rule = rules[rule_id]
        message['asset_keys'] = selected_asset(rule, row.id, row.generation)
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
                or len(keys) > 1 and not alternative_task or any(key not in allowed for key in keys)):
            raise DecisionContractError('invalid_silence_followup_materials')
    delivered = [m for m in row.messages if m.get('direction') == 'outgoing'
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
        if followup and text.strip() in seen_texts:
            text = ''
        media = []
        for key in keys:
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
            resolved = resolve_materials(db, [key], asset_route, tenant_id)
            for item in resolved:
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
    from app.reception_v3.material_rules import itinerary_previews
    previews = itinerary_previews(bundle, list(materials.values()), row.messages, row.memory)
    automatic_maps = set()
    for message in decision['messages']:
        scoped_route = message_route(bundle, message, content_route)
        available = scripts(bundle, scoped_route)
        for key, group in bundle['routes'].get(scoped_route, {}).get('groups', {}).items():
            if group.get('seasonal_override'):
                effective = seasonal_group(group, row.memory or {})
                available[key] = {'text': effective['text'], 'assets': effective['assets']}
        script = available.get(message['script_id']) if message['script_id'] else None
        # Presentation order follows a real catalog quote, never customer keywords.
        full_quote = bool(message.get('quote_options') or
                          (message.get('script_id') or '').startswith('price') and not message.get('text'))
        if full_quote and not followup and message.get('include_itinerary', True):
            maps = [m['key'] for m in previews.get(scoped_route, {}).get('assets', []) if not m['already_delivered']]
            if maps:
                add('', maps[:1], deduplicate=True, route_hint=scoped_route)
                automatic_maps.update(maps[:1])
        offset = len(parts)
        # A model-authored reply can contain date qualifications and answers to
        # other questions. References must never silently replace that reply.
        text = message['text'] or (
            comparison_text(bundle['routes'][scoped_route], message['quote_options'])
            if message.get('quote_options') else (script['text'] if script else ''))
        add(text, [k for k in message['asset_keys'] if k not in automatic_maps],
            route_hint=message.get('route') or None, configured=not bool(message['text']))
        if message.get('question_topic'):
            for part in parts[offset:]:
                if part.get('content'):
                    part['question_topic'] = message['question_topic']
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
        if message.get('purpose') == 'contact_invitation' or message.get('script_id') == 'contact_request':
            for part in parts[offset:]:
                if part.get('content'):
                    part['contact_invitation'] = True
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
    if (alternative_task or decision.get('reference_introduction_route')) and decision['action'] == 'reply':
        target = decision.get('reference_introduction_route') or alternative_task['route']
        spec = bundle['routes'][target]
        if target in ('tibet_overview_10d', 'tibet_ali_15d') and decision.get('reference_introduction_route'):
            add('以下先提供行程方向參考，尚未確認您原定日期能出發；如果喜歡這個安排，可以再一起協調日期或請顧問協助確認。', [])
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
        if decision.get('reference_introduction_route') == 'peach_11d_2027':
            add('以上先給您參考桃花＋珠峰11日；9日行程少了珠峰段兩天，不上珠峰，其他安排可依兩條行程表比較。', [])
            parts[-1]['reference_comparison_route'] = target
    if decision['start_introduction']:
        if not route:
            raise ValueError('v3_introduction_requires_route')
        spec = bundle['routes'][route]
        from app.reception_v3.material_rules import itinerary_previews
        preview = itinerary_previews(bundle, list(materials.values()), row.messages).get(route, {})
        itinerary_keys = {m['key'] for m in preview.get('assets', [])}
        comparison = state(row).get('entry_comparison') or {}
        previous_route = row.controls.get('route_variant', '')
        switching = bool(previous_route and previous_route != route and (
            state(row).get('introduction_route') or state(row).get('completed_introductions')
            or any(m.get('v3_kind') == 'introduction' for m in delivered)))
        sequence = spec.get('switch_introduction_sequence') if switching else None
        for key in sequence or spec['introduction_sequence']:
            group = seasonal_group(spec['groups'][key], row.memory or {})
            if route == 'harbin_tw_9d' and group['text'] in seen_texts:
                group = {**group, 'text': ''}
            intro_offset = len(parts)
            add(group['text'], group['assets'], group.get('delivery_mode', 'assets_then_text'),
                deduplicate=switching or bool(itinerary_keys.intersection(group['assets'])),configured=True)
            for part in parts[intro_offset:]:
                part['introduction_content'] = True
        if (comparison.get('preferred_route') == route
                and not any(m.get('entry_comparison_summary') for m in delivered)):
            add(comparison['summary'], [])
            parts[-1]['entry_comparison_summary'] = True
    return route, parts


def update_profile(db, row, run, decision):
    previous_memory = row.memory
    profile = {k:v for k,v in decision['profile'].items() if k not in (
        '_route_offer', '_route_dialogue', '_consultation_needs', '_consultation_asked', '_party_evidence')}
    if (decision.get('route_choice','unchanged')!='recommend' and profile.get('discussion_route')
            and profile['discussion_route']!=(row.memory or {}).get('discussion_route')):
        profile.pop('discussion_route')
    memory = {**(row.memory or {}), **profile}
    if any(decision.get(k) for k in ('party_evidence', 'need_evidence', 'asked_evidence')):
        memory.update(consultation.memory_updates(decision, row.messages, memory))
    understanding = route_understanding_from_run(run)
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
    elif (choice == 'selected' and decision.get('route_variant')
          and not (offer.get('status') == 'offered' and offer.get('route') != decision['route_variant']
                   and rejects_current_route(offer['route'],memory))):
        memory['_route_offer'] = {**offer, 'route':decision['route_variant'], 'status':'accepted',
            'source_message_id':latest.get('id'), 'updated_at':row.virtual_now}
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


def apply_decision(db, row, run, bundle, decision):
    from app.reception_v3.harbin_policy import review, source_review
    if "harbin_tw_9d" in bundle["routes"]:
        decision = source_review(db, row, run.input_snapshot.get("event"), decision)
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
    company_kind = company_inquiry.classify(run.input_snapshot)
    if (not company_kind and run.input_snapshot.get('event') == 'customer_message'
            and run.input_snapshot.get('buffered_questions')):
        company_kind = decision.get('company_inquiry', '')
    if company_kind and company_inquiry.begin(row, run, company_kind):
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
        save(row,value);row.due_at=None
        return
    previous_memory = row.memory
    if update_profile(db, row, run, decision):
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
    if begin_large_party(db, row, run, bundle, decision):
        return
    value = state(row)
    if decision['action'] == 'handoff':
        # Handoff is an internal action, including this turn. Do not resolve
        # or enqueue the model's text/assets, even if it supplied a farewell.
        value.update(handoff=True, handoff_reason=decision['handoff_reason'],
                     handoff_type=decision.get('handoff_type', 'other'),
                     next_check_minutes=None, buffered_questions=[], last_reason=decision['reason'])
        row.controls = {**row.controls, 'human': True}
        if decision['route_variant']:
            row.controls = {**row.controls, 'route_variant': decision['route_variant']}
        save(row, value)
        control(row, 'stop')
        run.trace = {**(run.trace or {}), 'execution_reason': 'silent_handoff',
                     'suppressed_handoff_messages': len(decision['messages'])}
        if row.environment == 'live':
            from app.reception_v3.live import handoff_from_decision
            handoff_from_decision(db, row)
        return
    if decision.get('notify_contact'):
        from app.reception_v3.lead_assist import notify
        notify(db, row, value, decision, bundle)
    selected_route = decision['route_variant'] or row.controls.get('route_variant', '')
    if (selected_route and not decision['messages']
            and decision['action'] != 'handoff' and decision['opt_out'] is not True
            and not decision['interrupt'] and row.memory.get('reception_status') != 'abusive'
            and decision.get('route_choice') != 'recommend'
            and not rejects_current_route(selected_route, row.memory)
            and (decision['start_introduction'] or (not decision['messages'] and decision['action'] == 'wait'
                 and run.input_snapshot.get('event') != 'silence_due'))):
        if begin_intake(row, value, bundle, decision['route_variant'] or row.controls.get('route_variant', '')):
            save(row, value)
            row.due_at = None
            return
    # Resolve references before changing state, so a missing image cannot leave
    # a half-installed plan or be recorded as delivered.
    try:
        route, parts = parts_for(db, row, bundle, decision,
                                followup=run.input_snapshot.get('event') == 'silence_due')
    except Exception:
        row.memory = previous_memory
        raise
    if decision['opt_out'] is True:
        value['opt_out'] = True
    if decision['interrupt'] or decision['action'] == 'handoff' or decision['opt_out'] is True:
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
    if (not route and not value.get('opening_started') and bundle.get('intake', {}).get('enabled')
            and row.memory.get('reception_status') != 'abusive'):
        parts = opening_parts(db, row, bundle, text_only=True) + parts
        value.update(opening_started=True, opening_media_pending=True)
    value['pending_event'] = None
    intake_answered = value.pop('intake_answered', False)
    if not (decision['start_introduction'] and intake_answered):
        value['buffered_questions'] = []
    value['next_check_at'] = None
    step = value.get('silence_step', 0) + (1 if run.input_snapshot.get('event') == 'silence_due' else 0)
    value['silence_step'] = step
    intervals = followup_intervals(value, bundle['silence'])
    configured_delay = 1440 if bundle['silence'].get('daily_at') else (intervals[step] if step < len(intervals) else None)
    stopped = (value.get('opt_out') or value.get('handoff') or value.get('lead_assist') or not bundle['silence']['enabled']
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
    if decision.get('stop_followup') and (checkpoint_delay or route_policy.get('followup_policy') or
            (route_policy.get('large_party') or {}).get('followup_policy')):
        stopped = True
    if run.input_snapshot.get('event') == 'customer_message':
        value['interaction_policy'] = deepcopy(bundle.get('interaction_followup', {}))
        incoming = [m for m in row.messages if m.get('direction') == 'incoming']
        if (incoming and parts and not decision['start_introduction']
                and decision.get('substantive_reply') is not False):
            value['interaction_round'] = incoming[-1]['id']
        else:
            value.pop('interaction_round', None)
        value['interaction_appointment'] = bool(decision.get('next_check_minutes'))
    value['appointment_pending'] = bool(appointment)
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
        post_quote.arm(value, row.memory or {}, row.messages, part.get('plan_id'), row.virtual_now)
        alternative_followup.arm(value, row.memory or {}, row.messages, part.get('plan_id'), row.virtual_now)
        if value.get('alternative_pending') and not alternative_followup.eligible(value,row.memory or {},row.messages):
            alternative_followup.consume(value)
        alternative_followup.schedule(value)
    if not part.get('interaction_touch'):
        interaction_followup.arm(value, row.memory or {}, row.messages, row.virtual_now)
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
    """Recheck contact permission for an invitation already waiting in the queue."""
    if not part.get('contact_invitation'):
        return False
    bundle = compile_skills(db)
    config = bundle.get('lead_capture', {})
    profile = row.memory or {}
    if (config.get('enabled', True) and not profile.get('contact_capture_declined')
            and not profile.get('contact_value')
            and profile.get('contact_status') not in ('captured', 'self_reported_added', 'provided', 'attachment_pending_verification')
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


def advance(row, wall_now=None, *, deliver=True):
    """Advance wall clock; deliver at most one message, never burst after a stall."""
    simulation = deepcopy(row.controls.get('simulation', {}))
    if simulation.get('status') != 'running':
        return False
    now = wall_now or utcnow()
    seconds = max(0, (date(now) - date(simulation.get('last_wall_at', now))).total_seconds())
    row.virtual_now = later(row.virtual_now, seconds)
    simulation['last_wall_at'] = now
    row.controls = {**row.controls, 'simulation': simulation}
    if simulation.get('end_virtual_at') and date(row.virtual_now) >= date(simulation['end_virtual_at']):
        control(row, 'stop')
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
        if not value.get('opt_out') and not value.get('handoff') and not value.get('lead_assist'):
            value['pending_event'] = 'silence_due'
            row.due_at = utcnow()
    save(row, value)
    return True


def control(row, action):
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


def tick(db, *, session_id=None, wall_now=None, advance_clock=True, environment='playground'):
    query = select(AutomationSession).where(AutomationSession.engine_version == 'v3', AutomationSession.environment == environment)
    if session_id is not None:
        query = query.where(AutomationSession.id == session_id)
    rows = db.scalars(query.order_by(AutomationSession.id)).all()
    if advance_clock:
        for row in rows:
            pending = next((m for m in row.messages if m.get('status') == 'draft'), None)
            if pending:
                skip_revoked_contact(db, row, pending)
            advance(row, wall_now)
    db.commit()
    for row in rows:
        value = state(row)
        event = value.get('pending_event')
        if not event or row.controls.get('simulation', {}).get('status') != 'running':
            continue
        if environment == 'live':
            from app.models import ConversationState
            from app.reception_v3.live import permitted
            from app.reception_v3.human_followup import activate_due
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
        from app.reception_v3.harbin_policy import scope
        bundle = personalize_quotes(db, row, scope(db, row, compile_skills(db)))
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
                    not bundle.get('lead_capture', {}).get('enabled')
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
            local = date(row.virtual_now).astimezone(ZoneInfo('Asia/Taipei'))
            clock = local.strftime('%H:%M')
            start, end = silence.get('active_start', '00:00'), silence.get('active_end', '23:59')
            initial = silence.get('initial_checkpoints_minutes')
            first_hour = (initial is not None and not value.get('followup_customer_replied')
                and value.get('silence_step', 0) < len(initial)
                and value.get('followup_entry_at')
                and date(row.virtual_now) <= date(value['followup_entry_at']) + timedelta(minutes=61)
                and not value.get('appointment_pending'))
            allowed = active_followup_time(row.virtual_now, silence) or first_hour
            today = {m.get('run_id') for m in row.messages if m.get('proactive') and not m.get('interaction_touch') and m.get('status') in ('simulated_delivered','submitted','sent','delivered','read')
                     and date(m['created_at']).astimezone(ZoneInfo('Asia/Taipei')).date() == local.date()}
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
                   'available_materials': candidate_materials(db, tenant_for_session(db, row))}
        if 'harbin_tw_9d' not in bundle['routes']:
            context['available_materials'] = [m for m in context['available_materials']
                if 'harbin_tw_9d' not in m.get('routes', [])]
        if environment == 'live':
            conversation = db.get(ConversationState, row.conversation_state_id)
            from app.reception_rollout import manual_activation_required
            context['channel_context'] = {
                'type': conversation.inbox.channel_type,
                'manual_activation': manual_activation_required(db, conversation.inbox.chatwoot_inbox_id),
            }
        if event == 'silence_due':
            context['followup_materials'] = followup_materials(
                context['available_materials'], row.messages, context['route_variant'], row.memory)
        from app.reception_v3.material_rules import eligible_rules, conversation_labels
        context['material_rules'] = eligible_rules(bundle,
            context['available_materials'],
            context['route_variant'], conversation_labels(db, row), event, context['messages'], row.memory)
        if event == 'silence_due' and bundle['silence'].get('material_selection') == 'configured_rules':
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
        context['website_facts'], context['website_version'] = active_web_facts(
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
        http_calls = []
        meter_token = calls.set(http_calls)
        decision, logs = None, []
        try:
            if event == 'intake_due':
                from app.reception_v3.runtime import Decision
                decision = Decision(route_variant=row.controls['route_variant'], start_introduction=True,
                                    reason='开场问题等待到期，开始配置介绍。').model_dump()
                if value.get('handoff') or value.get('opt_out'):
                    decision = Decision(action='wait').model_dump()
                logs, digest = [], bundle['digest']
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
                    run.trace = {'engine_version': 'v3', 'event': event, 'skill_digest': bundle['digest'],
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
                    elif decision['action'] == 'queue' and context['state'].get('delivery_kind') == 'introduction' and state(row).get('delivery_kind') != 'introduction':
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
                        apply_decision(db, row, run, bundle, decision)
                        value = state(row)
                        for key in ('last_error', 'retry_at', 'attempts', 'failed_event'):
                            value.pop(key, None)
                        save(row, value)
                        run.status = 'completed'
                    run.completed_at, run.lease_until = utcnow(), None
                    db.commit()
                    break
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
            run.trace = {'engine_version': 'v3', 'event': event, 'outbound': False,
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
                value['last_error'] = error[:200]
                value['attempts'] = value.get('attempts', 0) + 1
                # Protocol failures also get bounded retries for unanswered customers.
                # Repeating an identical oversized request cannot succeed.
                # Keep the existing visible terminal handling, but do it once.
                maximum_attempts = 1 if error == 'v3_context_too_large' else 3
                run.trace = {**run.trace, 'failure_kind': 'decision_contract' if contract_failure(exc) else 'runtime'}
                optional_transport_failure = (event == 'silence_due' and not context.get('buffered_questions')
                                              and model_transport_failure(exc))
                if event == 'interaction_due':
                    interaction_followup.consume(value)
                    value.update(pending_event=None, retry_at=None)
                    value.pop('attempts', None)
                    value.pop('failed_event', None)
                    value['followup_skip_reason'] = 'interaction_evaluation_failed'
                    row.due_at = None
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
                elif (contract_failure(exc) and event in ('silence_due', 'introduction_completed')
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
                elif value['attempts'] < maximum_attempts:
                    value['retry_at'] = later(utcnow(), 2 ** value['attempts'])
                    row.due_at = value['retry_at']
                else:
                    value['failed_event'] = event
                    row.due_at = None
                    duplicate_incident = False
                    if contract_failure(exc):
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
        run.completed_at, run.lease_until = utcnow(), None
        db.commit()
        return True
    return False
