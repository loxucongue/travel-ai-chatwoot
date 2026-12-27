"""Recover authorized material choices and recheck their bindings at delivery."""
import json

from app.reception_v3 import ali_campaign, alternative_followup, markets, post_quote, route_followup
from app.reception_v3.ali_introduction import ROUTE as ALI
from app.reception_v3.contact_policy import DELIVERED, can_follow_up, is_invitation
from app.reception_v3.material_rules import conversation_labels, eligible_rules, rule_digest, selected_asset
from app.reception_v3.message_chunks import split_parts
from app.reception_v3.message_references import scripts
from app.reception_v3.route_choice import rejects_current_route
from app.reception_v3.route_understanding import DecisionContractError


DIAGRAM = ali_campaign.PICTURES[0]
DIAGRAM_RULE = ALI + '.kora'


def _picture_keys(materials, pictures):
    """An alias cannot bypass the source file's restrictions or repeat a sent image."""
    hashes = {ali_campaign.PICTURE_HASHES[k] for k in pictures}
    ids = {materials.get(k, {}).get('media_id') for k in pictures} - {None, '', 0}
    return set(pictures) | {key for key, item in materials.items()
                           if item.get('media_hash') in hashes or item.get('media_id') in ids}


def _answer_group(bundle):
    """Use the current customer caption. An operator's own rule always takes precedence."""
    spec = bundle.get('routes', {}).get(ALI, {})
    group = spec.get('groups', {}).get('kora', {})
    if ('kora' in spec.get('introduction_sequence', []) and group.get('audience') == 'customer'
            and group.get('initial_delivery') is not False
            and group.get('text') and not any(r.get('id') == DIAGRAM_RULE for r in bundle.get('material_rules', []))):
        return dict(id=DIAGRAM_RULE, purpose='reply', enabled=True, route_variants=[ALI], any_labels=[],
                    name='兩天精華轉山路線圖', scenario='解說第7、8天轉山走法、頭尾接駁或客人要補看這張圖。',
                    approved_text=group['text'], asset_keys=[DIAGRAM])


def _answer_diagram(db, row, bundle, materials, *, exclude=None):
    """Only the reviewed two-day map is also authorized as a standalone answer."""
    from app.reception_v3 import consultation, service

    if row.controls.get('route_variant') != ALI or not (group := _answer_group(bundle)):
        return
    route = bundle['routes'][ALI]
    policy = route.get('followup_policy') or {}
    value, profile = service.state(row), row.memory or {}
    image = materials.get(DIAGRAM, {})
    if (bundle.get('market') or row.controls.get('market_preview') or not policy.get('enabled')
            or policy.get('daily_sequence', [])[:1] != ['followup_kora']
            or row.controls.get('human')
            or (row.controls.get('human_followup') or {}).get('enabled')
            or any(value.get(k) for k in ('opt_out', 'handoff', 'human_followup', 'lead_assist',
                                          'handoff_after_plan', 'group_advisor_pending'))
            or profile.get('discussion_route') not in ('', None, ALI) or rejects_current_route(ALI, profile)
            or markets.reply_locale(bundle, profile) != 'zh-Hant'
            or image.get('media_hash') != ali_campaign.PICTURE_HASHES[DIAGRAM]
            or image.get('review_state', 'approved') != 'approved' or image.get('live_approved', True) is not True
            or not image.get('media_id') or image.get('content_type') != 'image'
            or ALI not in image.get('routes', [])):
        return
    latest = next((m for m in reversed(row.messages) if m.get('direction') == 'incoming'
                   and not m.get('private')), {})
    if latest.get('status') == 'withdrawn' or not consultation.source([latest], latest.get('id'), 'incoming'):
        return
    aliases = _picture_keys(materials, [DIAGRAM])
    if any(m.get('direction') == 'outgoing' and not m.get('private')
           and (exclude is None or m.get('id') != exclude)
           and m.get('status') in DELIVERED | {'draft', 'submitting', 'submission_unknown', 'unknown'}
           and (m.get('asset_key') in aliases or m.get('media_hash') == image['media_hash']
                or m.get('media_id') == image['media_id']) for m in row.messages):
        return
    rules = [r for r in bundle.get('material_rules', []) if r.get('id') == ali_campaign.RULE]
    if len(rules) != 1:
        return
    rule, = rules
    if (not rule.get('enabled') or rule.get('purpose') != 'followup' or rule.get('route_variants') != [ALI]
            or rule.get('asset_keys') != ali_campaign.PICTURES or rule.get('kora_captions') != ali_campaign.CAPTIONS
            or rule.get('approved_text') != ali_campaign.CAPTIONS[0]
            or rule.get('any_labels') and not set(rule['any_labels']).intersection(conversation_labels(db, row))):
        return
    tenant = service.tenant_for_session(db, row)
    if tenant is None:
        return
    try:
        photo, = service.resolve_materials(db, [DIAGRAM], ALI, tenant)
    except (OSError, ValueError, KeyError):
        # A catalog row without its required file-family metadata is unusable.
        return
    if (photo.get('asset_key') == DIAGRAM and photo.get('route_variant') == ALI
            and all(photo.get(k) == image[k] for k in ('content_type', 'media_id', 'media_hash'))
            and _approved_media(db, row, ALI, [photo])):
        return {**photo, 'content': '', 'recovered_for_route': ALI,
                'answer_diagram': dict(message_id=latest['id'], revision=rule_digest([rule, group]),
                                       tenant_id=tenant, media_id=image['media_id'])}


