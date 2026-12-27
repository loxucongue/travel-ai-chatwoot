"""The approved 2026-12-22 Ali first article, one plan under one material rule."""

from app import material_library
from app.reception_v3.contact_policy import DELIVERED, can_follow_up
from app.reception_v3.large_party import policy_for
from app.reception_v3.material_rules import conversation_labels, eligible_rules, rule_digest
from app.reception_v3.message_chunks import split_parts
from app.reception_v3.route_choice import rejects_current_route
from app.reception_v3.route_understanding import DecisionContractError

ALI = 'tibet_ali_15d'
RULE = ALI + '_followup_kora'
OLD_KEY = 'ali15_followup_kora'
OLD_TEXT = '藏族文化裡，轉山是一段很有意義的旅程。分享一張轉山路上的畫面～'
PICTURES = ['ali15_kora_map_2d', 'ali15_kora_north_wall']
PICTURE_HASHES = {
    'ali15_kora_map_2d': '2b12dd32497e73e7917c2402b1bf18e8be66cddba4e5a890c6ee814f86a21c45',
    'ali15_kora_north_wall': 'dd46235b07822c08616729009839328b122a69dcf92b779bff839ff4a1b9d397',
}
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


def configure(bundle):
    """Keep operator disable/override and all existing audience restrictions."""
    route = bundle['routes'].get(ALI, {})
    group = route.get('groups', {}).get('followup_kora', {})
    policy = route.get('followup_policy') or {}
    candidates = [r for r in bundle.get('material_rules', []) if r['id'] == RULE]
    if (bundle.get('market') or len(candidates) != 1 or not policy.get('enabled')
            or policy.get('daily_sequence', [])[:1] != ['followup_kora']
            or group.get('initial_delivery') or group.get('assets') != [OLD_KEY]
            or group.get('text') != OLD_TEXT
            or any(f['id'] == ALI + '.followup_kora' and f['text'] != OLD_TEXT
                   for f in route.get('facts', []))):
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


def _daily_allowed(row, bundle, profile=None):
    from app.reception_v3.markets import reply_locale
    profile = (row.memory or {}) if profile is None else profile
    value = row.controls.get('v3', {})
    silence = bundle.get('silence', {})
    policy = bundle['routes'].get(ALI, {}).get('followup_policy') or {}
    return (not bundle.get('market') and not row.controls.get('market_preview')
            and reply_locale(bundle, profile) == 'zh-Hant'
            and policy.get('enabled') and policy.get('daily_sequence', [])[:1] == ['followup_kora']
            and value.get('pending_event') != 'customer_message'
            and not policy_for(bundle, ALI, profile)
            and silence.get('enabled') and silence.get('material_selection') == 'configured_rules'
            and (row.environment != 'live' or silence.get('live_enabled'))
            and row.controls.get('route_variant') == ALI and not row.controls.get('human')
            and value.get('intake_status') not in ('sending', 'waiting')
            and value.get('delivery_kind') not in ('intake', 'introduction', 'large_party')
            and not (row.controls.get('human_followup') or {}).get('enabled')
            and can_follow_up(value, profile) and not profile.get('contact_capture_declined')
            and profile.get('contact_status') not in ('declined', 'deferred')
            and profile.get('group_type') != 'private' and profile.get('guest_segment') != 'custom'
            and not value.get('group_advisor_pending') and not value.get('handoff_after_plan')
            and profile.get('discussion_route') in ('', None, ALI)
            and not rejects_current_route(ALI, profile)
            and not value.get('ali_intro_paused') and not value.get('post_quote_pending')
            and not value.get('alternative_pending') and value.get('route_checkpoint') in
            (None, '', 'month_wait', 'contact_wait', 'daily'))


def _first_available(row, bundle, rule, allowed_materials, materials):
    if (not _daily_allowed(row, bundle)
            or rule.get('approved_text') != CAPTIONS[0]
            or rule.get('asset_keys') != PICTURES or rule.get('kora_captions') != CAPTIONS
            or not set(PICTURES).issubset({m['key'] for m in allowed_materials})
            or len({materials.get(k, {}).get('media_id') for k in PICTURES}) != 2
            or any(not materials.get(k, {}).get('media_id') or materials[k].get('media_hash') != PICTURE_HASHES[k]
                   or materials[k].get('review_state', 'approved') != 'approved'
                   or materials[k].get('live_approved', True) is not True for k in PICTURES)):
        return False
    # Include the pre-rule legacy photo / text. Never roll existing leads
    # backwards to P1 after another article or a partially sent P1.
    prior_texts = {OLD_TEXT, *CAPTIONS}
    previous = [materials.get(k, {}) for k in [OLD_KEY, *PICTURES]]
    ids = {m.get('media_id') for m in previous if m.get('media_id')}
    hashes = {m.get('media_hash') for m in previous if m.get('media_hash')}
    prior_texts.update(r['approved_text'] for r in bundle['material_rules']
                       if r['id'].startswith(ALI + '_followup_') and r.get('approved_text'))
    return not any(
        m.get('status') in ('submitting', 'submission_unknown', 'unknown', 'draft')
        or (m.get('material_rule_id') or '').startswith(ALI + '_followup_')
        or (m.get('asset_key') or '').startswith('ali15_followup_')
        or m.get('media_id') in ids or m.get('media_hash') in hashes
        or m.get('asset_key') in PICTURES or (m.get('content') or '').strip() in prior_texts
        for m in row.messages if m.get('direction') == 'outgoing'
        and m.get('status') in DELIVERED | {'submitting', 'submission_unknown', 'unknown', 'draft'})


