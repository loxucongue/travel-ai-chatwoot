"""Apply only to an isolated copy of the assembled 1.0 worker."""
from pathlib import Path


def _replace(source, before, after):
    if source.count(before) != 1:
        raise RuntimeError(f'kora overlay source changed: {before[:90]}')
    return source.replace(before, after)


def apply(app: Path):
    folder = app / 'reception_v3'
    service_path, live_path = folder / 'service.py', folder / 'live.py'
    service = service_path.read_text('utf8')
    live = live_path.read_text('utf8')
    anchor = 'from app.reception_v3 import alternative_followup\n'
    service = _replace(service, anchor, anchor + 'from app.reception_v3 import kora_completion\n')
    # An immediate intro continuation is interruptible without making it a
    # proactive send. Its delivery must not consume a daily or interaction slot.
    service = _replace(service, """    # A reply stops an in-flight silence plan, including its unsent caption.
    proactive_plans = {m.get('plan_id') for m in row.messages if m.get('proactive') and m.get('status') == 'draft'}
    row.messages = [{**m, 'status': 'cancelled'} if m.get('proactive') and m.get('status') == 'draft' else m for m in row.messages]
    if value.get('delivery_plan_id') in proactive_plans:""", """    # Incoming questions supersede unsent outreach and planned kora continuations.
    interrupted = {m.get('plan_id') for m in row.messages if m.get('status') == 'draft'
                   and (m.get('proactive') or m.get('kora_completion'))}
    row.messages = [{**m, 'status': 'cancelled'} if m.get('status') == 'draft'
                    and (m.get('proactive') or m.get('kora_completion')) else m for m in row.messages]
    if value.get('delivery_plan_id') in interrupted:""")
    anchor = '    series = None\n    if configured_only and route == ALI and not alternative_task:'
    service = _replace(service, anchor, """    series = None
    if (not followup and route == content_route == ALI
            and kora_completion.selected(followup_context, decision, ALI, RULE, CAPTIONS, PICTURES)):
        from app.reception_v3.picture_preference import text_only
        value = state(row)
        if (ALI not in value.get('completed_introductions', []) or value.get('buffered_questions')
                or value.get('introduction_route') not in (None, '', ALI)
                or value.get('pending_event') not in (None, '', 'introduction_completed')
                or (decision.get('lead_review') or {}).get('contact_status') in ('declined', 'deferred', 'provided')
                or any(m.get('status') in ('draft', 'submitting', 'submission_unknown', 'unknown')
                       for m in row.messages if m.get('direction') == 'outgoing')):
            return route, []
        if text_only(row.messages):
            return route, [{'content': decision['messages'][0]['text'] or CAPTIONS[0], 'content_type':'text'}]
        series = kora_completion.resolve(row, bundle, followup_context, materials,
                                         conversation_labels(db, row), RULE, ALI, PICTURES)
        available = followup_materials(list(materials.values()), row.messages, ALI, row.memory)
        if not series or not _ali_first_available(row, bundle, series, available, materials):
            # Do not re-emit an orphan opener after an earlier partial delivery.
            return route, []
        rules[RULE] = series
        decision['messages'] = [{**decision['messages'][0], 'asset_keys': [], 'script_id': '',
                                 'material_rule_id': RULE, 'text': ''}]
    if configured_only and route == ALI and not alternative_task:""")
    anchor = "            part.update(material_rule_id=series['id'], material_rule_digest=digest, kora_series=True)"
    service = _replace(service, anchor, anchor + """
            if not followup:
                part['kora_completion'] = True""")
    anchor = "    if part.get('kora_series') and not _ali_media_still_approved(db, row, part):"
    service = _replace(service, anchor, """    if part.get('kora_series') and (
            part.get('kora_completion') and not _ali_daily_allowed(row, compile_skills(db)['silence'])
            or not _ali_media_still_approved(db, row, part)):""")
    anchor = "        or m.get('asset_key') in PICTURES or (m.get('content') or '').strip() in prior_texts"
    service = _replace(service, anchor, anchor + """
        or kora_completion.same_opener(m.get('content'), CAPTIONS[0])""")
    # Reuse the operator's follow-up whitelist and rule digest on every part.
    # Never treat arbitrary model replies as having a follow-up material grant.
    anchor = """        rules = eligible_rules(current_bundle, [], row.controls.get('route_variant', ''),
            conversation_labels(db, row), 'silence_due' if part.get('proactive') else 'customer_message', [], row.memory)"""
    live = _replace(live, anchor, """        kora_continuation = (part.get('kora_completion') and part.get('kora_series')
                             and part.get('material_rule_id') == service.RULE)
        rules = eligible_rules(current_bundle, [], row.controls.get('route_variant', ''),
            conversation_labels(db, row), 'silence_due' if part.get('proactive') or kora_continuation
            else 'customer_message', [], row.memory)""")
    helper = Path(__file__).with_name('kora_completion.py').read_text('utf8')
    for target, content in [(service_path, service), (live_path, live), (folder/'kora_completion.py', helper)]:
        compile(content, str(target), 'exec')
    service_path.write_text(service, encoding='utf8', newline='\n')
    live_path.write_text(live, encoding='utf8', newline='\n')
    (folder / 'kora_completion.py').write_text(helper, encoding='utf8', newline='\n')
