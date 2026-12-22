"""Compile the approved Ali P1 into the 1.0 material-rule and delivery path."""
from inspect import getsource

from media import ASSETS

ALI = 'tibet_ali_15d'
RULE = ALI + '_followup_kora'
OLD_KEY = 'ali15_followup_kora'
OLD_TEXT = '藏族文化裡，轉山是一段很有意義的旅程。分享一張轉山路上的畫面～'
PICTURES = ['ali15_kora_map_2d', 'ali15_kora_north_wall']
PICTURE_HASHES = {key: digest for key, _, _, digest in ASSETS}
assert list(PICTURE_HASHES) == PICTURES
CAPTIONS = [
    '對了！一定要跟您分享我們轉山最大的特色～\n'
    '一團最多6位，導遊能照顧到每一位。更特別的是，我們用兩天走完轉山的「精華路段」！',
    '您看～傳統轉山通常要走3天、約52公里。我們把頭尾比較平坦的路段改用接駁車接送，'
    '能省下不少時間和體力，兩段接駁都已經包含在團費裡了。',
    '轉山第一晚住在止熱寺，天晴時有機會看到岡仁波齊北壁的日照金山～\n\n'
    '第二天翻越卓瑪拉山口（約5,648米）是最有挑戰的一段，導遊會全程陪著大家慢慢走。'
    '走到不動地釘後搭車回塔欽，省下第三天約10公里的平路。\n\n'
    '轉山的部分，您會比較擔心體力，還是住宿條件呢？',
]


def _configure_ali_campaign(bundle):
    """Keep operator disable/override and all existing audience restrictions."""
    route = bundle['routes'].get(ALI, {})
    group = route.get('groups', {}).get('followup_kora', {})
    policy = route.get('followup_policy') or {}
    candidates = [r for r in bundle['material_rules'] if r['id'] == RULE]
    if (len(candidates) != 1 or not policy.get('enabled')
            or policy.get('daily_sequence', [])[:1] != ['followup_kora']
            or group.get('initial_delivery') or group.get('assets') != [OLD_KEY]
            or group.get('text') != OLD_TEXT):
        return
    rule = candidates[0]
    if (not rule['enabled'] or rule['purpose'] != 'followup' or rule['route_variants'] != [ALI]
            or rule['asset_keys'] != [OLD_KEY] or rule['approved_text'] != OLD_TEXT):
        return
    # The entire series participates in the existing live rule digest. A change
    # even to the last caption therefore revokes pending parts from old plans.
    rule.update(asset_keys=list(PICTURES), approved_text=CAPTIONS[0], kora_captions=list(CAPTIONS),
                scenario='阿里每日跟進首篇。合適時只選這一個 material_rule_id，text 留空、asset_keys=[]。'
                         '系統依序發精華轉山介紹、路線圖、含接駁說明、北壁照與體力或住宿提問。')
    group.update(text=CAPTIONS[0], assets=list(PICTURES))
    for fact in route.get('facts', []):
        if fact['id'] == ALI + '.followup_kora' and fact['text'] == OLD_TEXT:
            fact.update(text=CAPTIONS[0], source_ref='2026-12-22 阿里精華轉山第一篇跟進')


def _ali_daily_allowed(row, silence):
    from app.reception_v3.interaction_followup import eligible
    profile, value = row.memory or {}, state(row)
    return (silence.get('enabled') and silence.get('material_selection') == 'configured_rules'
            and (row.environment != 'live' or silence.get('live_enabled'))
            and row.controls.get('route_variant') == ALI and not row.controls.get('human')
            and value.get('intake_status') not in ('sending', 'waiting')
            and value.get('delivery_kind') not in ('intake', 'introduction', 'large_party')
            and not (row.controls.get('human_followup') or {}).get('enabled')
            and eligible(value, profile) and not profile.get('contact_capture_declined')
            and profile.get('contact_status') not in ('declined', 'deferred')
            and profile.get('group_type') != 'private'
            and profile.get('discussion_route') in ('', None, ALI)
            and not rejects_current_route(ALI, profile)
            and not value.get('ali_intro_paused') and not value.get('post_quote_pending')
            and not value.get('alternative_pending') and value.get('route_checkpoint') in
            (None, '', 'month_wait', 'contact_wait', 'daily'))