def answer_context(db, row, context):
    """Keep the follow-up series out of direct choices, except for a verified map."""
    from app.reception_v3.consultation import source

    if context.get('event') != 'customer_message' or context['skills'].get('market'):
        return
    materials = {m['key']: m for m in context['available_materials']}
    reserved = _picture_keys(materials, ali_campaign.PICTURES)
    if any(rule.get('kora_captions') for rule in context['skills'].get('material_rules', [])):
        reserved.add(ali_campaign.OLD_KEY)
    photo = _answer_diagram(db, row, context['skills'], materials)
    if photo and source(context.get('buffered_questions', []), photo['answer_diagram']['message_id'], 'incoming'):
        context['answer_diagram'] = photo['answer_diagram']
        context['material_rules'].append(_answer_group(context['skills']))
        reserved.discard(DIAGRAM)
    context['available_materials'] = [m for m in context['available_materials'] if m['key'] not in reserved]


def _diagram_reply(message):
    return (_compatible(message, ALI) and message.get('script_id') in (None, '', 'kora')
            and not message.get('budget'))


def select_diagram(db, row, bundle, decision, route, materials, context):
    """The model chooses a diagram or its approved group. Never infer intent from words."""
    if bundle.get('market') or route != ALI or not context or context.get('event') != 'customer_message':
        return
    selected = None
    reserved = _picture_keys(materials, ali_campaign.PICTURES)
    for index, message in enumerate(decision['messages']):
        keys = message['asset_keys']
        if message.get('material_rule_id') == DIAGRAM_RULE and context.get('answer_diagram'):
            group = _answer_group(bundle)
            offered = [r for r in context.get('material_rules', []) if r.get('id') == DIAGRAM_RULE]
            if keys or not group or offered != [group] or message.get('script_id') or not _compatible(message, ALI):
                raise DecisionContractError('material_rule_not_eligible')
            message.update(material_rule_id='', text=message['text'] or group['approved_text'])
        elif keys and reserved.intersection(keys):
            if keys != [DIAGRAM] or message.get('material_rule_id'):
                raise DecisionContractError('ali_campaign_invalid_reference')
            message['asset_keys'] = []
        else:
            continue
        if selected is None and _diagram_reply(message) and message.get('include_itinerary', True):
            selected = index
    if (selected is None or not context.get('answer_diagram') or decision['action'] != 'reply'
            or decision.get('substantive_reply') is False or decision.get('route_choice') == 'recommend'
            or any(decision.get(k) for k in ('opt_out', 'notify_contact', 'start_introduction',
                                              'reference_introduction_route', 'await_customer'))
            or any(m.get('route') not in ('', None, ALI) or m.get('alternative_offer_route')
                   for m in decision['messages'])
            or markets.reply_locale(bundle, row.memory, decision.get('profile')) != 'zh-Hant'
            or not _unchanged_media(DIAGRAM, ALI, context.get('available_materials', []), materials)):
        return
    photo = _answer_diagram(db, row, bundle, materials)
    if photo and photo['answer_diagram'] == context['answer_diagram']:
        return selected, photo


