"""Render a requested, shareable route brief using the entry's reviewed catalog.

The model decides whether the customer asked for a map or itinerary. Material
locale belongs to this one delivery. It never selects a route, updates a
profile, changes the ongoing conversation language or grants a pricing right.
"""

from app.reception_v3 import consultation, markets
from app.reception_v3.route_choice import advertisement_route, advertising_title_key, selection_scope
from app.reception_v3.route_understanding import DecisionContractError


def schema(context):
    bundle = context['skills']
    market = bundle.get('market')
    if not market or 'trial_note' in market or context.get('event') != 'customer_message':
        return None
    catalog = markets.catalog()
    allowed = catalog['markets'].get(market.get('id'), {}).get('products', [])
    routes = [r for r in bundle['routes'] if r in allowed]
    if not routes or market.get('revision') != markets.for_market(market['id'], catalog)['revision']:
        return None
    return {
        'type': 'object', 'additionalProperties': False,
        'description': '仅客户本轮明确索取某语言的地图或行程才填，引用索取资料的原话。产品标题不算索取。'
                       '本轮选线后另要其他产品的资料时，在 comparison_evidence 中另引同一产品、同一句索取原话。'
                       '系统单独交付指定语言的核实资料，'
                       '无对应地图给文字概览。索取每日安排选 itinerary，有逐日资料才给，缺项说明待核。'
                       '不要另写发图承诺、用风景照代替或改聊天语言。'
                       'messages 只答其他问题，单要资料时留空。线路不明先澄清。',
        'properties': {
            'route': {'type': 'string', 'enum': routes},
            'locale': {'type': 'string', 'enum': list(markets.LOCALES)},
            'kind': {'type': 'string', 'enum': ['map', 'itinerary']},
            'message_id': {'type': 'string'},
            'quote': {'type': 'string', 'minLength': 1},
        },
        'required': ['route', 'locale', 'kind', 'message_id', 'quote'],
    }


def _title_only(text, routes):
    if consultation.product_title_only(text, routes):
        return True
    # A dated campaign can precede a catalog title that already includes its
    # own year. Preserve that second year for the exact, whole-heading match.
    heading = advertising_title_key(text)
    return '|' in heading and bool(advertisement_route(heading, routes))


def _request_text(context, request, spec):
    if not isinstance(request, dict) or set(request) != set(spec['required']):
        return None
    for key, constraints in spec['properties'].items():
        item = request[key]
        if not isinstance(item, str) or not item.strip() or ('enum' in constraints and item not in constraints['enum']):
            return None
    mid, quote = request['message_id'], request['quote']
    source = consultation.source(context.get('messages', []), mid, 'incoming')
    current = consultation.source(context.get('buffered_questions', []), mid, 'incoming')
    text = (source or {}).get('content')
    if not current or not isinstance(text, str) or text != current.get('content') or quote not in text:
        return None
    # A title identifies a topic, not an action. Recheck the exact catalog
    # match here too, since not every snapshot includes the title annotations.
    routes = context['skills']['routes']
    if ((context.get('route_understanding') or {}).get('intent') == 'ambiguous'
            or mid in context.get('product_title_message_ids', [])
            or _title_only(text, routes)
            or quote != text and _title_only(quote, routes)):
        return None
    return text


def _material_scope(context, decision, request, text):
    # Validate before rendering. Text overviews and daily plans have no asset
    # or script ID left for the later structured-message guard to inspect.
    verified = context.get('route_understanding') or {}
    selected, discussed = selection_scope(decision, context, verified)
    if not selected:
        # A separate inquiry may concern a different product than the one
        # already selected. Never use the saved selection as a new request.
        topics = verified.get('discussed_routes') if verified.get('evidence') else None
        return not topics or request['route'] in topics
    if request['route'] == selected:
        return True
    if request['route'] not in discussed:
        return False
    # Discussing the previous product (or comparing its price) does not by
    # itself authorize its itinerary. Bind the second product to the request.
    choice = decision.get('selection_evidence') or {}
    for other in decision.get('comparison_evidence') or []:
        if other.get('route') != request['route'] or other.get('message_id') != request['message_id']:
            continue
        quote = other.get('quote', '')
        if quote not in text or request['quote'].strip() not in quote:
            continue
        if choice.get('message_id') != request['message_id'] or quote.strip() != choice['quote'].strip():
            return True
    return False


