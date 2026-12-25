"""One approved turn-specific image. Keep the five-part outreach rule intact."""
import inspect


def _ali_map_keys(materials):
    key = PICTURES[0]
    media_id = materials.get(key, {}).get('media_id')
    return {key} | {k for k, m in materials.items()
                    if m.get('media_hash') == PICTURE_HASHES[key] or media_id and m.get('media_id') == media_id}


def _ali_map_used(messages, materials, exclude=None):
    from app.reception_v3.interaction_followup import DELIVERED
    key = PICTURES[0]
    aliases = _ali_map_keys(materials)
    media_id = materials.get(key, {}).get('media_id')
    return any(m.get('direction') == 'outgoing' and not m.get('private')
               and (exclude is None or m.get('id') != exclude)
               and m.get('status') in DELIVERED | {'draft', 'submitting', 'submission_unknown', 'unknown'}
               and (m.get('asset_key') in aliases or m.get('media_hash') == PICTURE_HASHES[key]
                    or media_id and m.get('media_id') == media_id)
               for m in messages)


def _ali_map_binding(db, row, bundle, tenant, materials, queued=None):
    """Check the approved standalone file and the source campaign's restrictions twice."""
    from app.material_library import catalog_assets
    from app.reception_v3.material_rules import conversation_labels, rule_digest
    key = PICTURES[0]
    binding = materials.get(key, {})
    media_id = binding.get('media_id')
    profile = row.memory or {}
    value = state(row)
    if (tenant is None or not media_id or binding.get('media_hash') != PICTURE_HASHES[key]
            or binding.get('content_type') != 'image' or ALI not in binding.get('routes', [])
            or row.controls.get('route_variant') not in (None, '', ALI) or row.controls.get('human')
            or (row.controls.get('human_followup') or {}).get('enabled')
            or any(value.get(k) for k in ('opt_out', 'handoff', 'lead_assist', 'human_followup',
                                           'handoff_after_plan', 'group_advisor_pending'))
            or profile.get('discussion_route') not in (None, '', ALI) or rejects_current_route(ALI, profile)
            or _ali_map_used(row.messages, materials, (queued or {}).get('id'))):
        return
    rules = [r for r in bundle.get('material_rules', []) if r.get('id') == RULE]
    if len(rules) != 1 or ALI not in bundle.get('routes', {}):
        return
    rule, = rules
    if (not rule.get('enabled') or rule.get('purpose') != 'followup' or rule.get('route_variants') != [ALI]
            or rule.get('asset_keys') != PICTURES or rule.get('kora_captions') != CAPTIONS
            or rule.get('any_labels') and not set(rule['any_labels']).intersection(conversation_labels(db, row))):
        return
    digest = rule_digest(rule)
    if queued and (queued.get('kora_map_revision') != digest or queued.get('asset_key') != key
                   or queued.get('route_variant') != ALI or queued.get('media_id') != media_id
                   or queued.get('media_hash') != PICTURE_HASHES[key] or queued.get('content_type') != 'image'):
        return
    assets = [a for a in catalog_assets(db, tenant) if a.asset_key == key]
    if len(assets) != 1 or not assets[0].available or assets[0].file_hash != PICTURE_HASHES[key]:
        return
    meta = assets[0].metadata_json or {}
    if (meta.get('stored_media_id') != media_id or meta.get('review_state') != 'approved'
            or meta.get('live_approved') is not True):
        return
    try:
        images = resolve_materials(db, [key], ALI, tenant)
    except (OSError, ValueError):
        return
    if (len(images) == 1 and images[0].get('asset_key') == key and images[0].get('content_type') == 'image'
            and images[0].get('media_id') == media_id and images[0].get('route_variant') == ALI
            and images[0].get('media_hash') == PICTURE_HASHES[key]):
        return {**images[0], 'content': '', 'kora_answer_map': True, 'kora_map_revision': digest}


