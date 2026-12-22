"""V1 Ali. Attach model-produced party questions to intake, resume only by intent."""
from pathlib import Path


def patch(source: str) -> str:
    def edit(old, new):
        nonlocal source
        if source.count(old) != 1:
            raise ValueError(f'ali_intro_unexpected_source: {old!r}')
        source = source.replace(old, new)

    edit('def begin_intake(row, value, bundle, route, *, db=None):',
         'def begin_intake(row, value, bundle, route, *, db=None, prepared=None, run_id=None):')
    edit('    preview = first_look(db, row, bundle, route) if db is not None else []',
         """    if prepared:
        append_plan(row, value, prepared, 'intake', 1, run_id)
        return True
    preview = first_look(db, row, bundle, route) if db is not None else []""")
    edit("                part['introduction_content'] = True",
         """                part['introduction_content'] = True
                if route == 'tibet_ali_15d':
                    part['ali_intro_group'] = key""")
    edit('    if (selected_route and not decision[\'messages\']',
         """    try:
        ali_flow = _ali_intro_flow(row, value, run, decision, selected_route, bundle)
    except DecisionContractError:
        row.memory = previous_memory
        raise
    if ali_flow == 'resume':
        decision = {**decision, 'start_introduction': True, 'interrupt': True}
    elif ali_flow == 'other_route':
        # Keep normal comparison/quotation rendering and its own itinerary.
        decision = {**decision, 'start_introduction': False, 'interrupt': True,
                    'answer_before_introduction': False}
    elif ali_flow == 'suppress':
        # A conflicting start flag must not fall through to the generic
        # full-introduction branch. Stop stale drafts but preserve direct answers.
        answers = [] if row.controls.get('human') or value.get('handoff') else decision['messages']
        decision = {**decision, 'start_introduction': False, 'interrupt': True,
                    'answer_before_introduction': False,
                    'messages': [{**m, 'include_itinerary': False} for m in answers]}
        if decision.get('route_choice') == 'selected':
            decision['route_choice'] = 'unchanged'
        if decision.get('reference_introduction_route') == selected_route:
            decision['reference_introduction_route'] = ''
        run.trace = {**(run.trace or {}), 'ali_resume_suppressed': True}
    if (selected_route and not decision['messages']""")
    edit("    if decision['opt_out'] is True:\n        value['opt_out'] = True",
         """    if ali_flow == 'intake' and begin_intake(row, value, bundle, route, prepared=parts, run_id=run.id):
        run.trace = {**(run.trace or {}), 'ali_intake': 'prepared_party_question'}
        save(row, value)
        row.due_at = None
        return
    if ali_flow == 'resume':
        parts = _ali_remaining(parts, row.messages, bundle['routes'][route], decision)
        value.pop('ali_intro_paused', None)
        value['opening_started'] = True
        value.pop('opening_media_pending', None)
        run.trace = {**(run.trace or {}), 'ali_resume': True}
    if decision['opt_out'] is True:
        value['opt_out'] = True""")
    edit("    if not (decision['start_introduction'] and intake_answered):",
         "    if ali_flow == 'resume' or not (decision['start_introduction'] and intake_answered):")
    edit("    reserve_quoted_offers(db, row, bundle, parts)",
         """    if ali_flow == 'resume' and not parts:
        # All groups have already been seen. Do not create a plan with no final part.
        value['completed_introductions'] = list(dict.fromkeys([*value.get('completed_introductions', []), route]))
    reserve_quoted_offers(db, row, bundle, parts)""")
    edit("        if kind == 'company_inquiry' and value.get('company_handoff_pending'):",
         """        if kind == 'introduction' and part.get('ali_quoted_tail'):
            # The customer already got a substantive answer. Leave the clock to
            # post_quote, not to an immediate duplicate completion interaction.
            value['completed_introductions'] = list(dict.fromkeys([
                *value.get('completed_introductions', []), value['introduction_route']]))
            kind = 'reply'
        if kind == 'company_inquiry' and value.get('company_handoff_pending'):""")
    edit("        post_quote.arm(value, row.memory or {}, row.messages, part.get('plan_id'), row.virtual_now)",
         """        quote_time = row.virtual_now
        if part.get('ali_quoted_tail'):
            quote_time = next((m['confirmed_at'] for m in reversed(row.messages)
                               if m.get('plan_id') == part.get('plan_id') and m.get('ali_quote_end')
                               and m.get('confirmed_at')), quote_time)
            if value.get('route_checkpoint') == 'quote_wait' and value.get('appointment_pending'):
                value['next_check_at'] = later(quote_time, value['next_check_minutes'] * 60)
        post_quote.arm(value, row.memory or {}, row.messages, part.get('plan_id'), quote_time)""")
    source += '\n\n' + Path(__file__).read_text(encoding='utf-8').split('# BEGIN ' + 'SERVICE\n', 1)[1]
    compile(source, 'service.py', 'exec')
    return source