def _map_key(context, product, route, locale):
    # A translated caption is never evidence of the writing inside a map.
    photos = context['skills'].get('photos', {})
    for group, photo in product.get('photos', {}).items():
        if (photo.get('kind') != 'route_map' or photo.get('document_locale') != locale
                or photo.get('verified_for_delivery') is False):
            continue
        for bound in context.get('available_materials', []):
            key = bound.get('key')
            if (key and photos.get(key) == bound and bound.get('topic') == group
                    and bound.get('content_type') == 'image' and bound.get('media_id')
                    and route in bound.get('routes', []) and photo.get('sha256')
                    and bound.get('media_hash') == photo['sha256']):
                return key
    return None


def inventory(context, spec):
    """Describe what can actually be delivered before any route is chosen.

    Use the same catalog, market scope and bound file checks as attach(). An
    empty list explicitly means no verified file, even with translated copy.
    """
    products = markets.for_market(context['skills']['market']['id'])['products']
    props = spec['properties']
    locales = props['locale']['enum']
    return {
        'overview_locales': locales,
        'daily_routes': [route for route in props['route']['enum']
                         if any(row.get('share_days')
                                for row in products[route].get('reference', {}).get('en', []))],
        'map_locales_by_route': {
            route: [locale for locale in locales if _map_key(context, products[route], route, locale)]
            for route in props['route']['enum']
        },
    }


def _itinerary(product, locale):
    """Only tagged customer copy can cross from a product fact into delivery."""
    overview = '\n'.join(product[locale][:3])
    rows = [row for row in product.get('reference', {}).get(locale, []) if row.get('share_days')]
    if not rows:
        if product.get('family'):
            note = {'zh-Hans': '这是行程概览，每天的安排还需核实。',
                    'zh-Hant': '這是行程概覽，每天的安排還需核實。',
                    'en': 'This is an overview. The day-by-day plan still needs checking.'}[locale]
            return overview + '\n' + note, 'overview'
        return overview, 'overview'
    covered, qualified, lines = set(), set(), []
    for row in sorted(rows, key=lambda item: item['share_days'][0]):
        days = row['share_days']
        if (not row.get('source_ref') or not row.get('text') or row.get('service_term')
                or row.get('requires_tariff') or days != sorted(set(days))
                or any(type(day) is not int or day in covered or not 1 <= day <= product['days'] for day in days)):
            raise DecisionContractError('每日行程来源或日序未通过校验。')
        covered.update(days)
        if row.get('conditional_day'):
            qualified.update(days)
        lines.append(row['text'])
    if len(covered) != product['days']:
        raise DecisionContractError('每日行程没有覆盖全程。未核实部分只能提供概览。')
    title = {'zh-Hans': '每日行程参考', 'zh-Hant': '每日行程參考', 'en': 'Suggested itinerary'}[locale]
    return '\n'.join([product[locale][0], title, *lines]), 'qualified_days' if qualified else 'daily'


def attach(context, decision, request, spec, log):
    """Return one plain message which still goes through the normal delivery checks."""
    if request is None or decision['action'] != 'reply':
        return None
    source_text = _request_text(context, request, spec) if spec else None
    if not source_text:
        if decision['messages']:
            log['requested_material'] = {'status': 'unverified_request'}
            return None
        raise DecisionContractError('资料请求须引用本轮客户索取资料的原话及可用产品。仅有产品标题时省略 requested_material，直接承接咨询。')
    if not _material_scope(context, decision, request, source_text):
        log['requested_material'] = {'status': 'selection_material_conflict'}
        if decision['messages']:
            return None
        raise DecisionContractError(
            'selection_material_conflict: requested_material.route 与本轮客户所选或询问的产品冲突。'
            '保留选线依据，按客户索取的产品核对资料。另要其他产品时用 comparison_evidence 引用同一句索取原话。')
    route, locale, kind = request['route'], request['locale'], request['kind']
    product = markets.for_market(context['skills']['market']['id'])['products'][route]
    key = _map_key(context, product, route, locale) if kind == 'map' else None
    text, scope = '', 'map'
    if kind == 'itinerary':
        text, scope = _itinerary(product, locale)
    elif not key:
        text, scope = '\n'.join(product[locale][:3]), 'overview'
        prefix = {
            'zh-Hans': '目前没有核实过的对应地图，可以转发这份行程摘要。',
            'zh-Hant': '目前沒有核實過的對應地圖，可以轉傳這份行程摘要。',
            'en': 'I don’t have a verified map in English. Here’s a route overview you can share.',
        }[locale]
        text = prefix + '\n' + text
    log['requested_material'] = {
        'route': route, 'locale': locale, 'kind': kind, 'message_id': request['message_id'],
        'status': 'bound_map' if key else 'route_text', 'scope': scope,
    }
    return {'route': route, 'text': '' if key else text, 'asset_keys': [key] if key else []}