def topic_refs(bundle):
    policy = bundle['routes'].get(ALI, {}).get('followup_policy') or {}
    return {alias: ALI + '_' + name for name in policy.get('daily_sequence', [])
            for alias in (name, ALI + '_' + name)}


def series_reference(message, refs, route):
    """Do not let an ineligible reference fall through to an ordinary text reply."""
    script = (message.get('script_id') or '').strip()
    return ((message.get('material_rule_id') or '').strip() in ('followup_kora', RULE)
            or script in ('followup_kora', RULE)
            or script in refs and (script == refs[script] or (message.get('route') or route) == ALI)
            or (message.get('text') or '').strip() in (OLD_TEXT, *CAPTIONS)
            or any(key in (OLD_KEY, *PICTURES) for key in message.get('asset_keys', [])))


def approved_topics(messages, bundle, rules):
    """Resolve all proposed topics against eligible rules. Return only the first."""
    refs = topic_refs(bundle)
    topics = set(refs.values())
    candidates = [r for rid, r in rules.items() if rid in topics
                  and r.get('enabled') and r['purpose'] == 'followup' and r['route_variants'] == [ALI]]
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
                or message.get('alternative_offer_route') or message.get('alternative_source_message_id')
                or message.get('is_trip_quote')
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
            if first and text and text not in (OLD_TEXT, rule['approved_text']):
                continue
            if not first and text and text != rule['approved_text']:
                continue
            matches.append(rule)
        if len(matches) != 1:
            return
        choices.append(matches[0])
    return choices[0] if choices else None


def _approved_bindings(db, tenant, pictures):
    """Both registered aliases must point to the reviewed originals in this tenant."""
    if tenant is None or [p.get('asset_key') for p in pictures] != PICTURES:
        return False
    assets = [a for a in material_library.catalog_assets(db, tenant) if a.asset_key in PICTURES]
    if len(assets) != 2 or {a.asset_key for a in assets} != set(PICTURES):
        return False
    by_key = {p['asset_key']: p for p in pictures}
    for asset in assets:
        meta = asset.metadata_json or {}
        part = by_key[asset.asset_key]
        if (not asset.available or not part.get('media_id') or ALI not in meta.get('route_variants', [])
                or part.get('content_type') != 'image'
                or meta.get('stored_media_id') != part['media_id']
                or asset.file_hash != PICTURE_HASHES[asset.asset_key]
                or part.get('media_hash') != asset.file_hash
                or meta.get('live_approved') is not True or meta.get('review_state') != 'approved'):
            return False
    return True


def _view(rule):
    return {k: v for k, v in rule.items() if k != 'kora_captions'}


def filter_context(row, bundle, context, db):
    """Withhold unavailable articles and the internal rendering payload."""
    if not any(r.get('kora_captions') for r in context['material_rules']):
        return
    materials = {m['key']: m for m in context['available_materials']}
    pictures = [dict(materials.get(k, {}), asset_key=k) for k in PICTURES]
    context['material_rules'] = [
        _view(rule) for rule in context['material_rules'] if not rule.get('kora_captions')
        or (_first_available(row, bundle, rule, context['followup_materials'], materials)
            and _approved_bindings(db, material_library.tenant_for_session(db, row), pictures))
    ]