# BEGIN SERVICE
def _ali_intro_flow(row, value, run, decision, route, bundle):
    """A pause is a hint for a future customer turn, never an outbound job."""
    if run.input_snapshot.get('event') != 'customer_message':
        return
    current = row.controls.get('route_variant')
    if (route != 'tibet_ali_15d' or route not in bundle['routes'] or current and current != route
            or route in value.get('completed_introductions', [])):
        value.pop('ali_intro_paused', None)
        return
    profile = row.memory or {}
    messages = decision['messages']
    dialogue = profile.get('_route_dialogue') or {}
    if dialogue.get('run_id') != run.id:
        dialogue = {}
    travel = dialogue.get('travel_time') or {}
    check = profile.get('_departure_check') or {}
    availability = (check.get('result') or {}) if check.get('route') == route else {}
    partial = current == route and value.get('introduction_route') == route
    in_progress = partial and value.get('delivery_kind') == 'introduction'
    pending = current == route and (partial or value.get('intake_answered') or value.get('ali_intro_paused'))
    # The renderer can resolve an unqualified script ID to another product.
    # Apply the same catalog lookup before continuing a paused Ali introduction.
    if decision.get('route_choice') == 'recommend' or (pending and decision['action'] == 'reply'
            and any(message_route(bundle, m, route) != route for m in messages)):
        value.pop('ali_intro_paused', None)
        if pending and (in_progress or decision['start_introduction']):
            return 'other_route'
        return
    if (any(decision.get(k) for k in ('opt_out', 'notify_contact', 'stop_followup',
                'reference_introduction_route'))
            or row.controls.get('human') or any(value.get(k) for k in ('opt_out', 'handoff', 'lead_assist',
                'group_advisor_pending', 'entry_comparison', 'human_followup', 'handoff_after_plan'))
            or rejects_current_route(route, profile) or profile.get('reception_status') == 'abusive'
            or profile.get('contact_value') or profile.get('contact_capture_declined')
            or profile.get('contact_status') in ('captured', 'self_reported_added', 'provided', 'attachment_pending_verification')
            or profile.get('group_type') == 'private' or travel.get('group_type') == 'private'
            or profile.get('guest_segment') == 'custom' or profile.get('fitness_review') == 'needed'
            or availability.get('status') in ('unavailable', 'private_departure', 'shared_departure_request')
            or availability.get('reason_code') == 'business_confirmation_required'
            or profile.get('discussion_route') and profile['discussion_route'] != route
            or dialogue.get('intent') in ('decline', 'compare', 'ambiguous')
            or dialogue.get('selected_route') and dialogue['selected_route'] != route
            or any(m.get('route') and m['route'] != route or m.get('purpose') == 'contact_invitation'
                   or m.get('alternative_offer_route') or m.get('script_id') == 'contact_request'
                   or not m.get('include_itinerary', True) for m in messages)):
        value.pop('ali_intro_paused', None)
        if pending and (in_progress or decision['start_introduction'] or decision.get('answer_before_introduction')):
            return 'suppress'
        return
    if decision['action'] != 'reply':
        return
    intake = {**bundle.get('intake', {}), **(bundle['routes'][route].get('intake') or {})}
    if (decision.get('route_choice') == 'selected' and not decision['start_introduction']
            and not decision['interrupt'] and decision.get('followup_checkpoint') in (None, '', 'month_wait')
            and not decision.get('next_check_minutes')
            and intake.get('field', 'party_size') == 'party_size'
            and not value.get('intake_status') and not value.get('delivery_kind')
            and not any(profile.get(k) for k in ('party_size', 'party_size_min', 'party_size_range'))
            and dialogue.get('intent') == 'select' and dialogue.get('selected_route') == route
            and not dialogue.get('has_question') and not dialogue.get('answer_topics')
            and len(messages) == 1 and messages[0].get('text') and messages[0].get('question_topic') == 'party'
            and not any(messages[0].get(k) for k in ('asset_keys', 'material_rule_id', 'quote_options', 'script_id', 'is_trip_quote'))
            and not any(m.get('direction') == 'outgoing' for m in row.messages)):
        return 'intake'
    active = in_progress and decision['interrupt']
    # Merged customer turns can consume intake_answered before a price answer.
    # With no live marker, only mark a pause. Never auto-send from stored messages.
    if (current == route and value.get('intake_status') == 'done' and not value.get('introduction_route')
            and not value.get('intake_answered') and not value.get('ali_intro_paused')
            and not value.get('delivery_kind') and not decision['start_introduction'] and messages):
        sent = [m for m in row.messages if m.get('direction') == 'outgoing'
                and m.get('status') in post_quote.DELIVERED]
        if (sent and all(m.get('v3_kind') == 'intake' for m in sent)
                and any(m.get('overview_route') == route or m.get('asset_key') == 'ali15_map' for m in sent)):
            value['ali_intro_paused'] = True
        return
    if not pending:
        return
    # Checkpoints schedule future contact. They are not evidence of completion.
    # Do not replace a scheduled callback with an unsolicited continuation.
    if (decision.get('next_check_minutes') or decision.get('followup_checkpoint') not in
            (None, '', 'quote_wait', 'month_wait')):
        if active and messages and not decision.get('next_check_minutes'):
            value['ali_intro_paused'] = True
        if decision['start_introduction']:
            return 'suppress'
        return
    # A combined itinerary/price answer must be requested by the model. Neither
    # the presence of an itinerary map nor an old unanswered turn is permission.
    if (decision['start_introduction'] and (partial or value.get('ali_intro_paused'))
            or decision['interrupt'] and messages and decision.get('answer_before_introduction')
            and (active or value.get('intake_answered') or value.get('ali_intro_paused'))):
        return 'resume'
    if not decision['start_introduction'] and messages and (active or value.get('intake_answered')):
        value['ali_intro_paused'] = True


