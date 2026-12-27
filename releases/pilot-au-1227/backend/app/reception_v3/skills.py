"""Compile current configuration into a complete route Skill, without V2 rules."""
import hashlib
import json
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
import re
from zoneinfo import ZoneInfo

import yaml

from app.reception_config import get_reception_configuration
from app.reception_v3 import ali_campaign, ali_introduction, ali_knowledge
from app.reception_v3.route_choice import PEACH_ROUTES, ROUTE_DAYS
from app.reception_v3.travel_dates import calculate_travel_window
from app.route_packages import ROUTES, PACKAGE_ROOT, ensure_route_packages_current


# Legacy Taiwan ad variants, indexed separately from choice aliases. A
# published title can supply a read-only topic, never an intake instruction.
CAMPAIGN_TITLES = {
    'peach_11d_2027': ['3~4月「上珠峰+西藏桃花節11日」'],
    'peach_9d_2027': ['【西藏林芝桃花節不上珠峰 ９日】'],
}


def service_knowledge():
    return json.loads((PACKAGE_ROOT.parent / 'service-knowledge/service-knowledge.json').read_text(encoding='utf-8'))


def effective_price_scripts(scripts, now=None, offer=None):
    """Render validity in code; a previously issued offer never rolls forward."""
    today = (now or datetime.now(ZoneInfo('Asia/Taipei'))).astimezone(ZoneInfo('Asia/Taipei')).date().isoformat()
    result = deepcopy(scripts)
    for script in result:
        if script.get('id') == 'price' and script.get('valid_for_days'):
            promise = offer or {'first_quoted_on': today, 'valid_until': (
                datetime.fromisoformat(today) + timedelta(days=script['valid_for_days'])).date().isoformat()}
            expired = today > promise['valid_until']
            deadline = datetime.fromisoformat(promise['valid_until']).strftime('%Y/%m/%d')
            script['answer_text'] = script['fallback_text'] if expired else script['answer_text'].replace('{offer_deadline}', deadline)
            script['quote_offer'] = deepcopy(promise)
            script['usage_note'] = (script.get('usage_note', '') + '\n使用本次报价原文。截止日由系统按首次报价计算，同一客户固定；过期用标准价，不重新延长。').strip()
            continue
        if script.get('id') != 'price' or not script.get('valid_until'):
            continue
        if today > script['valid_until'] or today < (script.get('valid_from') or '0001-01-01'):
            script['answer_text'] = script['fallback_text']
        script['usage_note'] = (script.get('usage_note', '') + '\n本次生效报价如下。只报本线路，原样使用；不得根据历史回复延长活动或使用过期价格。').strip()
    return result