def _ali_first_available(row, bundle, rule, allowed_materials, materials):
    from app.reception_v3.large_party import policy_for
    from app.reception_v3.interaction_followup import DELIVERED
    if (not _ali_daily_allowed(row, bundle['silence']) or policy_for(bundle, ALI, row.memory or {})
            or rule.get('asset_keys') != PICTURES or rule.get('kora_captions') != CAPTIONS
            or not set(PICTURES).issubset({m['key'] for m in allowed_materials})
            or any(materials[k].get('media_hash') != PICTURE_HASHES[k]
                   or materials[k].get('review_state', 'approved') != 'approved'
                   or materials[k].get('live_approved', True) is not True for k in PICTURES)):
        return False
    # Include the pre-rule legacy photo / text. Never roll existing leads
    # backwards to P1 after another article or a partially sent P1.
    prior_texts = {OLD_TEXT, *CAPTIONS}
    previous = materials.get(OLD_KEY, {})
    prior_texts.update(r['approved_text'] for r in bundle['material_rules']
                       if r['id'].startswith(ALI + '_followup_') and r.get('approved_text'))
    return not any(
        (m.get('material_rule_id') or '').startswith(ALI + '_followup_')
        or (m.get('asset_key') or '').startswith('ali15_followup_')
        or previous.get('media_id') and m.get('media_id') == previous['media_id']
        or previous.get('media_hash') and m.get('media_hash') == previous['media_hash']
        or m.get('asset_key') in PICTURES or (m.get('content') or '').strip() in prior_texts
        for m in row.messages if m.get('direction') == 'outgoing'
        and m.get('status') in DELIVERED | {'submitting', 'submission_unknown', 'unknown', 'draft'})


def _ali_topic_refs(bundle):
    policy = bundle['routes'].get(ALI, {}).get('followup_policy') or {}
    return {alias: ALI + '_' + name for name in policy.get('daily_sequence', [])
            for alias in (name, ALI + '_' + name)}


def _ali_series_reference(message, refs, route):
    """Do not let an ineligible reference fall through to an ordinary text reply."""
    script = (message.get('script_id') or '').strip()
    return ((message.get('material_rule_id') or '').strip() in ('followup_kora', RULE)
            or script in ('followup_kora', RULE)
            or script in refs and (script == refs[script] or (message.get('route') or route) == ALI)
            or (message.get('text') or '').strip() in (OLD_TEXT, *CAPTIONS)
            or any(key in (OLD_KEY, *PICTURES) for key in message.get('asset_keys', [])))


def _ali_approved_files(db, tenant_id, pictures):
    """Check the pinned bytes and active review, not just an available alias."""
    from app.material_library import catalog_assets
    if len(pictures) != 2 or {p.get('asset_key'): p.get('media_hash') for p in pictures} != PICTURE_HASHES:
        return False
    if tenant_id is None:
        return False
    assets = [a for a in catalog_assets(db, tenant_id) if a.asset_key in PICTURES]
    current = {p['asset_key']: p.get('media_id') for p in pictures}
    return (len(assets) == 2 and {a.asset_key for a in assets} == set(PICTURES)
            and all(a.available and current[a.asset_key] and a.file_hash == PICTURE_HASHES[a.asset_key]
                    and a.metadata_json.get('stored_media_id') == current[a.asset_key]
                    and a.metadata_json.get('live_approved') is True
                    and a.metadata_json.get('review_state') == 'approved' for a in assets))