def _configured(context):
    bundle = context.get('skills', {})
    return (context.get('event') == 'silence_due' and not bundle.get('market')
            and markets.has_copy(bundle, markets.reply_locale(bundle, context.get('profile')))
            and bundle.get('silence', {}).get('material_selection') == 'configured_rules'
            and not alternative_followup.task(context) and not post_quote.due(context))


def output_guidance(context, current):
    """Hide image keys from the model without narrowing the authorization snapshot."""
    diagram = current.pop('answer_diagram', None)
    if (context.get('event') == 'customer_message' and context.get('route_variant') == ALI
            and not context['skills'].get('market')):
        if diagram:
            return ('本輪解說兩天精華轉山、走法、接駁或客人索取這張圖時，優先在對應答覆選用'
                    f' material_rule_id="{DIAGRAM_RULE}"。只要文字時不選。'
                    '文字可獨立閱讀，不預告發圖，不另發跟進文章。')
        return '若問兩天轉山路線，本輪沒有可補發的對應圖。只用文字說明，不承諾發圖或改拿全程地圖、風景照代替。'
    if not _configured(context):
        return ''
    current['material_rules'] = [
        {**{k: v for k, v in rule.items() if k not in ('asset_keys', 'kora_captions')},
         'available_image_count': len(rule['asset_keys'])} for rule in context.get('material_rules', [])]
    return ('若選用跟進素材，只填一個本輪material_rules中的完整id到messages[0].material_rule_id，'
            'script_id留空，asset_keys=[]。系統按規則配圖，available_image_count=0時不承諾有圖。'
            '沿用核准原文可省略text。無合適素材可依任務純文字互動或wait。參考行程圖按專屬任務處理。'
            + ('依route_followup選下一階段，填頂層followup_checkpoint。' if current.get('route_followup') else ''))


def repair_hint(exc, context):
    code = str(exc).partition(':')[0]
    if code == 'answer_diagram_unavailable':
        return '這張轉山圖無法按目前的方式交付。保留客人問題，改用可獨立閱讀的文字回答，勿承諾發圖或以其他圖片替代。'
    if code not in ('followup_requires_material_rule', 'followup_cross_route_script'):
        return ''
    return (f'{code}。保留原任务，跟进素材只选一个本轮material_rules.id，'
            '填 messages[0].material_rule_id，script_id留空，asset_keys=[]。不混入其他线路、报价、邀联。'
            '若有专属跟进配置，按配置填写顶层followup_checkpoint。无合适素材可纯文字互动或wait。可用ID='
            + json.dumps([r['id'] for r in context.get('material_rules', [])], ensure_ascii=False))


def _compatible(message, route):
    return (message.get('route') in ('', route) and message.get('purpose') == 'reply'
            and not is_invitation(message) and not (message.get('script_id') or '').strip().startswith('price')
            and not any(message.get(k) for k in ('quote_options', 'is_trip_quote',
                                                'alternative_offer_route', 'alternative_source_message_id')))