def compile_skills(db, now=None, *, route_ids=None):
    """Compile fresh source data. A projection can narrow, never enable, a route."""
    ensure_route_packages_current()
    config = get_reception_configuration(db)
    service = service_knowledge()
    common_scripts = {s['id']: {
        'id': s['id'], 'name': s['name'], 'text': s['answer_text'], 'enabled': True,
        'fact_ids': list(s.get('fact_ids', [])),
        'scenario': json.dumps({'适用': s.get('positive_examples', []),
                               '不适用': s.get('negative_examples', [])}, ensure_ascii=False),
    } for s in service.get('fixed_answers', []) if s.get('status') == 'active'}
    # An operator override, including a disabled script, wins by ID.
    common_scripts.update({s['id']: deepcopy(s) for s in config.get('common_scripts', [])})
    routes = {}
    for key, route in ROUTES.items():
        if key not in config['routing']['enabled_route_variants'] or (route_ids is not None and key not in route_ids):
            continue
        routes[key] = {
            'name': route['name'], 'aliases': list(dict.fromkeys(filter(None, [
                *route.get('selection_aliases', []), route.get('selection_title', ''),
                route.get('default_entry_message', '')]))),
            'facts': deepcopy(route['knowledge_facts']),
            'advertising_titles': list(route.get('advertising_titles', CAMPAIGN_TITLES.get(key, []))),
            'guidance': route.get('ai_guidance', ''),
            'routing_guidance': route.get('routing_guidance', ''),
            'followup_policy': deepcopy(route.get('followup_policy')),
            'intake': deepcopy(route.get('intake')),
            'entry_comparison': deepcopy(route.get('entry_comparison')),
            'seasonal_pricing': deepcopy(route.get('seasonal_pricing')),
            'departure_availability': deepcopy(route.get('departure_availability')),
            'large_party': deepcopy(route.get('large_party')),
            'profile_labels': deepcopy(route.get('profile_labels', {})),
            'opening_text_in_introduction': route.get('opening_text_in_introduction', False),
            'scripts': [{k: deepcopy(s[k]) for k in ('id', 'name', 'answer_text', 'asset_ids',
                         'positive_examples', 'negative_examples', 'party_size_min', 'party_size_max',
                         'topics', 'fact_ids', 'source_ref', 'usage_note', 'status', 'quote_offer', 'answer_scope') if k in s}
                        for s in effective_price_scripts(route.get('fixed_answers', []), now) if s.get('status') == 'active'],
            'groups': deepcopy(route['groups']),
            'introduction_sequence': [k for k in route['introduction_sequence']
                                      if route['groups'][k].get('initial_delivery')],
            'switch_introduction_sequence': deepcopy(route.get('switch_introduction_sequence')),
            'interval_seconds': route['initial_delivery_interval_seconds'],
            'version': route['package_version'],
            'quote_policy': next((deepcopy(s) for s in route.get('fixed_answers', [])
                                  if s.get('id') == 'price' and s.get('valid_for_days') and s.get('status') == 'active'), None),
        }
        if key == ali_introduction.ROUTE:
            ali_knowledge.enrich(routes[key])
            ali_introduction.prepare(routes[key])
        from app.reception_v3.seasonal_quotes import apply_group_price_scripts
        apply_group_price_scripts(routes[key])
        if route.get('party_pricing'):
            from app.reception_v3.party_quotes import apply_price_scripts
            routes[key]['party_pricing'] = deepcopy(route['party_pricing'])
            routes[key]['party_pricing_enabled'] = any(s['id'] == 'price' for s in routes[key]['scripts'])
            # Preserve the pricing inputs before effective scripts replace the
            # original price answer and personalize its deadline.
            source = next((a for a in route.get('fixed_answers', []) if a['id'] == 'price'), {})
            routes[key]['price_terms'] = {
                k: source[k] for k in ('answer_text', 'party_size_min', 'party_size_max', 'valid_from',
                                       'valid_until', 'valid_for_days', 'fallback_text', 'usage_note')
                if source.get(k) is not None
            }
            apply_price_scripts(routes[key])
        price = next((s for s in routes[key]['scripts'] if s['id'] == 'price'), None)
        if price:
            routes[key]['facts'].append({'id': key + '.current_quote', 'text': '本轮当前有效报价（优先于历史价格）：\n' + price['answer_text']})
            for group in ('price_reference', 'price_deferral'):
                if group in routes[key]['groups']:
                    routes[key]['groups'][group]['text'] = price['answer_text']
    if any(r.get('seasonal_pricing') for r in routes.values()):
        for route in routes.values():
            route['aliases'] = [a for a in route['aliases'] if a not in ('有珠峰的', '包含珠峰')]
    bundle = {'routes': routes, 'common_scripts': list(common_scripts.values()),
              'material_rules': deepcopy(config.get('material_rules', [])),
              'service_knowledge': {'version': service['knowledge_version'], 'facts': service['facts']},
              'reply': config['reply'], 'intake': config['intake'], 'silence': {k: v for k, v in config['silence'].items()
                                                  if not k.startswith('v2_')},
              'interaction_followup': deepcopy(service.get('interaction_followup', {})),
              'lead_capture': config['lead_capture'], 'routing': config['routing'], 'handoff': config['handoff']}
    ali_campaign.configure(bundle)
    from app.reception_v3.message_references import publish_group_references
    from app.reception_v3.reference_cards import publish
    for route_id, spec in routes.items():
        publish_group_references(spec)
        publish(route_id, spec)
    bundle['digest'] = hashlib.sha256(json.dumps(bundle, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return bundle


SKILL_ROOT = Path(__file__).with_name('skills')


# Only migrate known retired source lines for the original products. A package
# version also changes for a rename or reorder. An edited line has a different
# digest and stays visible for review. Never remap scripts or customer replies.
_PRIVATE_DATE_ROUTES = {'peach_9d_2027', 'peach_11d_2027', 'tibet_essence_8d', 'tibet_overview_10d'}
_PRIVATE_DATE_LINE = '83632be2970aa50cd7fea1e2681e98c4b4dc8335f29ea533ee707e0cb3554807'
_PEACH_INTRO_LINE = '030b811337b76548c778fd036a898e145abd2e5079369a89bbc5ab4f0e3dd665'


# Retire only audited historical instructions. Operator changes to a source
# paragraph stay visible and are flagged in the release audit.
_REGULAR_GUIDANCE = {
    'tibet_essence_8d': '00c2fe461e9f85864fa75e75c8ef18527950f3e2f2214e86761e07304701c9ba',
    'tibet_overview_10d': '3f3b0c6b94928d1ecc2c4a564849f8e88d92c32154e56bc1effbb07556c81939',
}
_LEGACY_WINTER = 'b68160e456f67412f56f64088f882e7d42ef9a7d0c489941beae641b300ad76b'


def _route_guidance(route_id, route):
    text = route['guidance']
    if route_id not in _PRIVATE_DATE_ROUTES:
        return text
    policy = route.get('large_party') or {}
    notify = policy.get('enabled') and policy.get('notify_then_followup')
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        digest = hashlib.sha256(line.rstrip('\r\n').encode()).hexdigest()
        if digest == _REGULAR_GUIDANCE.get(route_id):
            # Winter availability and reference prices now come from the active catalog.
            line = line.replace('，未知日期先問', '').replace('冬遊未啟用，不能套常規線。', '')
            if notify:
                line = line.replace('7人以上、包團、不到30天出發、只能長假需特殊報價時靜默轉人工。',
                                    '辦證期限不足或限定長假需特殊報價時靜默轉人工。')
            lines[i] = line
        elif route_id in _REGULAR_GUIDANCE and digest == _LEGACY_WINTER:
            # Preserve the independent supplement and timing guidance.
            lines[i] = line[line.index('4位獨立成團加價'):]
        elif digest == _PRIVATE_DATE_LINE:
            lines[i] = line.replace('；4位以上若明確選擇和其他旅客拼團，仍按拼團定班', '')
        elif route_id in PEACH_ROUTES and digest == _PEACH_INTRO_LINE:
            lines[i] = line.replace('，再回答期间的问题', '')
    return ''.join(lines)


def _special_departure_view(route):
    """Keep dated exceptions discoverable without offering their prices as route-wide fares."""
    pricing = route.get('seasonal_pricing') or {}
    specials = pricing.get('special_departures') or []
    if not specials:
        return route
    # Only project the model input. Quoting and delivery use the original bundle.
    dates = [{k: v for k, v in item.items() if k not in ('price_cny', 'source_ref')}
             for item in specials]
    by_script = {item['script_id']: item for item in specials}
    scripts = []
    for script in route.get('scripts', []):
        item = by_script.get(script['id'])
        if item:
            script = {**script, 'answer_text': (
                f"仅限 {item['date']} 当日。用 get_departure_quote 核对指定日期，"
                "仅在 quoted 返回本 script_id 时引用，金额按核价结果。")}
        scripts.append(script)

    # Legacy facts lack a script ID. Match one local source, date and amount,
    # keeping any operator additions and all other facts from the same source.
    facts = []
    for fact in route.get('facts', []):
        text = fact.get('text', '')
        matches = [item for item in specials if item.get('source_ref')
                   and item['source_ref'] == fact.get('source_ref') and item['date'] in text]
        if len(matches) == 1:
            amount = matches[0]['price_cny']
            fare = rf'(?:人民幣|人民币|CNY|¥|￥)\s*(?:{amount:,}|{amount})\s*元[/／]人'
            if len(re.findall(fare, text)) == 1:
                fact = {**fact, 'text': re.sub(fare, '每人团费按当日核价结果', text)}
        facts.append(fact)
    return {**route, 'seasonal_pricing': {**pricing, 'special_departures': dates},
            'scripts': scripts, 'facts': facts}


def _condition_labels(fact):
    """Only show reviewed labels, never turn legacy match predicates into instructions."""
    return list(dict.fromkeys(c['label'] for key in ('answer_conditions', 'answer_requirements')
                              for c in fact.get(key, []) if c.get('label')))


# Source authority, not customer intent. A public help article describes the
# business, not this traveller, the particular payment or a booking receipt.
_MODULE_SCOPE = {
    'brand_and_identity': '品牌和服务身份，不证明在岗人员的籍贯、雇佣关系或真人在线。',
    'official_contact': '可介绍已公布的渠道，不能鉴定客户所见名片、号码或收款人真伪。',
    'booking_payment_and_changes': '通用付款说明。以本团报价及付款通知为准，不能保证某张卡可用。',
    'travel_preparation': '目的地消费与出行准备，不作为本团收款方式。',
    'accommodation_oxygen_and_health': '通用住宿说明。具体替代标准和补差看该团约定。',
    'transport_and_transfers': '通用服务范围。具体路段的包含项目看本线，票价、余位和衔接须有本次班次依据。',
}


def service_fact_view(knowledge, bundle, consultation):
    """Keep the effective terms next to their sources after website overrides."""
    originals = {f['id']: f for f in bundle.get('service_knowledge', {}).get('facts', [])}
    scripts = {}
    for script in bundle.get('common_scripts', []):
        if script.get('enabled', True):
            for ref in script.get('fact_ids', []):
                scripts.setdefault(ref, []).append(script['id'])

    facts = []
    for fact in knowledge['facts']:
        item = {key: fact[key] for key in ('id', 'text', 'source', 'source_ref', 'module_key') if key in fact}
        facts.append(item)
        if fact.get('details'):
            item['has_details'] = True
        if boundary := _MODULE_SCOPE.get(fact.get('module_key')):
            item['scope'] = boundary
        if labels := _condition_labels(fact):
            item['conditions'] = labels
        ref = fact.get('id')
        # A website override with the same ID cannot inherit old script references.
        if fact != originals.get(ref):
            continue
        if ref in scripts:
            item['common_script_ids'] = scripts[ref]
        # The self-booking prerequisite lives in the approved flow details,
        # independently of whether the customer requested an airfare lookup.
        if (ref == 'service.taiwan_flights.flow' and not bundle.get('market') and fact.get('source_ref')
                and fact.get('enabled', True) is True and fact.get('status', 'active') == 'active'
                and isinstance(fact.get('details'), str) and fact['details'].strip()):
            item['details'] = fact['details']
        if not bundle.get('market') and ref in ('service.taiwan_flights.flow', 'service.taiwan_flights.airports'):
            item['scope'] = ('台湾航班衔接建议与拼团条件。定制、独团和其他出发地另核，'
                             '本条不代表已受托订票或掌握所有航班。')
        if ref == 'service.age_requirements':
            item['scope'] = {
                '同行组成': '最大年龄只给出上限。有无儿童看年龄下限、逐人年龄或明确陈述。合并提问中未答部分仍未知。',
                '健康证明': '按每位旅客的身份、证件和年龄核对。需要证明和免交证明各自须有明确依据。',
            }
            # Link only the validated statements already visible in consultation.
            # A statement about one traveler never verifies the rest of the party.
            statements = {'companions': consultation.get('needs', {}).get('companions'),
                          'documents': consultation.get('customer_document_statement')}
            ids = {key: note['message_id'] for key, note in statements.items()
                   if note and note.get('status') == 'known' and note.get('message_id')}
            if ids:
                item['customer_statement_ids'] = ids
    return {**knowledge, 'facts': facts}


def _scene_text(script, facts):
    """Attach local conditions to the script that can actually expose the claim.

    The answer used by the delivery path remains untouched. Only reference a
    second copy if the same product will expose its unabridged source below.
    """
    refs = [ref for ref in script.get('fact_ids', []) if ref in facts]
    terms = {k: script[k] for k in ('party_size_min', 'party_size_max', 'topics', 'usage_note', 'answer_scope')
             if script.get(k) not in (None, '', [])}
    if refs:
        terms['依据'] = refs
    elif ('service.requirements' in script.get('fact_ids', []) and script.get('source_ref')
          and set(script.get('topics', [])) & {'documents', 'altitude'}):
        # This legacy placeholder also covers unrelated policies. Keep the
        # script's actual source rather than guessing a service fact ID.
        terms['原话出处'] = script['source_ref']
    conditions = [label for ref in refs for label in _condition_labels(facts[ref])]
    if conditions:
        terms['适用条件'] = list(dict.fromkeys(conditions))
    lines = [f"### {script.get('name', script['id'])} [{script['id']}]"]
    for label, examples in (('适用场景', script.get('positive_examples')),
                            ('不适用示例', script.get('negative_examples')), ('使用条件', terms)):
        if examples:
            lines.append(label + '：' + json.dumps(examples, ensure_ascii=False))
    answer = script['answer_text']
    for ref in refs:
        if answer and answer == facts[ref].get('text') and 'price' not in script.get('topics', []):
            answer = '原文见本线事实 [' + ref + ']'
            break
    lines.append(answer)
    if script.get('asset_ids'):
        lines.append('素材：' + json.dumps(script['asset_ids'], ensure_ascii=False))
    return '\n'.join(lines)


def _scene_blocks(scripts, facts, policy):
    """Factor identical terms of generated party tiers within one product.

    A custom answer, source, asset or condition stays verbatim. Only the
    model view is grouped. Delivery still expands the original script.
    """
    groups, membership = {}, {}
    for script in scripts:
        group, count = script.get('quote_group_type'), script.get('party_size_min')
        amount = script.get('price_cny')
        if (not policy or group not in ('shared', 'private') or type(amount) is not int
                or script.get('status') != 'active' or script.get('topics') != ['price']
                or not script.get('name') or not isinstance(script.get('usage_note', ''), str)
                or type(count) is not int or script.get('party_size_max') != count
                or script['id'] != f'price_{group}_{count}'
                or any(script.get(k) for k in ('fact_ids', 'source_ref', 'asset_ids', 'answer_scope',
                                                'positive_examples', 'negative_examples'))):
            continue
        template = policy.get(group + '_template', '')
        lines = script['answer_text'].split('\n')
        if (len(lines) < 3 or f'{amount:,}' not in lines[1] or template.count('{amount}') != 1
                or template.replace('{amount}', f'{amount:,}') != script['answer_text']):
            continue
        key = lines[0], '\n'.join(lines[2:]), script.get('usage_note', '')
        groups.setdefault(key, []).append((script, lines[1]))
        membership[script['id']] = key

    for script in scripts:
        key = membership.get(script['id'])
        if key is None or len(groups[key]) < 2:
            yield _scene_text(script, facts)
        elif groups[key][0][0] is script:
            title, footer, note = key
            lines = ['### 本线人均报价（各行仅适用所列实际人数与团型）', title, note]
            for item, price_line in groups[key]:
                lines.append(f"- [{item['id']}] {item['name']} · {price_line}")
            lines.extend(('以上各档共同条款', footer))
            yield '\n'.join(lines)


def _fact_labels(field, topics, quoted):
    # A document script can cite a quote because filing is included.
    # That link does not turn the quote into an eligibility policy.
    if quoted or field.startswith('price_') or field in {
            'price', 'current_quote', 'pricing_policy', 'cost', 'included', 'excluded',
            'inclusions', 'exclusions', 'fee_exclusions'}:
        return ('计价与费用范围',)
    if field == 'group':
        return ('团型与人数',)
    if field in {'booking', 'fitness'}:
        return ('报名条件',)
    tags = topics | {field}
    labels = []
    if tags & {'itinerary', 'daily_itinerary', 'days'} or re.fullmatch(r'day_\d+', field):
        labels.append('行程与参观条件')
    if tags & {'hotel', 'hotel_reference', 'lodging', 'accommodation', 'rooming'}:
        labels.append('住宿范围与设施')
    if 'documents' in tags:
        labels.append('证件与适用旅客')
    return tuple(labels)


def _route_facts(route_id, route, visible_scripts):
    """Show what each source covers without deriving stays or parsing the copy."""
    # IDs can be shared across products with different terms. Use only this
    # product's active references and the catalog's named fact fields.
    topics = {}
    for script in route.get('scripts', []):
        for ref in script.get('fact_ids', []):
            topics.setdefault(ref, set()).update(script.get('topics', []))

    # A second verbatim copy in "facts" otherwise loses the quote's eligibility
    # and exclusions. Reference only a template actually shown in this view.
    prices = {
        (ref, script['answer_text']): script['id']
        for script in visible_scripts if 'price' in script.get('topics', [])
        for ref in script.get('fact_ids', [])
    }
    lines = [f'以下事实仅适用于 {route_id}，同名条目按各自线路核对。']
    grouped, sources = {}, {}
    for fact in route.get('facts', []):
        ref = fact.get('id', '')
        field = str(ref).rsplit('.', 1)[-1]
        text = fact.get('text', '')
        price = prices.get((ref, text))
        labels = _fact_labels(field, topics.get(ref, set()), price)
        for label in labels:
            sources.setdefault(label, []).append(ref)
        scope = '【' + '、'.join(labels) + '】' if labels and not price else ''
        if price:
            text = f'见上方 [{price}] 及其适用条件，包含项目只随该报价生效。'
        # Keep relevant conditions together instead of interleaving the
        # itinerary and the room terms with unrelated commercial copy.
        block = grouped.setdefault(labels, [])
        block.append(f"- [{ref}] {scope}{text}")
        for condition in _condition_labels(fact):
            block.append(f"  适用条件：{condition}")
    if '计价与费用范围' in sources and '住宿范围与设施' in sources:
        # Some catalogs keep occupancy in the group or booking conditions.
        lines.append('住宿核对（按各项原文明示范围）' + json.dumps({
            '报价与报名资料': sources['计价与费用范围'] + sources.get('报名条件', []) + sources.get('团型与人数', []),
            '住宿说明': sources['住宿范围与设施'],
            '床型与分房': '报价中的两人一房只说明计价人数。双床等要求是客户意向，能否提供看明确条款，订妥另需实际确认记录。',
        }, ensure_ascii=False))
    for labels, block in grouped.items():
        if labels:
            lines.extend(block)
    if ('行程与参观条件',) in grouped and ('住宿范围与设施',) in grouped:
        lines.append('日程列出当日活动。住宿只按明写的夜宿地或区域作答，未列明哪一晚时可答已知行程并说明住宿待核。')
    lines.extend(grouped.get((), []))
    return '\n'.join(lines)


def catalog_scope(route):
    """Expose a short, unconditional product scope when it is in the approved catalog."""
    for fact in route.get('facts', []):
        if (str(fact.get('id', '')).endswith('.scope')
                and set(fact) <= {'id', 'text', 'source_ref'}
                and isinstance(fact.get('text'), str) and 0 < len(fact['text']) <= 160):
            return {'scope': fact['text']}
    return {}


# The approved Nov 1 transfer advice is free text. A replacement with the
# same fact ID must never silently inherit its numerical assumptions.
_TRANSFER_FACT = 'service.shared_trip_travel_days'
_TRANSFER_TEXT_SHA = '222a45aecfaa6f9465c8ac4b46c7f9c23365ceca62e4f669e3f5e01809c49910'


def _shared_trip_buffers(service_facts):
    policy = service_facts.get(_TRANSFER_FACT, {})
    if (set(policy) == {'id', 'text', 'source_ref'}
            and policy['source_ref'] == 'business.feedback.20261101#麗麗10:26–10:32'
            and isinstance(policy['text'], str)
            and hashlib.sha256(policy['text'].encode()).hexdigest() == _TRANSFER_TEXT_SHA):
        return {'days_before': 1, 'days_after': 1}
    return None


def _tibet_itinerary_days(key, route):
    """Check the structured duration against the current product, never the customer's text."""
    if key not in PEACH_ROUTES and not key.startswith('tibet_'):
        return None
    days = ROUTE_DAYS.get(key)
    if not days or re.findall(r'(\d+)\s*[天日]', route['name']) != [str(days)]:
        return None
    # The same ID may appear in another catalog. Require a local itinerary
    # source and leave conditional or incomplete products to their full Skill.
    refs = {f'route.{days}.days'} if key in PEACH_ROUTES else {key + '.itinerary', key + '.daily_itinerary'}
    if any(f.get('id') in refs and f.get('source_ref') and f.get('text')
           and set(f) <= {'id', 'text', 'source_ref'} for f in route.get('facts', [])):
        return days
    return None


def journey_scope(reference, basis, profile=None):
    """Separate the supplier's last service day from arrival back home.

    The comparison table supplies conditional estimates, not customer facts.
    Keep a pending clarification visible after later product and tool reads.
    """
    if not reference:
        return reference
    view = {
        **basis,
        'service_end': '行程末日只计至当地服务结束。送机或送站只说明接送服务，不能证明能赶上车次或航班。',
        'arrival_home': '未核对实际班次、中转及跨夜，不能从送站日推出回家日或断言不需多留一天。',
    }
    if view['state'] not in ('known', 'unknown'):
        view['fit'] = '仅比较当地行程与含往返建议天数。按人核对，范围未明就没有个人余缺结论。'
    # Only compare a shared, cited destination stay to local itinerary length.
    # A shorter package is not automatically a match (cities, service and dates
    # matter). Do not change selection, trigger a takeover or price a custom trip.
    days = (profile or {}).get('trip_days')
    if (basis.get('state') == 'known' and basis.get('customer_scope') == 'destination_stay'
            and basis.get('source') and type(days) is int and 0 < days <= 730):
        fixed = reference.get('by_route', {})
        longer = [r for r, item in fixed.items() if item['itinerary_days'] > days]
        view['destination_stay'] = {
            'days': days, 'longer_routes': longer,
            'all_listed_longer': bool(fixed) and len(longer) == len(fixed),
            'scope': '以前次客户原话核对当地天数，本轮更正优先。若所列固定行程都太长，'
                     '先承接当地需求，按服务范围讨论能核对的安排。不要拿标准团费给定制行程定价。'}
    return {**reference, 'journey': view}


_EVENT_SCOPES = frozenset(('silence_due', 'interaction_due', 'introduction_completed', 'followup_return'))
_PRODUCT_SCOPES = {'peach': PEACH_ROUTES, 'regular_tibet': {'tibet_essence_8d', 'tibet_overview_10d'}}


def _common_sections(text, routes, event, followup_return):
    """Split authored guidance by dispatch event and catalogue, never by customer words.

    Keep every product section available for a later load_skill in the same turn.
    Without an event the editor can inspect the whole event policy.
    """
    common = []
    products = {key: [] for key in _PRODUCT_SCOPES}
    section = None
    active = set(_EVENT_SCOPES) if event is None else {event}
    if followup_return:
        active.add('followup_return')
    if 'tibet_winter_8d' not in routes:
        active.add('winter_unavailable')
    for line in text.splitlines():
        tag = line.strip()
        if tag.startswith('<!-- scope'):
            match = re.fullmatch(r'<!-- scope: ([a-z_]+) -->', tag)
            if section or not match or match[1] not in _EVENT_SCOPES | products.keys() | {'winter_unavailable'}:
                raise ValueError('skill_scope_invalid')
            section = match[1]
        elif tag.startswith('<!-- /scope'):
            if not section or tag != '<!-- /scope -->':
                raise ValueError('skill_scope_invalid')
            section = None
        elif section in products:
            products[section].append(line)
        elif section is None or section in active:
            common.append(line)
    if section:
        raise ValueError('skill_scope_unclosed')
    return '\n'.join(common), {key: '\n'.join(lines).strip() for key, lines in products.items()}


class SkillRegistry:
    """Standard SKILL.md index; current configuration is attached only on load."""

    def __init__(self, bundle, materials=(), root=SKILL_ROOT, profile=None, *, event=None, followup_return=False):
        self.bundle, self.materials = bundle, materials
        self.profile = profile or {}
        self.skills = {}
        self.product_sections = {}
        self.guides = bundle.get("market", {}).get("guides", {})
        for path in sorted(root.glob('*/SKILL.md')):
            text = path.read_text(encoding='utf-8')
            sections = text.split('---', 2)
            if len(sections) != 3 or sections[0].strip():
                raise ValueError(f'skill_frontmatter_missing:{path}')
            meta = yaml.safe_load(sections[1])
            name = meta.get('name', '') if isinstance(meta, dict) else ''
            description = meta.get('description', '') if isinstance(meta, dict) else ''
            if (not isinstance(name, str) or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', name)
                    or len(name) > 64 or name != path.parent.name
                    or not isinstance(description, str) or not description.strip() or len(description) > 1024):
                raise ValueError(f'skill_metadata_invalid:{path}')
            if name in self.skills:
                raise ValueError(f'skill_name_duplicate:{name}')
            self.skills[name] = {'name': name, 'description': description, 'body': sections[2].strip()}

        # A preview exposes only approved local methods, even when a Taiwan product has the same ID.
        if bundle.get("market"):
            self.skills = {"tibet-reception":{"name":"tibet-reception","description":"旅游咨询与销售接待",
                "body":"先解决客户当下的问题。未选线时帮助比较，选定后按产品资料介绍，插话优先。"}}
            for key, product in bundle["routes"].items():
                method = key.replace("_","-")
                self.skills[method] = {"name":method, "description":product["name"], "body":product["name"]}
            for method, guide in self.guides.items():
                if method in self.skills or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", method):
                    raise ValueError("ambiguous_market_guide")
                self.skills[method] = {
                    "name": method, "description": guide["title"],
                    "body": "目的地参考，不是线路日程、可售项目或已含权益。\n" +
                            "\n".join(item["text"] for item in guide["content"]),
                }
        elif common := self.skills.get('tibet-reception'):
            common['body'], self.product_sections = _common_sections(
                common['body'], bundle['routes'], event, followup_return)

    def index(self):
        return [{k: item[k] for k in ('name', 'description')} for item in self.skills.values()
                if item['name'] == 'tibet-reception' or item['name'] in self.guides
                or item['name'].replace('-', '_') in self.bundle['routes']]

    def route_skill(self, route):
        name = route.replace('_', '-')
        return name if route in self.bundle['routes'] and name in self.skills else None

    def duration_context(self, service_facts, travel_time=None):
        """One conditional comparison across enabled products, independent of the selected route."""
        if self.bundle.get('market'):
            return {}
        by_route = {
            key: {'itinerary_days': days}
            for key, route in self.bundle['routes'].items()
            if self.route_skill(key) and (days := _tibet_itinerary_days(key, route))
        }
        if not by_route:
            return {}
        result = {'by_route': by_route, 'scope': '各线在藏行程天数。比较或换线按各自产品核对，分段续游另核衔接。'}
        timing = travel_time or {}
        buffers = _shared_trip_buffers(service_facts)
        if (not buffers or 'private' in (self.profile.get('group_type'), timing.get('group_type'))
                or timing.get('task') in ('check_actual_connections', 'clarify_scope', 'check_departures')
                or timing.get('date_scope') in ('departure_window', 'destination_stay')):
            return result
        result['shared_round_trip'] = {
            'source': _TRANSFER_FACT, **buffers,
            'scope': '仅拼团且去回交通均待完成时，shared_total_days 为含往返建议预留的总日历天数，实际请假工作日看排班。'
                     '包团按实际交通核对。核算个人假期用 calculate_travel_window，只计未完成的交通段。',
        }
        for row in by_route.values():
            window = calculate_travel_window(row['itinerary_days'], **buffers)
            row['shared_total_days'] = window['required_total_days']
        shortest = min(by_route.values(), key=lambda row: row['shared_total_days'])
        result['shared_round_trip']['shortest_option'] = {
            **shortest,
            'scope': '表中固定团的时长下限，仅供核算假期。客户的当地停留、单项服务需求另核。',
        }
        return result

    def load(self, name, compact=False, *, loaded_routes=()):
        item = self.skills.get(name)
        if item is None:
            raise ValueError(f'skill_not_found:{name}')
        route_id = name.replace('-', '_')
        route = self.bundle['routes'].get(route_id)
        body = item['body']
        if name == 'tibet-reception':
            # Shared by Taiwan and preview catalogs, once even for comparisons.
            body += ('\n\n## 按资料范围回答\n'
                     '条件只适用于查过的产品和路段，未查全不概括全部线路。按日期、年龄、证件和团型逐人核对，说明影响及替代。人数范围跨团型或计价门槛须分段说明。'
                     '证件未知就按条件答，区分报名资格、个人体能和实际行程负担。报价含代办项目不能证明每个人都需要办理。'
                     '住地、表达习惯和出发地分别看客户原话。航班参考从哪里飞，就写清这个前提。\n'
                     '保留资料中的政策、开放或天气条件。行程不保证入内，最新公告或是否收到通知要有对应来源。'
                     '不从途经地、当天末站、酒店升级范围或照片推算住宿。'
                     '明确到地区就答地区，酒店设施只说已列的部分。限量或团队预留不代表个人已锁房或当日有余房。'
                     '定制时把标准方案当参考，人数门槛、交通、住宿和费用按新需求另核。指定酒店是意向，能否入住依房态确认。'
                     '只说明影响本题的待核实项，不把建议说成能落实的安排。')
            # Only settings used by V3 reasoning belong in the model context.
            # Opening content and delivery limits are executed by the service;
            # legacy topic-count triggers must not compete with the Skill.
            fields = {
                'reply': ('goal', 'tone', 'tone_guidance', 'custom_guidance'),
                'intake': ('enabled', 'question', 'options', 'wait_seconds'),
                'silence': ('undecided_followup', 'material_selection', 'enabled', 'daily_at', 'intervals_minutes', 'initial_checkpoints_minutes', 'recurring_interval_minutes', 'active_start', 'active_end'),
                'handoff': ('large_group_enabled', 'large_group_minimum'),
                'routing': ('enabled_route_variants', 'allow_route_switch', 'preserve_profile_on_switch', 'outside_catalog_action'),
                'lead_capture': ('enabled', 'channels', 'after_contact', 'customer_initiated_channels', 'require_supported_route',
                                 'require_party_size', 'require_departure_window',
                                 'next_day_invitation_enabled', 'post_quote_invitation_minutes', 'consultation_turn_threshold'),
            }
            common = {section: {key: self.bundle.get(section, {}).get(key)
                                for key in keys if key in self.bundle.get(section, {})}
                      for section, keys in fields.items()}
            body += '\n\n## 当前接待配置\n' + json.dumps(common, ensure_ascii=False)
            body += '\n\n## 通用场景原话\n' + '\n\n'.join(
                f"### {s.get('name', s['id'])} [{s['id']}]\n适用场景：{s.get('scenario', '')}\n原话：\n{s.get('text', '')}"
                for s in self.bundle.get('common_scripts', []) if s.get('enabled', True))
        elif route is not None:
            route = _special_departure_view(route)
            for key, instructions in self.product_sections.items():
                applies = _PRODUCT_SCOPES[key]
                if instructions and route_id in applies and applies.isdisjoint(loaded_routes):
                    body += '\n\n' + instructions
            body += f"\n\n## 当前线路\nID：{route_id}\n版本：{route['version']}"
            if route.get('intake'):
                body += '\n线路专属开场问题（覆盖通用人数开场）：' + json.dumps(route['intake'], ensure_ascii=False)
            if route.get('entry_comparison'):
                body += '\n同时询问配对线路时的默认展示顺序（明确偏好、天数和日期优先）：' + json.dumps(route['entry_comparison'], ensure_ascii=False)
            if route.get('seasonal_pricing'):
                body += '\n分季报价规则：' + json.dumps(route['seasonal_pricing'], ensure_ascii=False)
                body += ('\n一条报价消息只填一个产品的 route。优先选 starting_price_evidence 的已核编号。'
                         '指定日期另外核价时，按返回的 quoted 和 delivery 选模板。没有适用价格只答已知条件。')
                if not route['seasonal_pricing'].get('group_pricing') and not route.get('party_pricing'):
                    body += '\n本線沒有已核准的人數折扣表。可核對本線團型與單價，不能承諾湊足人數會減價。'
                if route['seasonal_pricing'].get('group_pricing'):
                    body += '\n本線已啟用季節＋人數＋團型核價，優先於舊版模板與不疊加多人優惠的說明。'
                    body += '每次問價或改問人數，先看本輪已核驗的 periods，缺少方案再調用get_departure_quote並明確傳party_size與group_type；不能沿用歷史金額。'
                    body += '未定團型傳undecided，工具可返回拼團與獨團options，直接比較，不逼問先選。按獨團核價是產品條件，不改客人團型意向。七人以上完整費用未配置須顧問核價。'
                    body += '有適用模板時只引用本輪核價options中的quote_script_id，不能引用未扣優惠的price_low等季節模板。'
                    body += '金額已含優惠，不再相減，不稱原價。六人獨團方案可說明不拼其他人、可另選出發日期，新日期仍須核價及確認名額。'
                    body += '假設人數僅為比較，不更新已確認報名人數。歷史錯價不能當已承諾優惠沿用。早鳥按本輪工具狀態判斷，未確認不得自行疊加，也不說公司沒有優惠。'
            if route.get('party_pricing') and not self.bundle.get('market'):
                body += '\n人數報價已由系統計算，按本輪人數和團型選用本線的 price_shared_* 或 price_private_*，text 留空。比較用 quote_options。未選團型按拼團價參考，不據此標記已選。只按 pricing_evidence 的對應檔位解釋變化，稱優惠價，不展示早鳥或限時文案。'
                body += '\n單人報價或單人確認接受拼房，按通用Skill補充未拼成需補單房差及有依據的本線金額；這是未問房差通常不主動提的例外，不代表必須單住或保證拼房成功。多人未問房型不問分房。必要說明放在輕鬆收尾問句前。客人變更人數／團型只記錄諮詢意向，不代表訂位或實際改團。人數未定時可以先比較有依據的方案，最終安排等客人確認，不能說幫客人保留名額、已改好團，也不能自行給確認期限（例如四月初前、幾天內）。未問期限不新增日期；只有工具公布的團期可以引用。'
            if route.get('departure_availability'):
                body += '\n已公布出发团期（不代表库存保证）：' + json.dumps(route['departure_availability'], ensure_ascii=False)
            if route.get('guidance'):
                guidance = route['guidance'] if self.bundle.get('market') else _route_guidance(route_id, route)
                body += '\n接待说明：' + guidance
            if route.get('followup_policy'):
                body += '\n本線專用跟進檢查點（優先於普通每日時鐘，仍受發送權限與窗口限制）：' + json.dumps(route['followup_policy'], ensure_ascii=False)
            group_policy = route.get('large_party') or {}
            if group_policy.get('enabled'):
                # The service owns conditional copy and advisor labels. Neither
                # should look like a fact about the customer in the Skill.
                scope = {k: group_policy[k] for k in ('minimum', 'include_explicit_private', 'notify_then_followup')
                         if k in group_policy}
                if followup := group_policy.get('followup_policy'):
                    scope['checkpoints'] = followup.get('checkpoints', {})
                body += ('\n优先适用的介绍后顾问核对规则。minimum 只指实际同行人数核对门槛，不决定团型或拼团容量。'
                         '仅明确要求包团才记 private。先正常答疑，介绍、邀请和通知交给程序。'
                         + json.dumps(scope, ensure_ascii=False))
            for key in route['introduction_sequence']:
                override = route['groups'][key].get('seasonal_override')
                if override:
                    months = '、'.join(f'{m}月' for m in override['months'])
                    body += (f"\n\n## 住宿安排（{key}）\n仅在 {months} 适用下列替换，"
                             f"住宿月份独立于团费淡旺季和房源话术日期。\n{override['text']}\n"
                             f"日期未知或跨季：{override['undated_text']}\n"
                             "替换月份、跨季或日期未知时不发本组客房图。")
            body += f"\n\n## 完整介绍原文\n逐条间隔：{route['interval_seconds']} 秒\n"
            for index, key in enumerate(route['introduction_sequence'], 1):
                from app.reception_v3.seasonal_quotes import seasonal_group
                group = seasonal_group(route['groups'][key], self.profile)
                body += (f"\n### {index}. {key}\n{group['text']}\n"
                         f"素材：{json.dumps(group.get('assets', []), ensure_ascii=False)}\n"
                         f"图文顺序：{group.get('delivery_mode', 'assets_then_text')}\n")
            pricing = route.get('seasonal_pricing') or {}
            hidden = {b['script_id'] for b in pricing['bands']} if pricing.get('group_pricing') else set()
            # The renderer expands every possible group tariff. They are
            # delivery records, not examples or evidence for this customer.
            # Only the scoped calculation may expose their IDs and amounts.
            visible_scripts = [s for s in route.get('scripts', []) if s['id'] not in hidden
                               and not (pricing.get('group_pricing') and s.get('quote_group_type')
                                        and s['id'].startswith('price_group_'))]
            if self.bundle.get('market') and any(s.get('quote_group_type') for s in visible_scripts):
                from app.reception_v3.inbound_terms import shared_fare_terms
                if coverage := shared_fare_terms(route):
                    body += '\n## 中文导游服务范围\n' + json.dumps(coverage, ensure_ascii=False)
                    visible_scripts = [s for s in visible_scripts if not s.get('quote_group_type')]
            facts = {f['id']: f for f in route.get('facts', []) if f.get('id')}
            party = route.get('party_pricing') if not self.bundle.get('market') else None
            body += '\n## 场景原话\n' + '\n\n'.join(_scene_blocks(visible_scripts, facts, party))
            body += '\n\n## 线路事实\n' + _route_facts(route_id, route, visible_scripts)
            body += '\n\n## 可用素材\n' + json.dumps(
                [m for m in self.materials if route_id in m.get('routes', [])], ensure_ascii=False)
        elif name not in self.guides:
            raise ValueError(f'skill_route_configuration_missing:{name}')
        if route and (route.get('seasonal_pricing') or {}).get('group_pricing'):
            body += ('\n\n## 本輪答覆範圍（取代舊完整報價及收尾問句慣例）\n'
                     '依本輪問題選用一種版式，不是全部輸出：首次報價列短行價格及共同包含／不含；'
                     '只追問另一人數時，直接給新每人價、該人數優惠與獨團優勢，約兩三句即可，'
                     '不要重發完整包含／不含、交通清單、房型設施或小費。客人只問交通就只答交通。'
                     '同時問價格與交通就價格列表加交通短段。不要抄前面完整報價來湊答案。'
                     '未核准人數或團型的價格不能用其他人數代答；不額外推薦其他人數。'
                     '早鳥尚無核准計算條件時說需要確認，不說公司沒有、不說一定不能優惠。'
                     '說完即可，不強制問句；只在總價被問到時列整團合計。')
        if compact and route is not None:
            # Optional followup needs policy, scripts and authoritative facts,
            # not a second copy of the original introduction and every photo.
            # Full contents remain available through an explicit load_skill.
            start = body.index('\n\n## 完整介绍原文')
            end = body.index('\n## 场景原话', start)
            body = body[:start] + body[end:]
            start = body.index('\n\n## 可用素材')
            end = body.find('\n\n## 本輪答覆範圍', start)
            body = body[:start] + (body[end:] if end >= 0 else '')
            body += ('\n\n本次是跟进资料视图，已保留业务规则、场景原话及线路事实。'
                     '仅用本轮material_rules提供的适用素材；需要完整介绍或其他图片时先调用load_skill读取本线路完整资料。')
        return {'name': name, 'description': item['description'], 'instructions': body,
                'digest': hashlib.sha256(body.encode()).hexdigest()}