def _ali_remaining(parts, messages, spec, decision):
    """Rebuild from active configuration. Only confirmed content and this answer count."""
    seen = [m for m in messages if m.get('direction') == 'outgoing' and m.get('status') in post_quote.DELIVERED]
    covered = {m.get('asset_key') for m in seen if m.get('introduction_content')}
    overview_seen = any(m.get('overview_route') == 'tibet_ali_15d' and m.get('content') for m in seen)
    texts = {m['content'].strip() for m in seen if m.get('content')}
    identity_fields = ('asset_key', 'media_id', 'media_hash')
    media = {(f, m[f]) for f in identity_fields for m in seen if m.get(f)}
    result = []
    for part in split_parts(parts):
        keys = {(f, part[f]) for f in identity_fields if part.get(f)}
        if media.intersection(keys):
            continue
        content = (part.get('content') or '').strip()
        group = part.get('ali_intro_group')
        if content and group:
            if content in texts or (group == 'itinerary_overview' and overview_seen):
                continue
            # Some captions changed between releases. On text-first groups a
            # confirmed introduction image also proves its prior caption ran.
            item = spec['groups'][group]
            if item.get('delivery_mode') == 'text_then_assets' and covered.intersection(item['assets']):
                continue
            if group in ('vehicle', 'accommodation') and any(
                    ('asset_key', k) in media for k in spec['groups'][group]['assets']):
                continue
        result.append(part)
        media.update(keys)
        if content:
            texts.add(content)
    quote_wait = decision.get('followup_checkpoint') == 'quote_wait'
    quotes = [p for p in result if p.get('post_quote_minutes')]
    if quote_wait and not quotes:
        quotes = [p for p in result if not p.get('introduction_content') and not p.get('overview_route')]
    if quotes:
        quotes[-1]['ali_quote_end'] = True
        result[-1]['ali_quoted_tail'] = True
    return result