def _matches(messages, route, rules):
    """Each suggestion must independently identify exactly one eligible topic."""
    if not messages or not route or route == ALI:
        return []
    candidates = [r for r in rules if r.get('enabled') and r.get('purpose') in ('followup', 'both')
                  and route in r.get('route_variants', []) and not r.get('kora_captions')
                  and r.get('approved_text', '').strip()]
    choices = []
    for message in messages:
        keys = message.get('asset_keys', [])
        text = (message.get('text') or '').strip()
        rid = (message.get('material_rule_id') or '').strip()
        script = (message.get('script_id') or '').strip()
        ref = rid or script
        if (not _compatible(message, route) or len(keys) > 1 or rid and script and rid != script
                or not (ref or keys and text)):
            return []
        matches = [r for r in candidates if (not ref or ref == r['id'])
                   and (not keys or keys[0] in r['asset_keys'])
                   and (not text or text == r['approved_text'].strip())]
        if len(matches) != 1:
            return []
        choices.append(matches[0])
    return choices


def _implicit_script_check(messages, bundle, route):
    # Unqualified scripts must not borrow another product's unique namespace.
    for message in messages:
        ref = message.get('script_id')
        if (ref and not message.get('route') and not ref.startswith('price')
                and ref not in scripts(bundle, route)
                and any(ref in scripts(bundle, other) for other in bundle['routes'] if other != route)):
            raise DecisionContractError('followup_cross_route_script')


def _legacy_selection(messages, bundle, rules):
    ids = {r['id'] for r in bundle.get('material_rules', [])} | set(rules)
    return any(m.get('asset_keys') or m.get('script_id') in ids for m in messages)


def reference_view(decision, context):
    """Return a reference-check view only. Service still validates the unmodified decision."""
    if (decision['action'] == 'reply' and context.get('event') == 'customer_message'
            and context.get('route_variant') == ALI and not context['skills'].get('market')):
        for message in decision['messages']:
            keys = message.get('asset_keys') or []
            rule = message.get('material_rule_id')
            if rule == DIAGRAM_RULE and not any(r['id'] == rule for r in context.get('material_rules', [])):
                raise DecisionContractError('answer_diagram_unavailable')
            if set(ali_campaign.PICTURES).intersection(keys) and (
                    not context.get('answer_diagram') or keys != [DIAGRAM] or rule or not _diagram_reply(message)):
                raise DecisionContractError('answer_diagram_unavailable')
    if (decision['action'] != 'reply' or not _configured(context)
            or route_followup.reference_preview_allowed(context, decision)):
        return decision
    bundle, route = context['skills'], context.get('route_variant', '')
    messages = decision['messages']
    offered = context.get('material_rules', [])
    rules = {r['id']: r for r in offered}
    series = {r['id'] for r in bundle.get('material_rules', []) if r.get('kora_captions')}
    aliases, campaign = {}, False
    if series:
        aliases = ali_campaign.topic_refs(bundle)
        campaign = any(ali_campaign.series_reference(m, aliases, route) for m in messages)
    legacy = _legacy_selection(messages, bundle, rules)
    if not legacy and not campaign and not any(m.get('material_rule_id') for m in messages):
        if route and decision['route_choice'] == 'unchanged':
            _implicit_script_check(messages, bundle, route)
        return decision
    if (decision['route_choice'] != 'unchanged' or decision['route_variant'] not in ('', route)
            or route not in bundle['routes'] or any(not _compatible(m, route) for m in messages)
            or route_followup.validation_error(decision, context)):
        raise DecisionContractError('followup_requires_material_rule')
    if route == ALI and series and decision['followup_checkpoint'] == 'daily':
        eligible = {k: ({**r, 'kora_captions': True} if k in series else r) for k, r in rules.items()}
        matched = ali_campaign.approved_topics(messages, bundle, eligible)
    else:
        matched = _matches(messages, route, offered)
    if matched:
        return {**decision, 'messages': [
            {**m, 'script_id': ''} if m['script_id'] in rules or m['script_id'] in aliases else m
            for m in messages]}
    if campaign or legacy or any(m['material_rule_id'] and (
            m['material_rule_id'] not in rules or m['script_id']) for m in messages):
        raise DecisionContractError('followup_requires_material_rule')
    # A normal rule ID with a custom caption retains its original delivery contract.
    return decision