def _ali_answer_map(db, row, bundle, tenant, materials, decision, context, parts):
    """A direct answer can illustrate a stage without starting or consuming a daily send."""
    import re
    understood = context.get('route_understanding') or {}
    if (context.get('event') != 'customer_message' or decision.get('action') != 'reply'
            or decision.get('route_choice') == 'recommend' or decision.get('substantive_reply') is False
            or any(decision.get(k) for k in ('opt_out', 'notify_contact', 'start_introduction',
                                              'reference_introduction_route', 'stop_followup'))
            or understood.get('intent') not in ('inquire', 'select')
            or not understood.get('has_question') and 'itinerary' not in understood.get('answer_topics', [])
            or understood.get('selected_route') not in (None, '', ALI)
            or set(understood.get('discussed_routes') or []) - {ALI}
            or any(m.get('route') not in ('', None, ALI) or m.get('alternative_offer_route')
                   for m in decision['messages'])
            or any(p.get('content_type') != 'text' for p in parts)):
        return
    question = consultation._ali_scope(context)
    if (not consultation.ali_kora_detail(question)
            or re.search(r'(?:不[用需想要必]|[別别]|[無无]需|免)[^，。！？,.!?]{0,9}(?:[圖图]|照片|相片)'
                         r'|(?:[圖图]片?|照片|相片)(?:就)?(?:不用|先不用|不需要|免了)'
                         r'|(?:只(?:要|用|看|想看|想要)|[純纯])文字|文字(?:[說说]明|回[覆复答])?(?:就好|即可|就行)',
                         re.sub(r'\s+', '', question))
            or consultation._ali_ad_title(question, bundle['routes'])):
        return
    index = next((i for i, p in enumerate(parts) if p.get('content', '').strip()
                  and not p.get('contact_invitation') and not p.get('material_rule_id')), None)
    if index is None:
        return
    key = PICTURES[0]
    binding = materials.get(key, {})
    if 'available_materials' in context and not any(
            m['key'] == key and m.get('media_id') == binding.get('media_id')
            and m.get('media_hash') == PICTURE_HASHES[key] and ALI in m.get('routes', [])
            for m in context['available_materials']):
        return
    photo = _ali_map_binding(db, row, bundle, tenant, materials)
    if photo:
        parts.insert(index + 1, photo)


def _ali_skip_used_map(context):
    """Change only this review's suggested order. All rule IDs still require eligibility."""
    if context['route_variant'] != ALI:
        return
    materials = {m['key']:m for m in context['available_materials']}
    if not _ali_map_used(context['messages'], materials):
        return
    context['material_rules'] = [r for r in context['material_rules'] if r['id'] != RULE]
    policy = context['skills']['routes'].get(ALI, {}).get('followup_policy') or {}
    if 'followup_kora' in policy.get('daily_sequence', []):
        policy['daily_sequence'] = [n for n in policy['daily_sequence'] if n != 'followup_kora']
        policy['guidance'] = (policy.get('guidance', '') +
            ' 精華轉山圖已用過或待確認，跳過該篇。若適合每日跟進，只按餘下順序從本輪可用規則選一篇，無合適內容則等待。')


def patch(files):
    path = 'reception_v3/service.py'
    src = files[path]

    def edit(anchor, new):
        nonlocal src
        if src.count(anchor) != 1:
            raise ValueError('visual anchor changed: ' + anchor)
        src = src.replace(anchor, new)

    edit('        route, parts = parts_for(db, row, bundle, decision,\n'
         "                                followup=run.input_snapshot.get('event') == 'silence_due', followup_context=run.input_snapshot)",
         """        rendering = run.input_snapshot
        if selected_route == ALI and rendering.get('event') == 'customer_message':
            current = (row.memory or {}).get('_route_dialogue') or {}
            verified = current if current.get('run_id') == run.id and current.get('generation') == row.generation else {}
            rendering = {**rendering, 'route_understanding': verified}
        route, parts = parts_for(db, row, bundle, decision,
                                followup=rendering.get('event') == 'silence_due', followup_context=rendering)""")
    edit('    automatic_maps = set()', """    automatic_maps = set()
    ali_answer = not followup and route == content_route == ALI
    if ali_answer:
        # Resolve even a model-selected copy via the verified single-image path.
        answer_keys = _ali_map_keys(materials)
        for m in decision['messages']:
            if not m.get('material_rule_id'):
                m['asset_keys'] = [k for k in m['asset_keys'] if k not in answer_keys]""")
    anchor = "    if (alternative_task or decision.get('reference_introduction_route')) and decision['action'] == 'reply':"
    edit(anchor, """    if ali_answer:
        _ali_answer_map(db, row, bundle, tenant_id, materials, decision, followup_context or {}, parts)
""" + anchor)
    anchor = "            context['skills'] = deepcopy(bundle)"
    edit(anchor, anchor + "\n            _ali_skip_used_map(context)")
    anchor = "            or rule.get('asset_keys') != PICTURES or rule.get('kora_captions') != CAPTIONS"
    edit(anchor, "            or _ali_map_used(row.messages, materials)\n" + anchor)
    anchor = "    if part.get('recovered_for_route') and not _repaired_part_allowed(db, row, part):"
    edit(anchor, """    if part.get('kora_answer_map'):
        tenant = tenant_for_session(db, row)
        current = {m['key']:m for m in candidate_materials(db, tenant)}
        if _ali_map_binding(db, row, compile_skills(db), tenant, current, part):
            return False
        # Drop this optional visual only. Complete the normal reply clock if it was last.
        complete_delivery(row, part['id'], 'cancelled')
        row.messages = [{**{k:v for k,v in m.items() if k != 'confirmed_at'},
                         'cancel_reason':'ali_answer_map_revoked'} if m.get('id') == part['id'] else m
                        for m in row.messages]
        return True
""" + anchor)
    helpers = (_ali_map_keys, _ali_map_used, _ali_map_binding, _ali_answer_map, _ali_skip_used_map)
    files[path] = src.rstrip() + '\n\n\n' + '\n\n'.join(inspect.getsource(fn) for fn in helpers)