def _ali_media_still_approved(db, row, part):
    """Re-check the two approved bindings without treating prior parts as a replay."""
    tenant = tenant_for_session(db, row)
    pictures = [m for m in row.messages if m.get('plan_id') == part.get('plan_id')
                and m.get('content_type') == 'image']
    if not _ali_approved_files(db, tenant, pictures):
        return False
    if part.get('content_type') != 'image':
        return True
    try:
        resolved = resolve_materials(db, [part['asset_key']], ALI, tenant)
    except (OSError, ValueError):
        return False
    return (len(resolved) == 1 and resolved[0].get('media_id') == part.get('media_id')
            and resolved[0].get('media_hash') == PICTURE_HASHES.get(part['asset_key']))


def _ali_daily_choice(row, bundle, decision, rules, allowed_materials, materials):
    """Accept only unambiguous references to approved, still eligible themes.

    Older model decisions can cite the group text and raw asset key instead
    of the rule ID, or copy several daily groups together. Never deliver those
    keys directly. Select one approved theme and use normal rule resolution.
    """
    from app.reception_v3.large_party import policy_for
    messages = decision['messages']
    if (not messages or not any(r.get('kora_captions') for r in bundle.get('material_rules', []))
            or decision['action'] != 'reply' or decision.get('route_choice') != 'unchanged'
            or decision.get('followup_checkpoint') != 'daily'
            or (decision.get('lead_review') or {}).get('contact_status') in ('declined', 'deferred', 'provided')
            or any(decision.get(k) for k in ('opt_out', 'notify_contact', 'start_introduction',
                'reference_introduction_route', 'stop_followup', 'followup_topic', 'interrupt'))
            or not _ali_daily_allowed(row, bundle['silence']) or policy_for(bundle, ALI, row.memory or {})):
        return
    refs = _ali_topic_refs(bundle)
    topics = set(refs.values())
    candidates = [r for rid, r in rules.items() if rid in topics
                  and r['purpose'] == 'followup' and r['route_variants'] == [ALI]]
    choices = []
    for message in messages:
        rid = (message.get('material_rule_id') or '').strip()
        script = (message.get('script_id') or '').strip()
        keys, text = message['asset_keys'], message['text'].strip()
        # Run 19113 supplied the exact approved IDs as script_id. Both
        # fields, when provided, must point to the same daily rule.
        if (rid and rid not in refs or script and script not in refs
                or script and rid and refs[script] != refs[rid]):
            return
        reference = refs.get(rid or script)
        if (message.get('purpose') != 'reply' or message.get('route') not in ('', ALI)
                or message.get('quote_options')
                or message.get('alternative_offer_route') or message.get('is_trip_quote')
                or len(keys) != len(set(keys))):
            return
        if keys and any(r['id'] not in topics and set(keys).intersection(r['asset_keys'])
                        for r in rules.values()):
            return
        matches = []
        for rule in candidates:
            first = rule['id'] == RULE and rule.get('kora_captions')
            if reference and reference != rule['id']:
                continue
            if keys and not (set(keys) <= set(rule['asset_keys']) or first and keys == [OLD_KEY]):
                continue
            if not reference and not keys and text != rule['approved_text']:
                continue
            if first and (script or not rid) and text and text not in (OLD_TEXT, rule['approved_text']):
                continue
            if not first and text and text != rule['approved_text']:
                continue
            matches.append(rule)
        if len(matches) != 1:
            return
        choices.append(matches[0])
    first = choices[0]
    if first['id'] == RULE:
        if not _ali_first_available(row, bundle, first, allowed_materials, materials):
            raise DecisionContractError('ali_campaign_unavailable')
    elif (len(messages) == 1 and not messages[0]['asset_keys'] and not messages[0].get('script_id')
          and not messages[0].get('material_rule_id')):
        return
    decision['messages'] = [{**messages[0], 'asset_keys': [], 'text': '', 'script_id': '',
                             'material_rule_id': first['id']}]
    return first if first['id'] == RULE else None