def choose(row, bundle, decision, rules, allowed_materials, materials, route,
           configured, fixed_copy, followup_context=None):
    """Normalize legacy, approved references before normal rule rendering.

    One reference can never widen a rule's channel, audience, language or assets.
    An ineligible article cannot silently degrade to a caption or random photo.
    """
    messages = decision['messages']
    if not messages or bundle.get('market'):
        return
    if not any(r.get('kora_captions') for r in bundle.get('material_rules', [])):
        # Disabled or operator-replaced rules continue through the ordinary
        # material ID path. The old group script cannot bypass that decision.
        if configured and route == ALI and any(
                (m.get('script_id') or '').strip() in (RULE, 'followup_kora') for m in messages):
            raise DecisionContractError('ali_campaign_invalid_reference')
        return
    refs = topic_refs(bundle)
    profile = {**(row.memory or {}), **(decision.get('profile') or {})}
    applicable = (configured and route == ALI and fixed_copy and _daily_allowed(row, bundle)
                  and _daily_allowed(row, bundle, profile)
                  and decision['action'] == 'reply' and decision.get('route_choice') == 'unchanged'
                  and decision.get('followup_checkpoint') == 'daily'
                  and (decision.get('lead_review') or {}).get('contact_status') not in
                  ('declined', 'deferred', 'provided')
                  and not any(decision.get(k) for k in (
                      'opt_out', 'notify_contact', 'start_introduction', 'await_customer',
                      'reference_introduction_route', 'stop_followup', 'followup_topic', 'interrupt')))
    first = approved_topics(messages, bundle, rules) if applicable else None
    if not first:
        if any(series_reference(m, refs, route) for m in messages):
            raise DecisionContractError('ali_campaign_invalid_reference')
        return
    if first['id'] == RULE:
        if not _first_available(row, bundle, first, allowed_materials, materials):
            raise DecisionContractError('ali_campaign_unavailable')
        # Do not trade a label or binding seen by the model for a new one.
        if row.environment == 'live' or (followup_context or {}).get('material_rules') is not None:
            snapshot = followup_context or {}
            offered = [r for r in snapshot.get('material_rules', []) if r.get('id') == RULE]
            offered_media = {m['key']: m for m in snapshot.get('available_materials', [])}
            if (snapshot.get('event') != 'silence_due' or snapshot.get('route_variant') != ALI
                    or offered != [_view(first)] or not _daily_allowed(row, bundle, snapshot.get('profile'))
                    or any(ALI not in offered_media.get(k, {}).get('routes', [])
                           or offered_media[k].get('content_type') != 'image' for k in PICTURES)
                    or any(offered_media.get(k, {}).get(field) != materials[k].get(field)
                           for k in PICTURES for field in ('media_id', 'media_hash'))):
                raise DecisionContractError('ali_campaign_changed')
    elif len(messages) == 1 and not any(
            messages[0].get(k) for k in ('asset_keys', 'script_id', 'material_rule_id')):
        return
    decision['messages'] = [{**messages[0], 'asset_keys': [], 'text': '', 'script_id': '',
                             'material_rule_id': first['id']}]
    return first if first['id'] == RULE else None


def _complete_plan(parts):
    return (len(parts) == 5
            and [p.get('content_type') for p in parts] == ['text', 'image', 'text', 'image', 'text']
            and [p.get('content') for p in parts[::2]] == CAPTIONS
            and [p.get('asset_key') for p in parts] == [None, PICTURES[0], None, PICTURES[1], None])


def render(db, tenant, series, add, parts):
    """Keep the normal resolver and deduplicator. Sending a partial article is unsafe."""
    try:
        for index, caption in enumerate(series['kora_captions']):
            add(caption, PICTURES[index:index + 1], route_hint=ALI)
    except (OSError, ValueError) as exc:
        raise DecisionContractError('ali_campaign_incomplete') from exc
    if (not _complete_plan(parts) or len(split_parts(parts)) != 5
            or not _approved_bindings(db, tenant, parts[1::2])):
        raise DecisionContractError('ali_campaign_incomplete')
    digest = rule_digest(series)
    for part in parts:
        part.update(material_rule_id=RULE, material_rule_digest=digest, kora_series=True)
    parts[-1]['question_topic'] = 'concern'
    return parts


def revoked(db, row, part, bundle):
    """Recheck the entire article before each submission, including text."""
    if not _daily_allowed(row, bundle) or not part.get('proactive') or not part.get('plan_id'):
        return True
    rules = [r for r in bundle.get('material_rules', []) if r.get('id') == RULE]
    if (len(rules) != 1 or rules[0].get('kora_captions') != CAPTIONS
            or not any(r['id'] == RULE for r in eligible_rules(
                bundle, [], ALI, conversation_labels(db, row), 'silence_due', [], row.memory))):
        return True
    digest = rule_digest(rules[0])
    plan = [m for m in row.messages if m.get('plan_id') == part['plan_id']]
    if (not _complete_plan(plan) or any(
            not p.get('kora_series') or p.get('material_rule_id') != RULE
            or p.get('material_rule_digest') != digest or p.get('status') not in DELIVERED | {'draft'}
            for p in plan)):
        return True
    tenant = material_library.tenant_for_session(db, row)
    if tenant is None:
        return True
    try:
        # The resolver refreshes catalog rows. Recheck the approval flags
        # against those rows, including the image scheduled after this text.
        resolved = material_library.resolve_materials(db, PICTURES, ALI, tenant)
    except (OSError, ValueError):
        return True
    return (len(resolved) != 2 or not _approved_bindings(db, tenant, plan[1::2])
            or any(current.get(k) != queued[k] for current, queued in zip(resolved, plan[1::2])
                   for k in ('asset_key', 'media_hash', 'media_id')))


def cancel_revoked(row, part, value):
    row.messages = [{**m, 'status': 'cancelled', 'cancel_reason': 'ali_campaign_revoked'}
                    if m.get('plan_id') == part.get('plan_id') and m.get('status') == 'draft' else m
                    for m in row.messages]
    value.update(delivery_kind=None, delivery_due_at=None, next_check_at=None, next_check_minutes=None,
                 followup_skip_reason='ali_campaign_revoked')
