"""Scoped adaptation of the pinned 1.0 service. Keep rule selection and delivery separate."""
from inspect import getsource


def _recover_followup(messages, route, rules, bundle):
    """Resolve only a complete, unambiguous set of approved themes for one route.

    Never infer a topic from the customer's words, a filename or a bare photo.
    Multiple complete suggestions are alternatives; one message with several
    photos is not, and requires a new decision.
    """
    if not messages or not route or route == ALI or route not in bundle['routes']:
        return None
    candidates = [r for r in rules if r.get('enabled') and r.get('purpose') in ('followup', 'both')
                  and route in r.get('route_variants', []) and not r.get('kora_captions')]
    first = None
    for message in messages:
        keys = message.get('asset_keys', [])
        text = (message.get('text') or '').strip()
        rid = (message.get('material_rule_id') or '').strip()
        script = (message.get('script_id') or '').strip()
        if (message.get('route') not in ('', route) or message.get('purpose') != 'reply'
                or message.get('quote_options') or message.get('is_trip_quote')
                or message.get('alternative_offer_route') or message.get('alternative_source_message_id')
                or len(keys) > 1 or script.startswith('price')
                or rid and script and rid != script
                or not (rid or script or keys and text)):
            return None
        ref = rid or script
        matches = [r for r in candidates
                   if (not ref or ref == r['id'])
                   and (not keys or keys[0] in r['asset_keys'])
                   and r.get('approved_text', '').strip()
                   and (not text or text == r['approved_text'].strip())]
        if len(matches) != 1:
            return None
        first = first or matches[0]['id']
    return first


def _recovery_allowed(row, route, profile):
    from app.reception_v3.interaction_followup import eligible
    value = state(row)
    return (eligible(value, profile) and not row.controls.get('human')
            and row.controls.get('route_variant') == route
            and not (row.controls.get('human_followup') or {}).get('enabled')
            and not profile.get('contact_capture_declined')
            and profile.get('contact_status') not in ('declined', 'deferred')
            and not rejects_current_route(route, profile)
            and value.get('intake_status') not in ('waiting', 'sending')
            and value.get('delivery_kind') not in ('intake', 'introduction', 'large_party')
            and not value.get('post_quote_pending') and not value.get('alternative_pending'))


def _repair_material_rule(row, bundle, decision, route, rules, materials, context):
    """Match the same eligible rule before and after the model call."""
    silence = bundle['silence']
    if (decision.get('action') != 'reply' or decision.get('route_choice') != 'unchanged'
            or not silence.get('enabled') or row.environment == 'live' and not silence.get('live_enabled')
            or not _recovery_allowed(row, route, row.memory or {})
            or (decision.get('lead_review') or {}).get('contact_status') in ('provided', 'declined', 'deferred')
            or any(decision.get(k) for k in ('notify_contact', 'opt_out', 'interrupt', 'start_introduction',
                'stop_followup', 'followup_topic', 'reference_introduction_route'))
            or any(m.get('direction') == 'outgoing' and m.get('status') in
                   ('draft', 'submitting', 'submission_unknown', 'unknown') for m in row.messages)):
        return None
    current = _recover_followup(decision['messages'], route, list(rules.values()), bundle)
    if not current:
        return None
    if context is not None:
        if (context.get('event') != 'silence_due' or context.get('route_variant') != route
                or not _recovery_allowed(row, route, context.get('profile') or {})):
            return None
        supplied = context.get('material_rules', [])
        if _recover_followup(decision['messages'], route, supplied, bundle) != current:
            return None
        offered = {r['id']: r for r in supplied}
        offered_media = {m['key']: m for m in context.get('available_materials', [])}
        # No substitution after a label change, an edited rule or a re-bound alias.
        rules = {key: rule for key, rule in rules.items() if offered.get(key) == rule
                 and all(k in offered_media and k in materials and all(
                     offered_media[k].get(f) == materials[k].get(f) for f in ('media_hash', 'media_id'))
                         for k in rule['asset_keys'])}
    elif row.environment == 'live':
        return None
    return _recover_followup(decision['messages'], route, list(rules.values()), bundle)


def _recovered_media_approved(db, row, parts):
    from app.material_library import catalog_assets
    photos = [p for p in parts if p.get('content_type') == 'image']
    if not photos:
        return True
    tenant = tenant_for_session(db, row)
    if len(photos) != 1 or tenant is None:
        return False
    photo, = photos
    matches = [a for a in catalog_assets(db, tenant) if a.asset_key == photo.get('asset_key')]
    if len(matches) != 1:
        return False
    asset, = matches
    meta = asset.metadata_json or {}
    return (asset.available and meta.get('review_state') == 'approved' and meta.get('live_approved') is True
            and bool(photo.get('media_hash')) and asset.file_hash == photo['media_hash']
            and bool(photo.get('media_id')) and meta.get('stored_media_id') == photo['media_id'])