def _replace(source, old, new):
    if source.count(old) != 1:
        raise ValueError('Unexpected campaign source: ' + old[:80])
    return source.replace(old, new)


def _constants():
    return '\n\n' + ''.join(f'{key} = {globals()[key]!r}\n'
                            for key in ('ALI', 'RULE', 'PICTURES', 'PICTURE_HASHES', 'OLD_KEY', 'OLD_TEXT', 'CAPTIONS'))


def patch_skills(source):
    anchor = "    bundle['digest'] = hashlib.sha256"
    return (_replace(source, anchor, '    _configure_ali_campaign(bundle)\n' + anchor)
            + _constants() + '\n' + getsource(_configure_ali_campaign))


def patch_service(source):
    anchor = "    for message in decision['messages']:\n        rule_id = message.get('material_rule_id')"
    source = _replace(source, anchor, """    series = None
    if configured_only and route == ALI and not alternative_task:
        series = _ali_daily_choice(row, bundle, decision, rules, allowed_materials, materials)
    if (configured_only and not series and any(r.get('kora_captions') for r in bundle.get('material_rules', []))
            and any(_ali_series_reference(m, _ali_topic_refs(bundle), route) for m in decision['messages'])):
        raise DecisionContractError('ali_campaign_invalid_reference')
""" + anchor)
    source = _replace(source, "        message['asset_keys'] = selected_asset(rule, row.id, row.generation)",
                      """        if rule.get('kora_captions') and rule is not series:
            raise DecisionContractError('ali_campaign_invalid_selection')
        message['asset_keys'] = list(PICTURES) if series else selected_asset(rule, row.id, row.generation)""")
    source = _replace(source, "or len(keys) > 1 and not alternative_task or any(key not in allowed for key in keys)",
                      "or len(keys) > 1 and not alternative_task and not series or any(key not in allowed for key in keys)")
    anchor = ("    from app.reception_v3.material_rules import itinerary_previews\n"
              "    previews = itinerary_previews(bundle, list(materials.values()), row.messages, row.memory)")
    source = _replace(source, anchor, """    if series:
        for index, caption in enumerate(series['kora_captions']):
            add(caption, PICTURES[index:index+1], route_hint=route)
        if (len(parts) != 5 or len(split_parts(parts)) != 5
                or [p.get('asset_key') for p in parts] != [None, PICTURES[0], None, PICTURES[1], None]
                or any(p['content_type'] != 'image' for p in parts[1::2])
                or not _ali_approved_files(db, tenant_id, parts[1::2])):
            raise DecisionContractError('ali_campaign_incomplete')
        digest = rule_digest(series)
        for part in parts:
            part.update(material_rule_id=series['id'], material_rule_digest=digest, kora_series=True)
        parts[-1]['question_topic'] = 'concern'
        return route, parts
""" + anchor)
    anchor = "        if event == 'silence_due' and bundle['silence'].get('material_selection') == 'configured_rules':"
    source = _replace(source, anchor, anchor + """
            if context['route_variant'] == ALI:
                context['material_rules'] = [
                    {k: v for k, v in rule.items() if k != 'kora_captions'}
                    for rule in context['material_rules'] if not rule.get('kora_captions')
                    or _ali_first_available(row, bundle, rule, context['followup_materials'],
                                            {m['key']: m for m in context['available_materials']})]""")
    anchor = "    revoked = bool(part.get('followup_topic')) and not silence.get('undecided_followup', {}).get('enabled')"
    source = _replace(source, anchor, anchor + """
    campaign_revoked = part.get('kora_series') and not _ali_daily_allowed(row, silence)
    revoked = revoked or campaign_revoked""")
    source = _replace(source, "followup_skip_reason='undecided_followup_disabled')",
                      "followup_skip_reason='ali_campaign_revoked' if campaign_revoked else 'undecided_followup_disabled')")
    anchor = "    if not part.get('contact_invitation'):\n        return False\n    bundle = compile_skills(db)"
    source = _replace(source, anchor, """    if part.get('kora_series') and not _ali_media_still_approved(db, row, part):
        row.messages = [{**m, 'status': 'cancelled', 'cancel_reason': 'ali_material_revoked'}
                        if m.get('plan_id') == part.get('plan_id') and m.get('status') == 'draft' else m
                        for m in row.messages]
        value = state(row)
        value.update(delivery_kind=None, delivery_due_at=None, next_check_at=None,
                     next_check_minutes=None, followup_skip_reason='ali_material_revoked')
        save(row, value)
        return True
""" + anchor)
    return source + _constants() + '\n\n'.join(map(getsource, (
        _ali_daily_allowed, _ali_first_available, _ali_topic_refs,
        _ali_series_reference, _ali_approved_files,
        _ali_media_still_approved, _ali_daily_choice)))