def _allowed(row, route, profile):
    value = row.controls.get('v3', {})
    return (can_follow_up(value, profile) and not row.controls.get('human')
            and not row.controls.get('market_preview') and row.controls.get('route_variant') == route
            and not (row.controls.get('human_followup') or {}).get('enabled')
            and not profile.get('contact_capture_declined')
            and profile.get('contact_status') not in ('declined', 'deferred')
            and not rejects_current_route(route, profile)
            and value.get('intake_status') not in ('waiting', 'sending')
            and value.get('delivery_kind') not in ('intake', 'introduction', 'large_party')
            and not any(value.get(k) for k in ('post_quote_pending', 'alternative_pending',
                                               'group_advisor_pending', 'handoff_after_plan')))


def _enabled(row, bundle, route):
    silence = bundle.get('silence', {})
    return (route in bundle['routes'] and not bundle.get('market') and silence.get('enabled')
            and silence.get('material_selection') == 'configured_rules'
            and (row.environment != 'live' or silence.get('live_enabled'))
            and markets.has_copy(bundle, markets.reply_locale(bundle, row.memory)))


def _unchanged_media(key, route, offered, materials):
    matches = [m for m in offered if m.get('key') == key]
    current = materials.get(key, {})
    return (len(matches) == 1 and route in matches[0].get('routes', [])
            and matches[0].get('content_type') == 'image'
            and all(current.get(f) and current[f] == matches[0].get(f) for f in ('media_hash', 'media_id')))


def prepare(row, bundle, decision, route, content_route, rules, materials, context):
    """Canonicalize a legacy selection only on the executor's private decision copy."""
    if route == ALI or bundle.get('market'):
        return None
    messages = decision['messages']
    if not _legacy_selection(messages, bundle, rules):
        if route and decision['route_choice'] == 'unchanged':
            _implicit_script_check(messages, bundle, route)
        return None
    if (not context or not _configured(context) or context.get('route_variant') != route
            or not _enabled(row, context['skills'], route)
            or decision['action'] != 'reply' or decision['route_choice'] != 'unchanged' or content_route != route
            or not _enabled(row, bundle, route)
            or not all(_allowed(row, route, p or {}) for p in (
                context.get('profile'), row.memory, decision.get('profile')))
            or not markets.has_copy(bundle, markets.reply_locale(bundle, row.memory, decision.get('profile')))
            or (decision.get('lead_review') or {}).get('contact_status') in ('provided', 'declined', 'deferred')
            or any(decision.get(k) for k in ('notify_contact', 'opt_out', 'interrupt', 'start_introduction',
                'stop_followup', 'followup_topic', 'reference_introduction_route', 'await_customer'))
            or any(m.get('direction') == 'outgoing' and m.get('status') in
                   ('draft', 'submitting', 'submission_unknown', 'unknown') for m in row.messages)):
        raise DecisionContractError('followup_requires_material_rule')
    choices = _matches(messages, route, rules.values())
    if (not choices or choices != _matches(messages, route, context.get('material_rules', []))
            or any(not _unchanged_media(k, route, context.get('available_materials', []), materials)
                   for choice in choices for k in choice['asset_keys'])):
        raise DecisionContractError('followup_requires_material_rule')
    first = choices[0]['id']
    decision['messages'] = [{**messages[0], 'material_rule_id': first, 'script_id': '', 'asset_keys': [], 'text': ''}]
    return first


def _approved_media(db, row, route, parts):
    from app.material_library import catalog_assets
    from app.reception_v3.service import resolve_materials, tenant_for_session

    photos = [p for p in parts if p.get('content_type') == 'image']
    if not photos:
        return True
    tenant = tenant_for_session(db, row)
    if len(photos) != 1 or tenant is None:
        return False
    photo, = photos
    if photo.get('plan_id'):
        # StoredMedia may change after rendering without changing the approved alias.
        try:
            current, = resolve_materials(db, [photo['asset_key']], route, tenant)
        except (OSError, ValueError):
            return False
        if any(current.get(k) != photo.get(k) for k in ('asset_key', 'media_id', 'media_hash', 'content_type')):
            return False
    matches = [a for a in catalog_assets(db, tenant) if a.asset_key == photo.get('asset_key')]
    if len(matches) != 1:
        return False
    asset, = matches
    meta = asset.metadata_json or {}
    return (asset.available and meta.get('review_state') == 'approved' and meta.get('live_approved') is True
            and route in meta.get('route_variants', [])
            and bool(photo.get('media_hash')) and asset.file_hash == photo['media_hash']
            and bool(photo.get('media_id')) and meta.get('stored_media_id') == photo['media_id'])