def _repaired_part_allowed(db, row, part):
    route = part['recovered_for_route']
    plan = [m for m in row.messages if m.get('plan_id') == part.get('plan_id')]
    return (_recovery_allowed(row, route, row.memory or {}) and _recovered_media_approved(db, row, plan))


def _replace(source, anchor, replacement):
    if source.count(anchor) != 1:
        raise ValueError('Unexpected material-rule service source: ' + anchor[:72])
    return source.replace(anchor, replacement)


def patch_service(source):
    # The Ali matcher is shared with the model's reference validation. Authority
    # and first-touch checks remain at their original point of execution.
    start = source.index('    refs = _ali_topic_refs(bundle)', source.index('def _ali_daily_choice('))
    end = source.index('    first = choices[0]', start)
    matcher = source[start:end]
    source = _replace(source, matcher + '    first = choices[0]', """    first = _ali_approved_topics(messages, bundle, rules)
    if first is None:
        return""")
    source += ('\n\ndef _ali_approved_topics(messages, bundle, rules):\n' + matcher
               + '    return choices[0] if choices else None\n')
    source = _replace(source, 'def parts_for(db, row, bundle, decision, *, followup=False):',
                      'def parts_for(db, row, bundle, decision, *, followup=False, followup_context=None):')
    source = _replace(source, "followup=run.input_snapshot.get('event') == 'silence_due')",
                      "followup=run.input_snapshot.get('event') == 'silence_due', followup_context=run.input_snapshot)")
    anchor = "    for message in decision['messages']:\n        rule_id = message.get('material_rule_id')"
    source = _replace(source, anchor, """    repaired = None
    if configured_only and not alternative_task and route != ALI:
        # A short script with no namespace may otherwise resolve to an unrelated
        # Ali article. Keep scripts genuinely present on this route unchanged.
        messages = decision['messages']
        for m in messages:
            if (m.get('script_id') in _ali_topic_refs(bundle) and not m.get('route')
                    and (content_route == ALI or m['script_id'] not in scripts(bundle, route))):
                raise DecisionContractError('followup_cross_route_script')
        catalog = {r['id'] for r in bundle.get('material_rules', [])}
        if any(m.get('asset_keys') or m.get('script_id') in catalog for m in messages):
            repaired = _repair_material_rule(row, bundle, decision, route, rules, materials, followup_context)
            if not repaired:
                raise DecisionContractError('followup_requires_material_rule')
            decision['messages'] = [{**messages[0], 'material_rule_id': repaired,
                                     'script_id': '', 'asset_keys': [], 'text': ''}]
""" + anchor)
    anchor = '    return route, parts\n\n\ndef update_profile'
    source = _replace(source, anchor, """    if repaired:
        expected = selected_asset(rules[repaired], row.id, row.generation)
        seen_texts_before = {m['content'].strip() for m in delivered if m.get('content')}
        if (not parts or any(p.get('material_rule_id') != repaired for p in parts)
                or parts[0].get('content') != rules[repaired]['approved_text']
                or any(p.get('content','').strip() in seen_texts_before for p in split_parts(parts[:1]))
                or len(parts) != 1 + len(expected)
                or [p.get('asset_key') for p in parts[1:]] != expected
                or any(p.get('content_type') != 'image' for p in parts[1:])
                or bool(original['asset_keys']) != bool(expected)
                or not _recovered_media_approved(db, row, parts)):
            raise DecisionContractError('followup_material_unavailable')
        for part in parts:
            part['recovered_for_route'] = route
""" + anchor)
    anchor = "    if part.get('kora_series') and not _ali_media_still_approved(db, row, part):"
    source = _replace(source, anchor, """    if part.get('recovered_for_route') and not _repaired_part_allowed(db, row, part):
        row.messages = [{**m, 'status':'cancelled', 'cancel_reason':'recovered_material_revoked'}
                        if m.get('plan_id') == part.get('plan_id') and m.get('status') == 'draft' else m
                        for m in row.messages]
        value = state(row)
        value.update(delivery_kind=None, delivery_due_at=None, next_check_at=None,
                     next_check_minutes=None, followup_skip_reason='recovered_material_revoked')
        save(row, value)
        return True
""" + anchor)
    return source + '\n' + '\n\n'.join(getsource(fn) for fn in (
        _recover_followup, _recovery_allowed, _repair_material_rule, _recovered_media_approved,
        _repaired_part_allowed))