def _test_session(inbox_binding_id):
    from types import SimpleNamespace
    return SimpleNamespace(
        id=-1222, inbox_binding_id=inbox_binding_id, generation=1, conversation_state_id=None,
        environment='playground', messages=[], memory={}, virtual_now='2026-12-22T12:00:00+00:00',
        controls={'route_variant': ALI, 'v3': {'opening_started': True, 'buffered_questions': [],
                  'completed_introductions': [ALI], 'route_checkpoint': 'contact_wait'},
                  'simulation': {'status': 'running'}, 'evaluation_labels': []})


def verify_campaign(service, bundle, db, row):
    """Read real registered files for this binding, deliver only to an in-memory plan."""
    from app.reception_v3.runtime import Decision
    from app.reception_v3.material_rules import eligible_rules, rule_digest
    current = next(r for r in bundle['material_rules'] if r['id'] == RULE)
    assert current['asset_keys'] == PICTURES and current.get('kora_captions') == CAPTIONS
    session = _test_session(row.inbox_binding_id)
    parts = None
    for message in ({'material_rule_id': RULE}, {'text': OLD_TEXT, 'asset_keys': [OLD_KEY]}):
        decision = Decision(route_variant=ALI, followup_checkpoint='daily', messages=[message])
        route, planned = service.parts_for(db, session, bundle, decision.model_dump(), followup=True)
        assert route == ALI and (parts is None or parts == planned)
        parts = planned
    value = service.state(session)
    service.append_plan(session, value, parts, 'reply', 3, run_id=-1222)
    service.save(session, value)
    for message in session.messages:
        message['proactive'] = True
    order = [m['content_type'] for m in session.messages]
    assert order == ['text', 'image', 'text', 'image', 'text']
    assert [m['content'] for m in session.messages[::2]] == CAPTIONS
    assert [m['asset_key'] for m in session.messages[1::2]] == PICTURES
    assert len({m['media_hash'] for m in session.messages[1::2]}) == 2
    for part in session.messages:
        # live.deliver rechecks with empty history. Do not re-evaluate the
        # first-touch test here once a legitimate series is in flight.
        assert not service.skip_revoked_contact(db, session, part)
        assert not service.skip_undecided_delivery(session, part, bundle['silence'])
        assert part['material_rule_id'] in {r['id'] for r in eligible_rules(
            bundle, [], ALI, [], 'silence_due', [], session.memory)}
        assert part['material_rule_digest'] == rule_digest(current)
        service.complete_delivery(session, part['id'], 'simulated_delivered')
    assert all(m['status'] == 'simulated_delivered' for m in session.messages)
    assert RULE not in {r['id'] for r in eligible_rules(bundle, [], ALI, [], 'silence_due',
                                                      session.messages, session.memory)}
    runs = {m['run_id'] for m in session.messages if m.get('proactive')}
    assert len(runs) == len({m['plan_id'] for m in session.messages}) == 1
    return {'status': 'simulated_delivered', 'order': order, 'assets': list(PICTURES),
            'proactive_runs': len(runs), 'legacy_selection': True, 'duplicate_blocked': True}