def verify_parts(db, row, route, rule, bundle, parts, delivered, materials):
    expected = selected_asset(rule, row.id, row.generation)
    original = next(r for r in bundle['material_rules'] if r['id'] == rule['id'])
    seen = {m['content'].strip() for m in delivered if m.get('content')}
    if (not parts or any(p.get('material_rule_id') != rule['id'] for p in parts)
            or parts[0].get('content') != rule['approved_text']
            or any(p['content'].strip() in seen for p in split_parts(parts[:1]))
            or len(parts) != 1 + len(expected) or [p.get('asset_key') for p in parts[1:]] != expected
            or any(p.get('content_type') != 'image' or any(
                p.get(k) != materials[p['asset_key']].get(k) for k in ('media_id', 'media_hash'))
                for p in parts[1:])
            or bool(original['asset_keys']) != bool(expected)
            or not _approved_media(db, row, route, parts)):
        raise DecisionContractError('followup_material_unavailable')
    for part in parts:
        part['recovered_for_route'] = route


def skip_revoked(db, row, part):
    """Revalidate all remaining parts before each send, including the first caption."""
    from app.reception_v3 import service

    route = part['recovered_for_route']
    if part.get('answer_diagram'):
        bundle = markets.for_session(db, row, service.compile_skills(db))
        materials = {m['key']: m for m in service.candidate_materials(db, service.tenant_for_session(db, row))}
        current = _answer_diagram(db, row, bundle, materials, exclude=part['id'])
        if (current and not part.get('proactive') and part.get('v3_kind') == 'reply'
                and part.get('plan_id') == service.state(row).get('delivery_plan_id')
                and all(part.get(k) == current[k] for k in ('asset_key', 'media_id', 'media_hash', 'content_type',
                                                            'route_variant', 'recovered_for_route', 'answer_diagram'))):
            return False
        # Only the optional attachment has expired. Preserve the answer and any
        # independent messages, and finish the reply clock if this was last.
        service.complete_delivery(row, part['id'], 'cancelled')
        row.messages = [{**{k: v for k, v in m.items() if k != 'confirmed_at'}, 'cancel_reason': 'answer_diagram_revoked'}
                        if m.get('id') == part['id'] else m for m in row.messages]
        return True
    plan = [m for m in row.messages if m.get('plan_id') == part.get('plan_id')]
    if _allowed(row, route, row.memory or {}):
        bundle = markets.for_session(db, row, service.compile_skills(db))
        rules = eligible_rules(bundle, [], route, conversation_labels(db, row), 'silence_due', [], row.memory)
        allowed = any(r['id'] == part.get('material_rule_id') for r in rules)
        original = next((r for r in bundle.get('material_rules', []) if r['id'] == part.get('material_rule_id')), None)
        if (allowed and _enabled(row, bundle, route) and rule_digest(original) == part.get('material_rule_digest')
                and bool(original['asset_keys']) == any(p.get('content_type') == 'image' for p in plan)
                and all(not p.get('asset_key') or p['asset_key'] in original['asset_keys'] for p in plan)
                and _approved_media(db, row, route, plan)):
            return False
    row.messages = [{**m, 'status': 'cancelled', 'cancel_reason': 'recovered_material_revoked'}
                    if m.get('plan_id') == part.get('plan_id') and m.get('status') == 'draft' else m
                    for m in row.messages]
    value = service.state(row)
    value.update(delivery_kind=None, delivery_due_at=None, next_check_at=None,
                 next_check_minutes=None, followup_skip_reason='recovered_material_revoked')
    service.save(row, value)
    return True
