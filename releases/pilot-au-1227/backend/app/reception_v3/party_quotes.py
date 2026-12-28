"""Compile approved head-count prices; the model selects, but cannot do arithmetic."""
import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from unicodedata import normalize

from app.reception_v3 import party_windows


def validate_party_pricing(policy):
    if not isinstance(policy, dict) or policy.get('currency') != 'CNY':
        raise ValueError('party_pricing_invalid')
    base = policy.get('base_price_cny')
    if type(base) is not int or base <= 0 or not policy.get('source_ref'):
        raise ValueError('party_pricing_base_invalid')
    discounts = policy.get('discounts_per_person', {})
    progression = policy.get('discount_progression')
    supplements = policy.get('private_supplements_per_person', {})
    if not isinstance(discounts, dict) or not isinstance(supplements, dict):
        raise ValueError('party_pricing_rates_invalid')
    if progression is not None:
        if (discounts or not isinstance(progression, dict)
                or any(type(progression.get(k)) is not int or not 1 <= progression[k] <= 10000
                       for k in ('starts_at', 'party_size_step', 'amount_step_cny'))
                or type(policy.get('auto_quote_party_size_max')) is not int
                or not 1 <= policy['auto_quote_party_size_max'] <= 100):
            raise ValueError('party_pricing_progression_invalid')
        if discount_per_person(policy, policy['auto_quote_party_size_max']) >= base:
            raise ValueError('party_pricing_rate_invalid')
    elif not discounts:
        raise ValueError('party_pricing_rates_invalid')
    for rates in (discounts, supplements):
        for count, value in rates.items():
            if (not isinstance(count, str) or not count.isdigit() or not 1 <= int(count) <= 100
                    or type(value) is not int or value < 0):
                raise ValueError('party_pricing_rate_invalid')
    if any(value >= base for value in discounts.values()):
        raise ValueError('party_pricing_rate_invalid')
    if progression is None and set(supplements)-set(discounts):
        raise ValueError('party_pricing_rate_invalid')
    if progression is not None and any(int(n) > policy['auto_quote_party_size_max'] for n in supplements):
        raise ValueError('party_pricing_rate_invalid')
    for key in ('shared_template', 'private_template'):
        template = policy.get(key, '')
        if not isinstance(template, str) or template.count('{amount}') != 1:
            raise ValueError('party_pricing_template_invalid')
        try:
            template.format(amount='1')
        except (KeyError, ValueError, IndexError) as exc:
            raise ValueError('party_pricing_template_invalid') from exc
    legacy = policy.get('legacy_offer_price_cny')
    if legacy is not None and (type(legacy) is not int or legacy <= 0):
        raise ValueError('party_pricing_legacy_invalid')


def discount_per_person(policy, count):
    """A reached tier applies until the next threshold; group fees stay separate."""
    if type(count) is not int or count < 1:
        raise ValueError('party_size_invalid')
    progression = policy.get('discount_progression')
    if progression is None:
        return policy['discounts_per_person'].get(str(count))
    steps = max(0, 1 + (count - progression['starts_at']) // progression['party_size_step'])
    return steps * progression['amount_step_cny']


def price_scripts(policy, *, legacy_ceiling=None):
    validate_party_pricing(policy)
    result = []
    counts = (range(1, policy['auto_quote_party_size_max'] + 1) if policy.get('discount_progression')
              else [int(n) for n in policy['discounts_per_person']])
    for group in ('shared', 'private'):
        for count in counts:
            discount = discount_per_person(policy, count)
            supplement = policy['private_supplements_per_person'].get(str(count))
            if group == 'private' and supplement is None:
                continue
            amount = policy['base_price_cny'] - discount + (supplement if group == 'private' else 0)
            # Existing, unexpired shared quotes are honoured as a ceiling, not
            # used as a second discounted base. New quotes create no deadline.
            if group == 'shared' and legacy_ceiling is not None:
                amount = min(amount, legacy_ceiling)
            result.append({'id':f'price_{group}_{count}', 'name':f'{count}位' + ('拼團' if group=='shared' else '獨團') + '最終每人價',
                           'answer_text':policy[group+'_template'].format(amount=f'{amount:,}'),
                           'asset_ids':[], 'status':'active', 'topics':['price'],
                           'party_size_min':int(count), 'party_size_max':int(count),
                           'price_cny':amount, 'quote_group_type':group,
                           'usage_note':'已按配置基準與明確人數計算，對客稱優惠價，不稱原價。只引用符合本輪人數和團型的script_id，text留空；'
                                        '不展示早鳥或截止日，不疊加舊活動。最終價已含適用優惠，報價後不主動另解釋加減計算；'
                                        '客戶問差價、優惠怎麼算時才簡短說明，不再扣一次。'})
    return result


def effective_profile(previous, changes):
    profile = {**previous, **changes}
    if changes.get('party_size') is not None:
        profile.pop('party_size_range', None)
    elif changes.get('party_size_range'):
        profile.pop('party_size', None)
    return profile


def _quote_profile(previous, decision):
    from app.reception_v3.consultation import PARTY_FIELDS, withdraws_party

    profile = effective_profile(previous, decision.get('profile', {}))
    if withdraws_party(decision):
        profile.update(dict.fromkeys(PARTY_FIELDS))
    return profile


def shared_reference(spec):
    """Use an existing baseline shared quote without inventing a customer count.

    The personalized script preserves any valid prior lower price. No new
    pricing policy or customer intent is inferred here.
    """
    return min((s for s in spec['scripts'] if s.get('status') == 'active'
                and s.get('quote_group_type') == 'shared' and s.get('price_cny')
                and discount_per_person(spec['party_pricing'], s['party_size_min']) == 0),
               key=lambda s: s['party_size_min'], default=None)


def _party_script(spec, count, group):
    key = f'price_{"shared" if group == "undecided" else group}_{count}'
    return next((s for s in spec['scripts'] if s['id'] == key and s.get('status') == 'active'), None)


def bind_party_budgets(context, decision):
    """Bind a product-only estimate to the same tier the validator will require."""
    from app.reception_v3.markets import reply_locale
    from app.reception_v3.route_choice import PEACH_ROUTES
    bundle = context['skills']
    for m in decision['messages']:
        if (m.get('budget') != 'tour_with_airfare' or m.get('script_id') or m.get('quote_options')
                or m.get('text') or m.get('asset_keys') or m.get('material_rule_id')):
            continue
        route = m.get('route')
        spec = bundle['routes'].get(route, {})
        profile = _quote_profile(context.get('profile') or {}, decision)
        if (context.get('event') != 'customer_message' or bundle.get('market') or route not in PEACH_ROUTES
                or reply_locale(bundle, profile) not in ('zh-Hant', 'zh-Hans') or not spec.get('party_pricing')
                or not spec.get('party_pricing_enabled', True) or profile.get('guest_segment') == 'custom'):
            continue
        count = profile.get('party_size')
        group = profile.get('group_type', 'undecided')
        if group not in ('shared', 'private', 'undecided'):
            continue
        if count is None or profile.get('party_size_range'):
            script = shared_reference(spec) if group != 'private' else None
        else:
            script = _party_script(spec, count, group) if type(count) is int and count > 0 else None
        if script and script.get('price_cny'):
            m.update(script_id=script['id'], include_itinerary=False)


def pricing_evidence(bundle, *, route_ids=None):
    """Expose comparisons from the same configured arithmetic as quote scripts."""
    result = {}
    for key, spec in bundle['routes'].items():
        if route_ids is not None and key not in route_ids:
            continue
        seasonal = spec.get('seasonal_pricing') or {}
        if seasonal.get('group_pricing'):
            from app.reception_v3.seasonal_quotes import group_quote
            policy = seasonal['group_pricing']
            bands = []
            for band in seasonal['bands']:
                prices = []
                for n in policy['discounts_per_person']:
                    quote = group_quote({'price_cny': band['price_cny'], 'status': 'quoted'},
                                        policy, int(n), 'private' if int(n) >= policy['private_from'] else 'undecided')
                    prices.extend({k: option[k] for k in (
                        'quote_script_id', 'party_size', 'group_type', 'price_cny', 'total_price_cny',
                        'discount_per_person_cny', 'private_supplement_per_person_cny')}
                        for option in quote.get('options', []))
                bands.append({'ranges': band['ranges'], 'per_person_prices': prices})
            result[key] = {'source_ref': policy['source_ref'], 'seasonal_prices': bands,
                           'usage': '本線季節與人數團型最終價，已扣多人優惠，不套其他線路價格。'
                                    '先用get_departure_quote核對日期，跨季分別核價；用返回的quote_script_id引用本線最終價，'
                                    '不使用季節基準價模板，不再扣優惠。六人僅提供獨團，不另造拼團方案。'}
            continue
        policy = spec.get('party_pricing')
        if not policy:
            continue
        prices = []
        for script in spec['scripts']:
            if script.get('status') != 'active' or not script.get('price_cny') or not script.get('quote_group_type'):
                continue
            count, group = script['party_size_min'], script['quote_group_type']
            discount = discount_per_person(policy, count)
            supplement = policy['private_supplements_per_person'][str(count)] if group == 'private' else 0
            standard = policy['base_price_cny'] - discount + supplement
            prices.append({
                'script_id': script['id'],
                'party_size': count, 'group_type': group, 'price_cny': script['price_cny'],
                'discount_per_person_cny': discount, 'private_supplement_per_person_cny': supplement,
                'standard_price_cny': standard, 'honors_prior_lower_quote': script['price_cny'] < standard,
            })
        reference = shared_reference(spec)
        result[key] = {
            'reference_script_id': reference['id'] if reference else None,
            'source_ref': policy['source_ref'],
            'base_price_cny': policy['base_price_cny'],
            'per_person_prices': prices,
            'usage': 'reference_script_id 只供人数未定时参考。每个档位是该人数和团型的最终每人价，'
                     '保留的旧低价与新人数折扣不叠加。另询同人数独团时可单列对应ID试算，不更改团型。多个方案用 quote_options。',
        }
        if spec.get('rate_service') == 'chinese_guide':
            result[key]['usage'] = ('已列日期的中文导游人均参考团费。人数未定可用 reference_script_id，'
                                    '试算不改变客户选择，成团和名额另核。多个方案用 quote_options。')
    return result


def delivered_markers(message, context):
    """One delivery can have two distinct pricing namespaces, but only one receipt."""
    from app.reception_v3 import au_fare_card

    marker = message.get('party_quote')
    if not isinstance(marker, dict):
        return []
    if 'shared_card' not in marker and 'pair' not in marker:
        return [marker]
    items = au_fare_card.members(marker)
    if not items or not message.get('content'):
        return []
    # As for an ordinary receipt, recover the sizes actually sent. Today's
    # size changes the next offer, never the calculation basis of the old one.
    profile = dict(context.get('profile') or {}, party_size=items[0].get('party_size'),
                   party_size_range=None, group_type='shared')
    if au_fare_card.current(marker, context['skills'], context.get('route_variant') or '', profile,
                            context.get('now'), content=message['content']):
        return items
    return []


def _previous_offer(context, route, table):
    """Recover only a delivered template whose exact terms still verify.

    Use the quoted sizes, not today's party profile. Comparisons and reference
    prices are not evidence of how many people have decided to travel.
    """
    if not party_windows.same_period(context, route, table.get('checked_scope')):
        return None
    for msg in reversed(context.get('messages') or []):
        if (msg.get('direction') != 'outgoing' or msg.get('private') or not msg.get('quote_template')
                or msg.get('status') not in ('simulated_delivered', 'submitted', 'sent', 'delivered', 'read')):
            continue
        marker = next((m for m in delivered_markers(msg, context) if m.get('route') == route), None)
        if not marker:
            from app.reception_v3.au_fare_card import ROUTES
            raw = msg.get('party_quote')
            if isinstance(raw, dict) and (raw.get('route') == route or 'pair' in raw and route in ROUTES):
                return None
            continue
        count = marker.get('party_size')
        group = marker.get('group_type')
        profile = {**(context.get('profile') or {}), 'party_size': count, 'party_size_range': None, 'group_type': group}
        if marker.get('scenario'):
            # A trial does not establish a party. Its audience came from the
            # verified profile, not the tier shown on the card.
            profile = context.get('profile') or {}
        if not still_applicable(marker, context['skills'], context.get('route_variant') or '', profile,
                                now=context.get('now')):
            # Don't fall through to an older offer after terms or market changed.
            return None
        options = marker.get('options')
        ids = options or [f'price_{group}_{count}' if count else table['reference_script_id']]
        prices = {p['script_id']: p for p in table['per_person_prices']}
        if not ids or any(key not in prices for key in ids):
            return None
        rates = {prices[key]['price_cny'] for key in ids}
        if len(rates) == 1:
            prior = next(iter(rates))
            for price in prices.values():
                if price['group_type'] == group:
                    price['change_per_person_vs_last_cny'] = price['price_cny'] - prior
        return {
            'message_id': msg.get('id'),
            'kind': 'comparison' if options or marker.get('scenario') else 'party' if count else 'reference',
            'group_type': group,
            'delivered_only': [
                {'party_size': prices[key]['party_size'] if options or count else None,
                 'price_cny': prices[key]['price_cny']} for key in ids
            ],
        }
    return None


def _party_terms(policy):
    """Group the actual selectable offers by head count, before dates are known."""
    from app.reception_v3.seasonal_quotes import group_quote
    group = policy['group_pricing']
    kinds = {}
    for key in group['discounts_per_person']:
        count = int(key)
        requested = 'private' if count >= group['private_from'] else 'undecided'
        comparison = group_quote({'price_cny': policy['bands'][0]['price_cny'], 'status': 'quoted'},
                                 group, count, requested)
        for option in comparison.get('options', []):
            kinds.setdefault(option['group_type'], []).append(count)
    return {'quote_sizes_by_group': kinds, 'private_only_from': group['private_from'],
            'holiday_ranges': policy.get('holiday_ranges', []),
            'unavailable_ranges': policy.get('unavailable_ranges', []),
            'advisor_months': policy.get('advisor_months', []),
            'usage': '按所问人数团型查价，区间跨档分开说明。核价条件不是客户档案，询价后只补日期时沿用该试算条件。特殊时段核具体日期。'}


SEASONAL_LOCALES = ('zh-Hant', 'zh-Hans')
PENDING_PRICE = ('用客户语言在 messages.text 解答已知事项，缺日期或人数可询问，费用说明待核实。'
                 '不写团费金额，script_id、quote_options 留空，is_trip_quote=false。')


def _comparable_departures(policy):
    """Only regular published departures can share a comparison card.

    Keep advisory or minimum-party dates on their individual review path.
    """
    if policy.get('schedule_mode') != 'fixed_dates':
        return set()
    return {row['script_id'] for row in policy.get('departures', [])
            if not row.get('advisory') and row.get('minimum_party_size') == 1}


def seasonal_delivery(bundle, route, locale, offers=None):
    """Describe the current product's actions. Only checked periods supply IDs."""
    spec = bundle['routes'].get(route, {})
    policy = spec.get('seasonal_pricing') or {}
    locales = SEASONAL_LOCALES if not bundle.get('market') and (policy.get('bands') or policy.get('departures')) else ()
    view = {'locale': locale, 'template_locales': list(locales), 'actions': []}
    if locale not in locales:
        return {**view, 'usage': '该语言无分季报价模板。' + PENDING_PRICE}
    if offers is not None:
        ids = list(dict.fromkeys(o['script_id'] for o in offers if o.get('route') == route))
        if not ids:
            return {**view, 'usage': '本次未核到可用模板。' + PENDING_PRICE}
        view['script_ids'] = ids
    view['actions'].append('script_id')
    usage = '仅用本轮同产品 quoted 的 script_id'
    if policy.get('group_pricing') and (offers is None or set(view['script_ids']) <= {
            s['id'] for s in spec['scripts'] if s.get('quote_group_type') and s.get('price_cny')}):
        view['actions'].append('quote_options')
        usage += ' 或 options 中的 quote_script_id，多个团型或人数用 quote_options'
    elif (comparable := _comparable_departures(policy)) and (
            offers is None or set(view['script_ids']) <= comparable):
        view['actions'].append('quote_options')
        usage += '；比较多个普通团期时逐月核价，用 quote_options 引用各月已核的 script_id'
    view['usage'] = usage + '，text 留空。系统显示产品和核价日期，额外条件另发文字。'
    return view


def _seasonal_option(bundle, route, start, end, option, scope=None):
    """Identify one dated offer using the checked product, rate and active terms."""
    key = option.get('quote_script_id') or option.get('script_id')
    if not key or not start or not end:
        return None
    spec = bundle['routes'].get(route, {})
    script = next((s for s in spec.get('scripts', []) if s.get('id') == key
                   and s.get('status') == 'active'), None)
    policy = spec.get('seasonal_pricing')
    if not script or not policy or not option.get('price_cny'):
        return None
    # Validate the active catalog template itself (never customer or model
    # prose). Fixed departures have no separate amount field on their script.
    if text_amounts(script['answer_text']) != {option['price_cny']}:
        return None
    if option.get('quote_script_id'):
        if (script.get('price_cny'), script.get('party_size_min'), script.get('quote_group_type')) != (
                option.get('price_cny'), option.get('party_size'), option.get('group_type')):
            return None
        scope = option
    elif not scope:
        return None
    count, group = scope.get('party_size'), scope.get('group_type', 'undecided')
    terms = [route, spec.get('name'), start, end, key, policy, script['answer_text'], option['price_cny'],
             count, group, (bundle.get('market') or {}).get('id')]
    if scope.get('reference_window'):
        terms.append(scope['reference_window'])
    return {'route': route, 'start': start, 'end': end, 'script_id': key,
            'party_size': count, 'group_type': group,
            'terms': hashlib.sha256(json.dumps(terms, sort_keys=True).encode()).hexdigest()}


def _reference_departures(bundle, route, scope, now, profile):
    """Rebuild one whole reference from the active calendar, never from example dates."""
    from app.reception_v3.seasonal_quotes import departure_quote

    policy = bundle['routes'].get(route, {}).get('seasonal_pricing') or {}
    regular = _comparable_departures(policy)
    window = scope.get('reference_window')
    count, group = scope.get('party_size'), scope.get('group_type')
    if (not regular or bundle.get('market') or not now or not isinstance(window, list)
            or len(window) != 2 or not all(isinstance(d, str) for d in window)
            or (count is not None and (type(count) is not int or count < 1))
            or count != (profile.get('party_size') or profile.get('party_size_min'))
            or group not in ('shared', 'undecided') or profile.get('group_type') == 'private'
            or profile.get('guest_segment') == 'custom' or _dated_request(route, profile, (), ())):
        return []
    start, end = window
    rows = sorted((row for row in policy['departures'] if start <= row['date'] <= end
                   and row['script_id'] in regular), key=lambda row: row['date'])
    if len(rows) < 2:
        # A single month is not an unrestricted reference unless it is the
        # complete, remaining regular programme.
        from app.reception_v3.starting_prices import regular_window
        if not rows or window != regular_window(bundle, route, now, profile):
            return []
    if not _shared_party_eligible(bundle, route, rows[0]['date'], now, profile):
        return []
    offers = []
    for row in rows:
        day = row['date']
        result = departure_quote(bundle, route, day, day, now, party_size=count, group_type=group,
                                 traveler_profile=profile)
        if result.get('status') != 'quoted' or result.get('script_id') != row['script_id']:
            return []
        offer = _seasonal_option(bundle, route, day, day, result, scope)
        if not offer:
            return []
        offers.append(dict(offer, reference_window=window))
    return offers


def _reference_view(spec, offers):
    policy = spec['seasonal_pricing']
    rates = {r['script_id']: r['price_cny'] for r in policy['departures']}
    ids = [o['script_id'] for o in offers]
    amounts = [rates[key] for key in ids]
    return dict(status='quoted', quote_options=ids, departures=[o['start'] for o in offers],
                per_person_cny_by_date={o['start']: rates[o['script_id']] for o in offers},
                minimum_cny=min(amounts), maximum_cny=max(amounts), unit='per_person')


DIRECT_FARE = 'price_checked_fare'


def floor_id(route):
    """A seasonal starting fare cannot be borrowed by another product."""
    return 'price_start_' + route if route else ''


def direct_action(script_id, route):
    return bool(script_id) and script_id in (DIRECT_FARE, floor_id(route))


def completion_profile(decision, context):
    """Presentation completion alone cannot supply new traveler conditions."""
    if context.get('event') != 'introduction_completed' or context.get('buffered_questions'):
        return decision
    from app.reception_v3.consultation import PARTY_FIELDS
    from app.reception_v3.departure_evidence import DATES

    fixed = {*DATES, *PARTY_FIELDS, 'group_type', 'guest_segment', 'group_type_evidence',
             '_departure_check', '_offered_departure_check', '_route_checks'}
    profile = {k: v for k, v in decision.get('profile', {}).items() if k not in fixed}
    evidence = [n for n in decision.get('need_evidence', [])
                if n.get('topic') not in ('party', 'departure', 'travel_scope')]
    if (profile == decision.get('profile', {}) and not decision.get('party_evidence')
            and evidence == decision.get('need_evidence', [])):
        return decision
    return dict(decision, profile=profile, need_evidence=evidence, party_evidence=None)


def _shared_party_eligible(bundle, route, day, now, profile):
    """A published shared reference must also cover the upper end of a stated range."""
    from app.reception_v3.consultation import party_bounds
    from app.reception_v3.seasonal_quotes import departure_quote
    interval = profile.get('party_size_range')
    if not interval:
        return True
    bounds = party_bounds(interval)
    if not bounds:
        return False
    result = departure_quote(bundle, route, day, day, now, party_size=bounds[1],
                             group_type='shared', traveler_profile=profile)
    return result.get('status') == 'quoted'


def current_period(context, profile):
    """A new unresolved date ({}) must not silently reuse a previous window."""
    from app.reception_v3.consultation import product_title_only
    from app.reception_v3.fare_date_source import needs_scope, quoted_tour_window
    from app.reception_v3.seasonal_quotes import explicit_date_window, mentions_departure_time, month_answer_window
    incoming = [m for m in context.get('messages', []) if m.get('direction') == 'incoming' and not m.get('private')]
    by_id = {m['id']: m for m in incoming if m.get('id')}
    periods = []
    for item in context.get('buffered_questions') or incoming[-1:]:
        message = item if isinstance(item, dict) else {'id': item}
        text = message.get('content') or by_id.get(message.get('id'), {}).get('content')
        if not text:
            return {}
        if product_title_only(text, context['skills']['routes']):
            continue
        market = bool(context['skills'].get('market'))
        if needs_scope(text, separate_transport=market):
            # The service and rate checks must agree about the calendar and
            # the leg. Leave uncertain dates to an explicit, scoped lookup.
            period = quoted_tour_window(context, text) if market else None
            if not period:
                return {}
        else:
            period = explicit_date_window(text)
        if not period and context.get('now'):
            period = month_answer_window(text, context['now'], profile.get('departure_window') or '')
        if period:
            periods.append(period)
        elif mentions_departure_time(text) or re.search(r'(?<!\d)20\d{2}年', text):
            return {}
    if periods:
        if context['skills'].get('market'):
            from app.reception_v3 import fare_date_source
            if (fare_date_source.current(context) or {}).get('ambiguous'):
                return {}
        return periods[0] if len(periods) == 1 else {}
    travel = (context.get('route_understanding') or {}).get('travel_time') or {}
    if travel.get('start') or travel.get('end'):
        return {}
    return None


def customer_period(context, route, profile):
    """Only use an unambiguous customer window for one-click quoting.

    {} means there is a date condition but it needs the normal quote tool.
    None means the customer can be offered an unrestricted reference.
    """
    fresh = current_period(context, profile)
    if fresh is not None:
        return fresh
    if not _dated_request(route, profile, (), ()):
        return None
    saved = None
    if profile.get('departure_date_start') and profile.get('departure_date_end'):
        saved = dict(start=profile['departure_date_start'], end=profile['departure_date_end'])
    for key in ('_departure_check', '_offered_departure_check'):
        check = profile.get(key) or {}
        if check.get('route') == route and check.get('origin') == 'customer' and check.get('start') and check.get('end'):
            if saved and any(check[k] != saved[k] for k in ('start', 'end')):
                return {}
            saved = dict(start=check['start'], end=check['end'])
    return saved or {}


def _direct_offers(context, route, profile):
    """Materialise a reference or dated fare from current facts, never from a model amount."""
    from app.reception_v3.markets import reply_locale
    from app.reception_v3.seasonal_quotes import departure_quote
    from app.reception_v3.starting_prices import regular_window
    bundle, now = context['skills'], context.get('now')
    policy = bundle['routes'].get(route, {}).get('seasonal_pricing') or {}
    state = context.get('state') or {}
    completing = (context.get('event') == 'introduction_completed'
                  and route == context.get('route_variant') == state.get('introduction_route')
                  and route in state.get('completed_introductions', [])
                  and not any(state.get(k) for k in ('handoff', 'opt_out', 'await_customer')))
    if (not now or (context.get('event') != 'customer_message' and not completing) or bundle.get('market')
            or policy.get('schedule_mode') != 'fixed_dates' or reply_locale(bundle, profile) not in SEASONAL_LOCALES):
        return None
    count = profile.get('party_size') or profile.get('party_size_min')
    group = profile.get('group_type', 'undecided')
    if (group not in ('shared', 'undecided') or profile.get('guest_segment') == 'custom'
            or count is not None and (type(count) is not int or count < 1)):
        return []
    scope = dict(party_size=count, group_type=group)
    period = customer_period(context, route, profile)
    if period is None:
        scope['reference_window'] = regular_window(bundle, route, now, profile)
        return _reference_departures(bundle, route, scope, now, profile)
    if not period:
        return []
    result = departure_quote(bundle, route, period['start'], period['end'], now, **scope, traveler_profile=profile)
    if (result.get('status') != 'quoted' or result.get('script_id') not in _comparable_departures(policy)
            or not _shared_party_eligible(bundle, route, result['departure_start'], now, profile)):
        return []
    offer = _seasonal_option(bundle, route, result['departure_start'], result['departure_end'], result, scope)
    return [offer] if offer else []


def direct_fare(context, route):
    """Give the model one explicit delivery choice. No date or offer is committed here."""
    offers = _direct_offers(context, route, context.get('profile') or {})
    if offers is None:
        return None
    if not offers:
        return dict(status='check_required', instruction='按客户条件用 get_departure_quote 核价，不套全年起价。')
    view = _reference_view(context['skills']['routes'][route], offers)
    del view['quote_options']
    if offers[0].get('reference_window'):
        view['status'] = 'reference'
    return dict(view, currency='CNY', group_type='shared', script_id=DIRECT_FARE,
                instruction='客户问价且条件相符，直接选此 script_id，text 留空。也要行程时 include_itinerary=true，仅问价填 false。'
                            '系统列明已核拼团团期、费用及含与不含。参考团期不代表客户选择。')


def _floor_available(context, route, profile):
    from app.reception_v3.markets import reply_locale
    bundle = context['skills']
    policy = bundle['routes'].get(route, {}).get('seasonal_pricing') or {}
    return (context.get('now') and context.get('event') == 'customer_message' and not bundle.get('market')
            and policy.get('bands') and policy.get('schedule_mode') != 'fixed_dates'
            and reply_locale(bundle, profile) in SEASONAL_LOCALES and profile.get('guest_segment') != 'custom'
            and not profile.get('party_size_range') and not _dated_request(route, profile, (), ())
            and customer_period(context, route, profile) is None)


def catalog_examples(context):
    """Offer executable examples without opening a route or showing every rate table."""
    from app.reception_v3.starting_prices import reference
    bundle, profile = context['skills'], context.get('profile') or {}
    if (context.get('route_variant') or profile.get('discussion_route') or bundle.get('market')
            or not context.get('now') or context.get('event') != 'customer_message'):
        return {}
    enabled = set(bundle.get('routing', {}).get('enabled_route_variants') or [])
    examples = {}
    for route, spec in bundle['routes'].items():
        if (route not in enabled or spec.get('enabled', True) is not True
                or spec.get('status', 'active') != 'active' or not _floor_available(context, route, profile)):
            continue
        floor = reference(bundle, route, context['now'], profile)
        if not floor or floor.get('status') != 'reference' or not floor.get('examples'):
            continue
        examples[route] = {'from_cny': floor['price_cny'], 'script_id': floor_id(route)}
    if not examples:
        return {}
    return {'offers': examples, 'usage': (
        '只问大致团费、还未选线时，可选符合已谈目的地的一条举例，messages 填 route、对应 script_id、'
        'include_itinerary=false，text 留空，不改选线。系统按当前条件列人民币人均起价。'
        '问其他币种另说明汇率待查。只问机票或服务不用此表。')}


def starting_fare(context, route):
    """Offer one pricing action for a checked date or an undated reference."""
    from app.reception_v3.starting_prices import reference
    if direct := direct_fare(context, route):
        return direct
    from app.reception_v3.fare_scenario import trial_quantity, _reference_scope, reference_profile
    profile = context.get('profile') or {}
    if size := trial_quantity(context, route):
        spec = context['skills']['routes'][route]
        scope = _reference_scope(route, spec, size)
        trial = reference_profile(scope, spec, route, profile)
        floor = _reference_at(context['skills'], route, context['now'], trial) if trial else {}
        if scope and _backed_floor(floor, spec, scope):
            # Keep the backing date and tier out of the model's action menu.
            # An example must not look like a date chosen by the customer.
            return dict(status='reference', price_cny=floor['price_cny'], currency='CNY', unit='per_person',
                        party_size=size, group_type=scope['group_type'], message=_reference_action(scope),
                        instruction='日期未定且问这档试算时，直接用 message，不查示例日期、不更改客户人数团型。具体日期另核。')
        return dict(status='check_required', instruction='暂无这档有效起价，不能套用其他人数。')
    floor = reference(context['skills'], route, context['now'], profile)
    if floor and floor.get('status') == 'reference' and _floor_available(context, route, profile):
        return dict(floor, script_id=floor_id(route),
                    instruction='仅日期未定且询问参考预算时，选此编号、text 留空。系统列出团型和人均起价。明确日期须另查团期。')
    return floor


def _reference_action(scope):
    return dict(route=scope['route'], script_id=scope['script_id'], include_itinerary=False, is_trip_quote=True)


def _backed_floor(floor, spec, scope):
    if floor.get('status') != 'reference' or len(floor.get('examples') or []) != 1:
        return False
    example = floor['examples'][0]
    return (example.get('group_type') == scope['group_type']
            and any(s.get('id') == example.get('script_id') and s.get('status') == 'active'
                    and s.get('price_cny') == floor.get('price_cny')
                    and s.get('quote_group_type') == scope['group_type']
                    and s.get('party_size_min') == scope['party_size'] for s in spec.get('scripts', [])))


def _floor_text(context, route, profile):
    """Render the selected price action from current facts, never assistant prose."""
    bundle = context['skills']
    if not _floor_available(context, route, profile):
        return None
    floor = _reference_at(bundle, route, context['now'], profile)
    if floor.get('status') != 'reference':
        return None
    return reference_text(bundle, route, profile, floor)


def reference_text(bundle, route, profile, floor):
    from app.reception_v3.markets import reply_locale
    if not floor.get('examples'):
        return None
    example = floor['examples'][0]
    group = '獨立成團' if example['group_type'] == 'private' else '拼團'
    size = profile.get('party_size')
    basis = f'{size} 位{group}' if size else group
    year = example['example_departure'][:4]
    name = bundle['routes'][route]['name']
    text = (f"【{name}】{year} 年{basis}參考團費，每人人民幣 {floor['price_cny']:,} 元起。"
            "實際團費依出發日期和人數核對，名額另確認。")
    return _simplified().convert(text) if reply_locale(bundle, profile) == 'zh-Hans' else text


def resolve_direct_fares(context, decision, content_route, checked, departure_checks):
    """Expand the alias before normal catalog validation, preserving all other message fields."""
    for message in decision['messages']:
        route = message.get('route') or content_route
        if (not direct_action(message.get('script_id'), route) or message.get('text') or message.get('quote_options')
                or message.get('asset_keys') or message.get('material_rule_id')):
            continue
        profile = _quote_profile(context.get('profile') or {}, completion_profile(decision, context))
        if message['script_id'] == floor_id(route):
            from app.reception_v3.fare_scenario import for_product, trial_quantity
            # An alias offered for a specific scenario must never degrade to a
            # public or previously saved rate, even when a note was rejected.
            if trial_quantity(context, route) and not decision.get('_fare_scenario'):
                decision['_trial_needs_terms'] = route
                continue
            profile = for_product(decision, route, profile, context['skills']['routes'].get(route, {}))
            if (route not in departure_checks and decision.get('_trial_needs_terms') != route and not message.get('budget')
                    and not any(o.get('route') == route for o in checked)
                    and (text := _floor_text(context, route, profile))):
                message.update(text=text, is_trip_quote=True, script_id='')
            continue
        existing = [q for q in checked if q['route'] == route]
        if existing and existing[0].get('party_reference'):
            # A whole comparison has one handle, scoped to the last checked
            # window. It cannot be re-used for a changed party or failed lookup.
            latest = departure_checks.get(route) or {}
            if (not decision.get('party_evidence') and not message.get('budget')
                    and (not latest or (latest.get('result') or {}).get('status') == 'quoted'
                         and all(latest.get(k) == existing[0][k] for k in ('start', 'end')))
                    and seasonal_applicable(existing, context['skills'], context.get('now'), profile)):
                message.update(script_id='', quote_options=[o['script_id'] for o in existing])
            continue
        offers = _direct_offers(context, route, profile)
        if not offers:
            continue
        if route in departure_checks or existing:
            # A newer query, including an unavailable date, cannot be replaced
            # by a general reference from the beginning of the turn.
            latest = (departure_checks.get(route) or {}).get('result') or {}
            if (latest and latest.get('status') not in ('quoted', 'ask_date')
                    or latest.get('status') == 'ask_date' and (latest.get('minimum_party_size')
                        or not all(o.get('reference_window') and o['start'] in latest.get('departure_examples', [])
                                   for o in existing))
                    or [q['script_id'] for q in existing] != [q['script_id'] for q in offers]):
                continue
            offers = existing
        else:
            checked.extend(offers)
        if len(offers) == 1:
            message['script_id'] = offers[0]['script_id']
        else:
            message.update(script_id='', quote_options=[q['script_id'] for q in offers])


REFERENCE_USAGE = ('客户未选月份。整组复制 reference_quote.quote_options，text 留空，'
                   '仅问团费时 include_itinerary=false。系统按团期列价，其他答复也无需重复金额。'
                   '不单选某档或记作客户日期。')


def _party_reference(bundle, route, check, now, profile):
    """Price each published example in the same window without choosing a party for the customer."""
    from app.reception_v3.consultation import PARTY_FIELDS
    from app.reception_v3.seasonal_quotes import departure_quote

    spec = bundle['routes'].get(route, {})
    policy = (spec.get('seasonal_pricing') or {}).get('group_pricing') or {}
    start, end = check.get('start'), check.get('end')
    if (not policy or not now or not isinstance(start, str) or not isinstance(end, str) or bundle.get('market')
            or profile.get('guest_segment') == 'custom'
            or profile.get('group_type') not in (None, 'undecided') or any(profile.get(k) for k in PARTY_FIELDS)):
        return []
    scope = dict(route=route, start=start, end=end)
    result = departure_quote(bundle, route, start, end, now, party_size=None, group_type='undecided',
                             traveler_profile=profile)
    if (result.get('status') != 'quoted' or result.get('price_kind') != 'reference'
            or not result.get('price_cny')):
        return []
    offers = []
    for count in sorted(map(int, policy['discounts_per_person'])):
        group = 'private' if count >= policy['private_from'] else 'shared'
        sample = departure_quote(bundle, route, start, end, now, party_size=count, group_type=group,
                                 traveler_profile=profile)
        if (sample.get('status') != 'quoted' or len(sample.get('options') or []) != 1
                or sample.get('base_price_cny') != result['price_cny']):
            return []
        offer = _seasonal_option(bundle, route, start, end, sample['options'][0])
        if not offer or offer['party_size'] != count or offer['group_type'] != group:
            return []
        offers.append(dict(offer, party_reference=scope))
    return offers if len(offers) > 1 else []


def _party_reference_view(spec, offers):
    catalog = {s['id']: s for s in spec['scripts'] if s.get('status') == 'active'}
    return dict(script_id=DIRECT_FARE, quote_options=[o['script_id'] for o in offers],
                examples=[dict(party_size=o['party_size'], group_type=o['group_type'],
                               price_cny=catalog[o['script_id']]['price_cny']) for o in offers],
                usage='同行人數未定，報價選此 script_id 即列出整組試算，text 留空。'
                      '僅供按人數比較，不記為已選團型、人數或已訂。')


def scoped_period(context, route, period, checked, *, window=None, first_lookup=None):
    """Expose delivery only when this exact option is checked again.

    A tool call is not a delivery. Keep all date windows until rendering so
    a second lookup cannot overwrite an earlier one for the same product.
    """
    from app.reception_v3.contact_policy import DELIVERED
    if first_lookup is not None:
        # A subsequent enquiry, even a failed one, supersedes the entire range.
        checked[:] = [o for o in checked if o.get('route') != route
                      or not (o.get('reference_window') or o.get('party_reference'))]
    if (first_lookup and context.get('event') == 'customer_message' and period.get('status') == 'ask_date'
            and period.get('departure_examples') and not period.get('minimum_party_size')
            and not period.get('reason_code') and period.get('checked_scope')):
        from app.reception_v3.markets import reply_locale
        profile = context.get('profile') or {}
        scope = period['checked_scope']
        locale = reply_locale(context['skills'], profile)
        if (scope.get('route') == route and customer_period(context, route, profile) is None
                and locale in SEASONAL_LOCALES):
            scope = dict(scope, reference_window=[scope['start'], scope['end']])
            offers = _reference_departures(context['skills'], route, scope, context.get('now'), profile)
            if offers and all(o['start'] in period['departure_examples'] for o in offers):
                checked.extend(offers)
                return dict(period, reference_quote=_reference_view(context['skills']['routes'][route], offers),
                            delivery=dict(actions=['quote_options'], usage=REFERENCE_USAGE))
    if period.get('status') != 'quoted' or period.get('route_variant', route) != route:
        return period
    dates = window or period
    start = dates.get('start') or period.get('departure_start')
    end = dates.get('end') or period.get('departure_end') or start
    scope = period.get('checked_scope') or window or {}
    if (period.get('price_kind') == 'reference' and not period.get('options')
            and not scope.get('party_size') and scope.get('group_type') in (None, 'undecided')
            and context.get('event') == 'customer_message' and not context.get('route_understanding')
            and not any(o.get('route') == route for o in checked)):
        from app.reception_v3.markets import reply_locale
        profile = context.get('profile') or {}
        locale = reply_locale(context['skills'], profile)
        if locale in SEASONAL_LOCALES and (examples := _party_reference(
                context['skills'], route, dict(start=start, end=end), context.get('now'), profile)):
            checked.extend(examples)
            reference = _party_reference_view(context['skills']['routes'][route], examples)
            return dict(period, reference_quote=reference, usage=reference['usage'],
                        delivery=dict(actions=['script_id', 'quote_options'], script_ids=[DIRECT_FARE],
                                      usage=reference['usage'], locale=locale))
    single = not period.get('options')
    options = []
    offers = []
    for option in [period] if single else period['options']:
        offer = _seasonal_option(context['skills'], route, start, end, option, period.get('checked_scope') or window)
        if not offer:
            options.append(option)
            continue
        offers.append(offer)
        if offer not in checked:
            checked.append(offer)
        sent = next((m['id'] for m in reversed(context.get('messages') or [])
                     if m.get('id') and m.get('direction') == 'outgoing' and not m.get('private')
                     and m.get('status') in DELIVERED and m.get('quote_template')
                     and offer in (m.get('seasonal_quotes') or [])), None)
        options.append({**option, 'delivered_message_id': sent})
    from app.reception_v3.markets import reply_locale
    locale = reply_locale(context['skills'], context.get('profile'))
    from app.reception_v3.scheduled_departures import fare_issue
    delivery = seasonal_delivery(context['skills'], route, locale, offers)
    result = dict(options[0]) if single else {**period, 'options': options}
    if issue := fare_issue(context['skills'], route, offers, context):
        # Keep dates and conditions available without proposing a sale action.
        delivery = dict(actions=[], usage=issue[1], reason=issue[0])
        for key in ('price_cny', 'single_supplement_cny', 'script_id'):
            result.pop(key, None)
    result['delivery'] = delivery
    if not delivery['actions']:
        result['usage'] = delivery['usage']
    return result


def scoped_lookup(context, route, checks, checked, implicit, *, first_lookup, requested):
    """Keep checked alternatives local to this query, separate from customer dates."""
    from app.reception_v3.seasonal_quotes import departure_quote, nonholiday_quote
    from app.reception_v3.travel_dates import departure_view

    check = checks[route]
    # A later explicit query (even a failed one) replaces only this product's
    # implicit offers. Preserve all explicit checks for comparisons.
    if prior := implicit.pop(route, None):
        checked[:] = [offer for offer in checked if offer not in prior]
    result = scoped_period(context, route, departure_view(check, checks), checked,
                           window=check, first_lookup=first_lookup)
    # A schedule suggestion is not a price or an agreed change of date.
    # Resolve the bounded set of nearby regular departures here instead of
    # sending the model through a tool round for each date.
    if (result.get('status') == 'ask_date' and result.get('suggested_departures')
            and context.get('event') == 'customer_message' and not context['skills'].get('market')
            and not context['skills']['routes'][route].get('seasonal_pricing')):
        verified = []
        for day in result['suggested_departures'][:3]:
            alt = departure_quote(context['skills'], route, day, day, context['now'],
                                  party_size=check['party_size'], group_type=check['group_type'],
                                  traveler_profile=context.get('profile'))
            if (alt.get('status') == 'not_seasonal' and alt.get('availability_checked')
                    and alt.get('departure_examples') == [day]):
                verified.append(day)
        return dict(result, suggested_departures=verified, checked_alternatives={
            'route': route, 'departure_examples': verified, 'inventory_confirmed': False,
            'usage': '所列替代日已逐日核實班期，可直接比較。未確認改期、名額或費用。'})
    if (result.get('status') != 'holiday' or context.get('event') != 'customer_message'
            or context['skills'].get('market')):
        return result
    profile = context.get('profile') or {}
    regular = nonholiday_quote(context['skills'], result['checked_scope'], context['now'], profile)
    if not regular:
        return result
    scope = regular['checked_scope']
    if requested and not (requested['start'] <= scope['start'] <= scope['end'] <= requested['end']):
        return result
    offers = []
    view = scoped_period(context, route, regular, offers, window=scope)
    if not view['delivery']['actions'] or len(offers) != len(regular.get('options') or [regular]):
        return result
    implicit[route] = [offer for offer in offers if offer not in checked]
    checked.extend(implicit[route])
    return dict(result, regular_period=view,
                usage='長假部分不能報普通價。若詢價，可直接按 regular_period 的日期與 delivery 報價，'
                      '說明適用時段，保留客人原日期。')


def seasonal_markers(checked, route, message, *, include_ambiguous=False):
    """Recheck every possible window, but never attest an ambiguous date."""
    ids = message.get('quote_options') or [message.get('script_id')]
    if (not checked or message.get('text') or message.get('material_rule_id') or not all(ids)
            or len(set(ids)) != len(ids) or message.get('quote_options') and message.get('script_id')):
        return []
    matches = []
    for key in ids:
        found = [q for q in checked if isinstance(q, dict) and q.get('route') == route and q.get('script_id') == key]
        if not found or (not include_ambiguous and len(found) != 1):
            return []
        matches.extend(found)
    return matches


@lru_cache(maxsize=1)
def _simplified():
    from opencc import OpenCC
    return OpenCC('t2s')


def seasonal_text(spec, message, offers, template, profile, locale):
    """Render checked templates only. Never convert or relabel model-authored text."""
    from app.reception_v3.traveler_documents import scoped_text

    # Each option can match several checked windows. Only combine equal fares
    # inside identical windows, so the lower seasonal rate cannot span both.
    windows = {}
    for offer in offers:
        start, end = offer['start'], offer['end']
        label = start if start == end else f'{start}～{end}'
        windows.setdefault(offer['script_id'], []).append(label)
    groups = {}
    for key, labels in windows.items():
        groups.setdefault(tuple(sorted(set(labels))), []).append(key)
    policy = spec['seasonal_pricing']
    # Published single-day offers already carry the exact departure in their
    # own title block. Their lookup window may be a much wider search range.
    dated = {row['script_id'] for field in ('departures', 'special_departures') for row in policy.get(field, [])}
    if message.get('script_id') in dated:
        text = template
        if offers[0].get('reference_window'):
            text = '已核團期參考，名額另確認。\n' + text
    elif message.get('quote_options') and set(windows) <= _comparable_departures(policy):
        # Keep the published date and price together. Share only identical
        # headings and terms; never transfer one month's benefits to another.
        catalog = {s['id']: s['answer_text'] for s in spec['scripts'] if s.get('status') == 'active'}
        cards = [catalog[key].splitlines() for key in windows]
        first = cards[0]
        if offers[0].get('reference_window'):
            # Preserve different terms verbatim. Condense only identical approved
            # layouts where the price is the sole variable in the fare line.
            view = _reference_view(spec, offers)
            rates = {row['script_id']: row['price_cny'] for row in policy['departures']}
            normalized = [card[2].replace(f'{rates[key]:,}', '{price}', 1)
                          for key, card in zip(windows, cards) if len(card) >= 3]
            if (len(normalized) == len(cards) and len(set(normalized)) == 1 and '{price}' in normalized[0]
                    and all(c[0] == first[0] and c[3:] == first[3:] for c in cards)):
                bounds = '～'.join(dict.fromkeys(f"{view[k]:,}" for k in ('minimum_cny', 'maximum_cny')))
                by_rate = {}
                for day, amount in view['per_person_cny_by_date'].items():
                    by_rate.setdefault(amount, []).append(day)
                periods = ['、'.join(days) + (f'　每人 {amount:,} 元' if len(by_rate) > 1 else '')
                           for amount, days in by_rate.items()]
                text = '\n'.join([first[0], normalized[0].replace('{price}', bounds),
                                  '參考團期', *periods, *first[3:], '實際團費依所選月份核對，名額另確認。'])
            else:
                text = '已核團期參考，名額另確認。\n' + '\n\n'.join(catalog[key] for key in windows)
        elif all(len(card) >= 3 and card[0] == first[0] and card[3:] == first[3:] for card in cards):
            text = '\n'.join([first[0], *(line for card in cards for line in card[1:3]), *first[3:]])
        else:
            text = '\n\n'.join(catalog[key] for key in windows)
    else:
        title, _, body = template.partition('\n')
        if not title.startswith('【'):
            title, body = f"【{spec['name']}】", template
        lines = [title]
        if offers[0].get('party_reference'):
            lines.append('不同人數的團費試算，實際按同行人數和團型核對。')
        for labels, keys in groups.items():
            lines.append('出發查價範圍：' + '、'.join(labels))
            lines.append(comparison_text(spec, keys) if message.get('quote_options') else body)
        text = '\n'.join(lines)
    text = scoped_text(text, profile)
    return _simplified().convert(text) if locale == 'zh-Hans' else text


def seasonal_context(selected, profile, route, comparison):
    """Bind a draft to customer facts separately from the trial inputs."""
    from app.reception_v3.traveler_documents import status
    fields = ['group_type', 'departure_window', 'departure_date_start', 'departure_date_end', 'holiday_window']
    if not comparison:
        fields.extend(('party_size', 'party_size_min', 'party_size_range'))
    checks = [(c.get('start'), c.get('end')) for c in (
        profile.get('_departure_check'), profile.get('_offered_departure_check'))
        if isinstance(c, dict) and c.get('route') == route and c.get('origin') != 'query']
    scope = [selected, profile.get('discussion_route') == route, status(profile), checks,
             {k: profile.get(k) for k in fields}]
    return {'comparison': comparison, 'digest': hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()}


def seasonal_applicable(offers, bundle, now, profile):
    """Apply the actual calendar again, including notice, special dates and group eligibility."""
    from app.reception_v3.seasonal_quotes import departure_quote
    if not isinstance(offers, list) or not offers:
        return False
    if any(isinstance(o, dict) and 'party_reference' in o for o in offers):
        return isinstance(offers[0], dict) and offers == _party_reference(
            bundle, offers[0].get('route'), offers[0], now, profile)
    if any(isinstance(o, dict) and 'reference_window' in o for o in offers):
        # A broad enquiry never authorizes a single, hand-picked low departure.
        return isinstance(offers[0], dict) and offers == _reference_departures(
            bundle, offers[0].get('route'), offers[0], now, profile)
    for offer in offers:
        if (not isinstance(offer, dict)
                or not all(isinstance(offer.get(k), str) and offer[k] for k in ('route', 'start', 'end', 'script_id', 'terms'))
                or offer.get('group_type') not in ('shared', 'private', 'undecided')
                or (offer.get('party_size') is not None and (type(offer['party_size']) is not int or offer['party_size'] < 1))):
            return False
        route, start, end = offer['route'], offer['start'], offer['end']
        result = departure_quote(bundle, route, start, end, now, party_size=offer.get('party_size'),
                                 group_type=offer['group_type'], traveler_profile=profile)
        if result.get('status') != 'quoted' or not any(
                _seasonal_option(bundle, route, start, end, option, offer) == offer
                for option in result.get('options') or [result]):
            return False
        if (result.get('special_departure')
                or (bundle['routes'][route].get('seasonal_pricing') or {}).get('schedule_mode') == 'fixed_dates'):
            if len(offers) == 1:
                start_bound, end_bound = profile.get('departure_date_start'), profile.get('departure_date_end')
                request = profile.get('_departure_check') or {}
                if request.get('route') == route and request.get('origin') == 'customer':
                    start_bound = start_bound or request.get('start')
                    end_bound = end_bound or request.get('end')
                day = result['departure_start']
                if any(v and not isinstance(v, str) for v in (start_bound, end_bound)):
                    return False
                if (start_bound and day < start_bound) or (end_bound and day > end_bound):
                    return False
            # Minimum-size and advisory departures are not comparable, but
            # are still subject to the customer's actual eligibility.
            count = profile.get('party_size') or profile.get('party_size_min')
            group = profile.get('group_type') or offer['group_type']
            if (profile.get('guest_segment') == 'custom' or (count is not None and (type(count) is not int or count < 1))
                    or group not in ('shared', 'undecided')
                    or not _shared_party_eligible(bundle, route, result['departure_start'], now, profile)):
                return False
            if (count, group) != (offer.get('party_size'), offer['group_type']):
                current = departure_quote(bundle, route, start, end, now, party_size=count,
                                          group_type=group, traveler_profile=profile)
                if current.get('status') != 'quoted' or current.get('script_id') != offer['script_id']:
                    return False
    return True


def delivered_window(context, route):
    """Recheck one delivered comparison basis. It never becomes a customer date."""
    from app.reception_v3.contact_policy import DELIVERED
    from app.reception_v3.seasonal_quotes import mentions_departure_time
    bundle, profile = context['skills'], context.get('profile') or {}
    policy = bundle['routes'].get(route, {}).get('seasonal_pricing') or {}
    if (not policy.get('group_pricing') or not context.get('now') or bundle.get('market')
            or context.get('event') != 'customer_message' or not context.get('buffered_questions')
            or any(mentions_departure_time(q.get('content') or '') for q in context['buffered_questions'])):
        return None
    for m in reversed(context.get('messages', [])):
        if (m.get('direction') != 'outgoing' or m.get('status') not in DELIVERED
                or m.get('private') or not m.get('quote_template')):
            continue
        offers = m.get('seasonal_quotes')
        if not isinstance(offers, list) or len(offers) != 1 or not isinstance(offers[0], dict):
            return None
        offer = offers[0]
        if (offer.get('route') != route or offer.get('reference_window')
                or m.get('seasonal_context') != seasonal_context(
                    context.get('route_variant') or '', profile, route, False)
                or not seasonal_applicable(offers, bundle, context['now'], profile)):
            return None
        return dict(route=route, start=offer['start'], end=offer['end'], origin='delivery')
    return None


def turn_pricing(context, routes, prepared=None, *, checked=None, checks=None):
    """One price view per loaded product. Keep checked dates separate from options."""
    from app.reception_v3.reference_cards import public_terms

    bundle = context['skills']
    relevant = {r: spec for r, spec in bundle['routes'].items() if r in routes}
    party = {r for r, spec in relevant.items() if spec.get('party_pricing')}
    result = pricing_evidence(bundle, route_ids=party)
    for route, spec in relevant.items():
        seasonal = spec.get('seasonal_pricing') or {}
        if seasonal.get('group_pricing'):
            result[route] = _party_terms(seasonal)
        elif route in party:
            table = result[route]
            profile = context.get('profile') or {}
            window = party_windows.review(context, route, profile, checks=checks)
            if not party_windows.available(window):
                usage = ('待核对日期归属。参团日询价可用 lookup 调用 get_departure_quote，按客户询价人数和团型核算。'
                         if window and window.get('lookup') else party_windows.UNAVAILABLE)
                result[route] = dict(window, usage=usage)
                continue
            if policy := party_windows.calendar_for(spec):
                from app.reception_v3.inbound_terms import fare_selection, reference_party, requested_fare
                from app.reception_v3.fare_delivery import party_delivery
                # A lookup belongs to the scenario the model asked about.
                # The stored party remains available as a customer fact, never
                # as a second delivery action for the same lookup.
                check = (checks or {}).get(route)
                asked = requested_fare(check, spec) if bundle.get('market') else None
                if (asked and check.get('route') == route and not check.get('comparison_days')
                        and window and window.get('departure_examples') == check['result']['departure_examples']):
                    view = fare_selection(table, check, asked, window)
                    if action := party_delivery(route, asked, profile):
                        view['delivery'] = action
                    result[route] = view
                    continue
                if not profile.get('party_size_range') and (terms := reference_party(
                        spec, profile.get('party_size'), profile.get('group_type') or 'undecided')):
                    table['party_terms'] = terms
                    if action := party_delivery(route, terms):
                        table['delivery'] = action
                    table['usage'] += '当前报名人数按party_terms对应价档，空档另核。其他人数仅在客户询问时试算。'
                table['departure_scope'] = {k: policy[k] for k in ('years', 'ranges', 'weekdays', 'minimum_notice_days')}
                table['usage'] += '仅适用于本线公布团期。日期未定只作参考，日期或产品变化重新核对。'
                if window:
                    table['checked_scope'] = window['checked_scope']
                    table['departure_examples'] = window['departure_examples']
                    if window.get('comparison_days'):
                        table['checked_dates'] = window['comparison_days']
                        table['usage'] += '当前比较只在 checked_dates 内适用。未列日期独立说明，未替客户选定。'
            if (profile.get('party_size') == 1 and not profile.get('party_size_range')
                    and profile.get('group_type') != 'private' and not bundle.get('market')
                    and not spec.get('quote_locale')
                    and (script := _party_script(spec, 1, 'shared')) and _solo_terms(route, spec, script)):
                table['shared_room_detail'] = '繁中单人拼团价卡已列两人一房价、未拼成房时的房差和主团小计。'
            previous = _previous_offer(context, route, table)
            if previous:
                table['last_delivery'] = previous
        elif not bundle.get('market'):
            # Fixed templates already contain the prices. Preserve the associated
            # exclusions as structured data when comparing seasons or head counts.
            grouped = {}
            for s in spec.get('scripts', []):
                if (s.get('status') == 'active' and 'price' in (s.get('topics') or [])
                        and s.get('party_size_min') and s.get('negative_examples')):
                    exclusions = tuple(s['negative_examples'])
                    grouped.setdefault(exclusions, []).append(s['id'])
            if grouped:
                result[route] = {'fixed_template_scope': [
                    {'script_ids': ids, 'not_applicable_examples': excluded}
                    for excluded, ids in grouped.items()]}
            if terms := public_terms(bundle, route, context.get('profile') or {}):
                result.setdefault(route, {})['public_reference'] = terms
        if seasonal:
            from app.reception_v3.markets import reply_locale
            locale = reply_locale(bundle, context.get('profile'))
            result.setdefault(route, {})['delivery'] = seasonal_delivery(bundle, route, locale)
            if not bundle.get('market') and not seasonal.get('group_pricing'):
                # Some products publish a supplement but no calculator for a
                # private party. Expose only that product's unconditional terms.
                terms = [f for f in spec.get('facts', []) if f.get('id') == route + '.group'
                         and f.get('source_ref') and f.get('text') and set(f) <= {'id', 'source_ref', 'text'}]
                if len(terms) == 1:
                    result[route]['group_terms'] = dict(
                        id=terms[0]['id'], terms=terms[0]['text'],
                        usage='询问差别可直接按本线条件解释加价，is_trip_quote=false。未核实最终价不从拼团价推算。')
            # Render the same zero-based calendar as departure_quote. Avoid
            # asking the model to infer day names from integer indexes.
            weekday = seasonal.get('weekday')
            if type(weekday) is int and 0 <= weekday <= 6:
                result[route]['regular_shared_departure'] = {
                    'weekday': '週' + '一二三四五六日'[weekday],
                    'scope': '仅为常规拼团定班。具体日期、例外及费用按核价结果，余位另核。',
                }
    if prepared:
        route = prepared['route']
        offers = [] if checked is None else checked
        periods = [scoped_period(context, route, p, offers) for p in prepared.get('periods', [])]
        result[route] = {**result.get(route, {}), **prepared, 'periods': periods}
    return result


def structured_quote(message):
    # Non-tour charges, customer budgets and unrelated questions may also
    # contain large CNY amounts. Do not classify them by numeral alone.
    return bool(message.get('quote_options') or message.get('is_trip_quote')
                or (message.get('script_id') or '').startswith('price'))


def quoted_routes(decision, bundle, content_route):
    from app.reception_v3.message_references import message_route
    by_route = {}
    for message in decision['messages']:
        if not structured_quote(message):
            continue
        route = message_route(bundle, message, content_route)
        if bundle['routes'].get(route, {}).get('party_pricing'):
            by_route.setdefault(route, []).append(message)
    return by_route


def _checked_prices(bundle, route, offers, profile, now, *, comparison):
    """Show exact dates and terms from this product, never a stale or unrelated tier."""
    scripts = {s['id']: s for s in bundle['routes'][route]['scripts'] if s.get('status') == 'active'}
    count = None if profile.get('party_size_range') else profile.get('party_size')
    group = profile.get('group_type')
    result = []
    for offer in offers:
        if not comparison:
            if count and count != offer.get('party_size'):
                continue
            if group in ('shared', 'private') and group != offer.get('group_type'):
                continue
        if not now or not seasonal_applicable([offer], bundle, now, profile):
            continue
        # seasonal_applicable checked that this active script contains a
        # single matching price. Fixed departures have no price field.
        amount, = text_amounts(scripts[offer['script_id']]['answer_text'])
        scope = {k: offer[k] for k in ('start', 'end', 'party_size', 'group_type', 'script_id')}
        result.append(dict(scope, currency='CNY', unit='per_person', price_cny=int(amount)))
    return result


def _monetary_text(text):
    """Keep the year in a calendar date out of the bare-amount repair check."""
    # Thousands separators are part of one amount. Otherwise the upper
    # bound of a range loses its subject at the comma in the lower bound.
    text = re.sub(r'(?<=\d),(?=\d{3}(?!\d))', '', normalize('NFKC', text))
    return re.sub(r'(?<!\d)20\d{2}([/-])(?:0?[1-9]|1[0-2])\1(?:0?[1-9]|[12]\d|3[01])(?!\d)',
                  ' ', text)


def repair_amount(text, *, context=None):
    """A rejected quotation needs more conservative currency handling than ordinary conversation."""
    from unicodedata import category
    from app.reception_v3.seasonal_quotes import trip_quote_amounts

    text = _monetary_text(text)
    written = r'[零〇一二兩两三四五六七八九十百千萬万亿億\d.]{1,24}'
    if any(category(c) == 'Sc' for c in text) or re.search(written + r'(?:[萬万千亿億]|(?<!\d)[元圓])', text):
        return True
    amounts = trip_quote_amounts(text, repairing=True)
    if not context or _FARE_UNIT.search(text):
        return next(amounts, None) is not None
    # A customer's own unlabelled amount may be restated in advice. It
    # cannot back a unit price, a marked quote or a different figure.
    from app.reception_v3.contact_policy import fresh_questions
    from app.reception_v3.trip_budget import _figures
    figures = {float(n) for m in fresh_questions(context) for n, unit in _figures(m.get('content') or '') if not unit}
    return any(n not in figures for n in amounts) or next(trip_quote_amounts(text), None) is not None


_PER_PERSON = re.compile(r'每[位人]|[/／]\s*人|\bper\s+(?:person|travell?er)\b', re.I)
_FARE_NUMBER = r'(?:\d{1,3}(?:,\d{3})+|\d{4,})(?:\.\d+)?'
_OTHER_CURRENCY = (r'(?:新?[臺台][币幣]|美元|港[币幣]|澳[币幣元]|(?<![A-Za-z])(?:NT\$?|TWD|USD|HKD|AUD|AU?\$|'
                   r'Australian\s+dollars?|SGD|MYR|EUR|GBP)|[$€£])')
_NON_CNY_AMOUNT = re.compile(rf'(?:{_OTHER_CURRENCY}\s*\d|\d\s*{_OTHER_CURRENCY})', re.I)
_CNY_UNIT = r'(?:人民[币幣]|CNY|RMB|¥)'
_FARE_CURRENCY = rf'(?:{_CNY_UNIT}|{_OTHER_CURRENCY})'
# A conversion is a monetary assertion even when it covers a range, or
# when the original amount only appears on a previously delivered card.
_FX_NUMBER = (r'(?:\d{1,12}(?:\.\d{1,6})?(?:\s*[万萬千])?|[零〇一二兩两三四五六七八九十百千萬万]{1,10}[百千萬万])'
              r'(?!\d|\.\d|\s*(?:[年月日天位]|人(?!民)))')
_FX_AMOUNT = rf'{_FX_NUMBER}(?:\s*(?:[-~–—至到]|to)\s*{_FX_NUMBER})?多?'
_APPROX = r'(?:(?:大?[约約]|大概|大致|roughly|about|approx(?:imately)?\.?)\s*)?(?:是|[為为]|落?在)?\s*'


def _denominated(unit):
    return rf'(?:{unit}\s*{_APPROX}{_FX_AMOUNT}|{_FX_AMOUNT}\s*{unit})'


_CNY_VALUE = _denominated(_CNY_UNIT)
_FOREIGN_VALUE = _denominated(_OTHER_CURRENCY)
_FX_RESULT = r'(?:(?:[換换]算|折算)(?:成|[为為后後])?|折合|[约約]合|converted\s+to)\s*[:,]?\s*'
_EQUIVALENT = rf'\s*元?\s*,?\s*(?:\(\s*(?:[约約]合)?|[=≈]|[约約]?等[于於]|相[當当][于於]|{_FX_RESULT})\s*{_APPROX}'
_CONVERSION = re.compile(
    rf'{_CNY_VALUE}{_EQUIVALENT}{_FOREIGN_VALUE}|{_FOREIGN_VALUE}{_EQUIVALENT}{_CNY_VALUE}'
    rf'|{_FX_RESULT}{_APPROX}{_FOREIGN_VALUE}', re.I)


# An FX quote can consist of a pair and a rate without a denominated fare.
# No curated market has an exchange quotation feed. Ordinary currency
# discussions, including the need to check a rate, do not assert a value.
_PAIR = (rf'{_FARE_CURRENCY}\s*(?:[/兑兌]|to\b|against\b)\s*{_FARE_CURRENCY}'
         rf'|{_FARE_CURRENCY}\s*(?:[兑兌][换換]?|相[当當][于於]|equals?\b|=)')
_RATE = re.compile(rf'(?:{_PAIR}|[汇匯]率|\b(?:fx|exchange|conversion)\s+rates?\b)', re.I)
_RATE_VALUE = re.compile(
    r'^\s*(?:(?:today|now|current|the|is|of|rate|about|around|approximately|as of|at)\b[\s,:]*|'
    r'今天|目前|今日|约|約|大概|大约|大約|[为為是:=≈])*\s*'
    r'(?:\d{1,3}(?:\.\d+)?(?![\d年月日人位])|[一二两兩三四五六七八九十]+[点點元块塊])', re.I)
_FX_VERDICT = re.compile(
    r'(?:足够|足夠|[够夠](?:用|付|了)|不足|略低|(?:超[过過出]|低[于於]|高[于於])您?的?[预預]算|'
    r'\b(?:enough|sufficient|short of|falls? short|'
    r'within (?:your |the )?budget|over budget|under budget)\b)', re.I)
_FX_OPEN = re.compile(
    r'[?吗嗎]|[能可]否|是否|未[经經核]|[没沒]有(?:核|[确確][认認]|把握)|無法|无法|不確定|不确定|'
    r"\b(?:whether|if|until|cannot|(?:can|could)n['’]t|unverified|not (?:yet )?(?:sure|known))\b", re.I)
_FX_QUESTION = re.compile(r'\s*(?:is|are|would|will|can|could|do|does)\b', re.I)


def _rate_claim(text):
    if not text or not _RATE.search(normalize('NFKC', text)):
        return False
    # A later question cannot qualify an earlier monetary assertion. Examine
    # sentences independently, keeping decimal fractions and the draft intact.
    return any(_rate_statement(s) for s in re.split(
        r'(?<=[。!?;\n])|(?<=\.)(?!\d)', _monetary_text(text)))


def _rate_statement(money):
    if not _RATE.search(money):
        return False
    for term in _RATE.finditer(money):
        if _RATE_VALUE.match(money[term.end():]) or re.search(r'\d+\.\d+\s*$', money[:term.start()]):
            return True
    # Uncertainty must qualify the comparison. A caveat about flights, a
    # later question, or a bare negative verdict ("isn't enough") cannot.
    for verdict in _FX_VERDICT.finditer(money):
        start = money.rfind(',', 0, verdict.start()) + 1
        end = money.find(',', verdict.end())
        clause = money[start:end if end >= 0 else None]
        # "and when ...?" can start a separate question without punctuation.
        tail = verdict.end() - start
        clause = clause[:tail] + re.split(
            r'\b(?:and|but)\s+(?=(?:what|when|where|which|who|how)\b)', clause[tail:], maxsplit=1, flags=re.I)[0]
        if _FX_OPEN.search(clause) or '?' in money and _FX_QUESTION.match(clause):
            continue
        # A rate phrase may be parenthetical inside "whether, at ..., ...".
        aside = re.search(r'\b(?:whether|if)\s*,([^,]*),\s*$', money[:start], re.I)
        if aside and _RATE.search(aside[1]):
            continue
        return True
    return False


def unsupported_conversion(text):
    """Validate an explicit currency equation or result, not a customer's standalone budget."""
    if not text:
        return False
    money = ' '.join(_monetary_text(text).split())
    return bool(re.search(_OTHER_CURRENCY, money, re.I) and _CONVERSION.search(money))


def service_amount(text):
    """Money in a service draft, including explicit fares exempt from tour-price detection."""
    value = _monetary_text(text)
    return bool(re.search(rf'(?:{_FARE_CURRENCY}\s*\d|\d\s*(?:{_FARE_CURRENCY}|[元圓]))', value, re.I)
                or repair_amount(value))


_FARE_UNIT = re.compile(
    rf'(?:[团團][费費]|tour\s+(?:price|fare))[\s:=为為是约約]*(?:{_FARE_CURRENCY}\s*)?[¥$]?\s*\d'
    # A range predicate still names a tour price. Require adjacent money
    # so dates, inclusions and separate charges cannot supply the amount.
    rf'|[团團][费費]\s*(?:大?[约約]|大概)?\s*落?在\s*(?:{_FARE_CURRENCY}\s*[¥$]?\s*\d|\d+(?:\.\d+)?\s*[元圓])'
    # A labelled passenger tier is a unit too, even if the model omits "/人".
    rf'|(?:每[位人]|[优優]惠[价價]|[\d一二兩两三四五六七八九十]+\s*[位人]\s*'
    rf'(?:(?:拼|包|[獨独](?:立成?|立包)?)[團团]|合[計计]|共[計计]?))[\s:=为為是约約]*'
    rf'(?:{_FARE_CURRENCY}\s*)?[¥$]?\s*{_FARE_NUMBER}(?!\d|\s*[年月日米公里])'
    rf'|{_FARE_NUMBER}\s*(?:元|{_FARE_CURRENCY})?\s*(?:/人|\bper\s+(?:person|travell?er)\b)', re.I)


def _unmarked_fare(message):
    """A monetary unit on the outgoing text is evidence even if the flag is false.

    Only check explicit fares. A bare amount, date, altitude, customer budget
    or separate airfare must not turn an ordinary response into a tour quote.
    """
    from app.reception_v3.seasonal_quotes import trip_quote_amounts
    if structured_quote(message) or not message.get('text'):
        return False
    for clause in re.split(r'[。！？!?；;\n，]|,(?!\d)', _monetary_text(message['text'])):
        unit = _FARE_UNIT.search(clause)
        if not unit or re.search(r'\b(?:budget|airfare|flights?)\b', clause[:unit.start()], re.I):
            continue
        if next(trip_quote_amounts(clause, repairing=True), None) is not None:
            return True
    return False


def _tier_amount(message, bundle, content_route):
    """Bind a per-person rate in prose to its actual product, even without a price annotation."""
    text = message.get('text') or ''
    if not bundle or structured_quote(message) or not _PER_PERSON.search(text):
        return False
    spec = bundle['routes'].get(message.get('route') or content_route, {})
    if not party_windows.calendar_for(spec):
        return False
    quoted = text_amounts(_monetary_text(text))
    return bool(quoted) and any(s.get('quote_group_type') and s.get('price_cny') in quoted
                                for s in spec.get('scripts', []))


def fare_view(decision, bundle=None, content_route='', *, context=None):
    """Bind unmarked fares to the same tier and delivery checks as marked ones."""
    observed = _market_money_view(decision, bundle, context)[1] if context is not None else decision
    changes = [dict(m, is_trip_quote=True) if _unmarked_fare(probe) or _tier_amount(probe, bundle, content_route)
               else m for m, probe in zip(decision['messages'], observed['messages'])]
    return dict(decision, messages=changes) if changes != decision['messages'] else decision


# Curated inbound catalogs only authorize amounts from rendered rate actions.
# Compare denomination and figure as a pair. A matching number in a prior
# assistant message or a different currency never authorizes a price.
_MONEY_DIGITS = (r'(?:\d+(?:\.\d+)?(?:\s*[kK万萬千])?|[零〇一二兩两三四五六七八九十百千萬万亿億]+|'
                 r'\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|[a-z]+teen|[a-z]+ty)'
                 r'[\s-]+(?:hundred|thousand|million))')
_MONEY_UNIT = rf'(?:{_FARE_CURRENCY}|[元圆圓块塊]|yuan\b|dollars?\b)'
_MARKET_MONEY = re.compile(
    rf'(?P<prefix>{_FARE_CURRENCY})\s*{_APPROX}(?P<amount>{_MONEY_DIGITS})(?![\d年月日天位])'
    rf'|(?P<value>{_MONEY_DIGITS})\s*(?P<suffix>{_MONEY_UNIT})', re.I)
_BUDGET = re.compile(r'[预預]算|[预預]留|\bbudget(?:ed)?\b|\bset aside\b', re.I)
_PRODUCT_FARE = re.compile(
    rf'(?:\b(?:tour|trip|package)\s+(?:costs?|price|fare)\s*(?:is\b|from\b|:)?|[团團][费費][是为為:]?)'
    rf'\s*{_APPROX}(?:{_FARE_CURRENCY}\s*)?{_FARE_NUMBER}(?!\d|\s*[年月日天位米])', re.I)


def _market_values(text):
    for match in _MARKET_MONEY.finditer(text):
        currency = (match['prefix'] or match['suffix']).casefold().replace('幣', '币')
        if currency in ('aud', '澳元', '澳币', 'a$', 'au$', 'australian dollars'):
            currency = 'aud'
        elif currency in ('人民币', 'rmb', 'cny', 'yuan'):
            currency = 'cny'
        yield currency, (match['amount'] or match['value']).replace(' ', '').casefold()


def _market_money_view(decision, bundle, context):
    """Validate unsupported amounts before fare matching, including on repair.

    Card-only catalogs cannot sell via plain text. The guest's own attributed
    budget can coincide with a stale rate. Mask only that figure for the
    tariff comparison, never in the actual customer reply or conversation.
    """
    if not (bundle or {}).get('market') or not any(s.get('family') for s in bundle['routes'].values()):
        return None, decision
    received = None
    output = None
    for index, message in enumerate(decision['messages']):
        if structured_quote(message) or not message.get('text'):
            continue
        parts = re.split(r'([。！？!?；;\n,]|(?<=\.)(?=\s|$))', _monetary_text(message['text']))
        budget = False
        for pos in range(0, len(parts), 2):
            part = parts[pos]
            if _PRODUCT_FARE.search(part):
                return index, decision
            amounts = list(_market_values(part))
            if not amounts:
                continue
            if len(amounts) != 1 or not _BUDGET.search(part):
                return index, decision
            if received is None:
                received = {
                    pair for m in (context or {}).get('messages', [])
                    if m.get('direction') == 'incoming' and not m.get('private')
                    and m.get('content_type', 'text') == 'text'
                    and m.get('status') not in ('deleted', 'cancelled', 'failed')
                    for pair in _market_values(_monetary_text(m.get('content') or ''))
                }
            if amounts[0] not in received:
                return index, decision
            parts[pos] = _MARKET_MONEY.sub(' ', part)
            budget = True
        if budget:
            if output is None:
                output = list(decision['messages'])
            output[index] = dict(message, text=''.join(parts))
    return None, dict(decision, messages=output) if output is not None else decision


def _unbound_market_fare(messages, bundle):
    """Do not copy one of the entry's rate tiers into an unscoped reply.

    A comparison can span products before a route is chosen. Use the current
    entry's active rate cards, never the customer's saved booking size or
    the cheapest rate as a proxy for the hypothetical party.
    """
    for message in messages:
        text = message.get('text') or ''
        if structured_quote(message) or not _PER_PERSON.search(text):
            continue
        amounts = text_amounts(text)
        if amounts and any(
            script.get('price_cny') in amounts
            for spec in bundle['routes'].values() if spec.get('party_pricing_enabled')
            for script in spec.get('scripts', [])
            if script.get('status') == 'active' and script.get('quote_group_type')
        ):
            return True
    return False


def _unbound_comparison(messages, bundle, content_route, profile):
    """A single per-person price cannot stand for a range spanning different tiers."""
    from app.reception_v3.consultation import quoted_party_ranges
    from app.reception_v3.message_references import message_route

    group = 'private' if profile.get('group_type') == 'private' else 'shared'
    for message in messages:
        text = message.get('text') or ''
        if not _PER_PERSON.search(text):
            continue
        route = message_route(bundle, message, content_route)
        spec = bundle['routes'].get(route, {})
        if not spec.get('party_pricing') or not spec.get('party_pricing_enabled', True):
            continue
        for lo, hi in quoted_party_ranges(text):
            scripts = [s for s in spec['scripts'] if s.get('status') == 'active'
                       and s.get('quote_group_type') == group and s.get('price_cny')]
            prices = {s['price_cny'] for s in scripts if lo <= s['party_size_min'] <= hi}
            if len(prices) > 1 and prices.intersection(text_amounts(text)):
                return route, scripts


def _delivered_departure_amounts(decision, bundle, content_route, checked):
    """A dated price card owns its amount, unit and date as one fact."""
    from app.reception_v3.message_references import message_route
    amounts = {}
    for m in decision['messages']:
        if m.get('text') or not structured_quote(m):
            continue
        route = message_route(bundle, m, content_route)
        markers = seasonal_markers(checked, route, m)
        if not markers:
            continue
        policy = bundle['routes'][route].get('seasonal_pricing') or {}
        ids = {o['script_id'] for o in markers}
        for row in policy.get('departures', []):
            if row.get('script_id') in ids and row.get('price_cny'):
                amounts.setdefault(route, set()).add(row['price_cny'])
    return amounts


def _dated_request(route, profile, checked, dated_routes):
    """A successful check is not required for an enquiry to be date-specific."""
    if route in dated_routes or any(isinstance(o, dict) and o.get('route') == route for o in checked or ()):
        return True
    if any(isinstance(check, dict) and check.get('route') == route and check.get('origin') != 'query'
           and (check.get('start') or check.get('end'))
           for check in (profile.get('_departure_check'), profile.get('_offered_departure_check'))):
        return True
    if any(profile.get(key) for key in ('departure_date_start', 'departure_date_end', 'holiday_window')):
        return True
    need = (profile.get('_consultation_needs') or {}).get('departure') or {}
    return bool(need.get('status') == 'known' or (profile.get('departure_window')
                and need.get('status') not in ('undecided', 'declined')))


def _reference_at(bundle, route, now, profile):
    from app.reception_v3.starting_prices import reference
    policy = bundle['routes'].get(route, {}).get('seasonal_pricing')
    if not now or not policy or _dated_request(route, profile, (), ()):
        return {}
    if policy.get('schedule_mode') == 'fixed_dates':
        return direct_fare(dict(skills=bundle, now=now, event='customer_message', profile=profile), route) or {}
    return reference(bundle, route, now, profile) or {}


def _qualified_floor(text, amount):
    """An exact numeric match alone cannot authorize a guaranteed price.

    Check only a fare already bound to an undated per-person floor. Details
    about air travel or a customer budget never enter this path on their own.
    """
    token = rf'(?<!\d){amount}(?:\.0+)?(?![\d.])'
    currency = r'(?:人民[币幣]|CNY|RMB|¥)'
    suffix = rf'\s*(?:元|{currency})?\s*(?:/\s*人)?\s*起(?=$|[\s,、.（(～~】）)]|算|售|跳|計|计)'
    prefix = rf'(?:起[价價]|最低|from|starts? at)\s*[:為为是]?\s*(?:每[人位])?\s*{currency}?\s*¥?\s*$'
    found = False
    for clause in re.split(r'[。！？!?；;\n]', _monetary_text(text)):
        for match in re.finditer(token, clause):
            before, after = clause[:match.start()], clause[match.end():]
            if not _PER_PERSON.search(clause) or not (
                    re.search(rf'{currency}\s*¥?\s*$', before, re.I) or re.match(rf'\s*{currency}', after, re.I)):
                return False
            if not (re.match(suffix, after, re.I) or re.search(prefix, before, re.I)):
                return False
            found = True
    return found


def reference_marker(bundle, route, selected, profile, floor, scenario=None):
    """Bind just the price-bearing part to current terms, independent of copy edits."""
    from app.reception_v3.markets import reply_locale
    terms = {k: value for k, value in floor.items() if k != 'instruction'}
    marker = dict(route=route, scope=seasonal_context(selected, profile, route, False),
                  locale=reply_locale(bundle, profile),
                  evidence=hashlib.sha256(json.dumps(terms, sort_keys=True).encode()).hexdigest())
    if scenario:
        marker['scenario'] = dict(scenario)
    return marker


def reference_valid(marker, bundle, selected, now, profile):
    if not isinstance(marker, dict) or bundle.get('market') or not isinstance(marker.get('route'), str):
        return False
    route = marker['route']
    if 'scenario' in marker:
        from app.reception_v3.fare_scenario import reference_profile
        spec, scope = bundle['routes'].get(route) or {}, marker['scenario']
        terms = reference_profile(scope, spec, route, profile)
        if (not terms or selected != route
                or route not in bundle.get('routing', {}).get('enabled_route_variants', [route])):
            return False
        floor = _reference_at(bundle, route, now, terms)
        return (_backed_floor(floor, spec, scope)
                and marker == reference_marker(bundle, route, selected, profile, floor, scope))
    from app.reception_v3.reference_cards import reference
    floor = reference(bundle, route, profile) or _reference_at(bundle, route, now, profile)
    return (floor.get('status') == 'reference'
            and marker == reference_marker(bundle, route, selected, profile, floor))


def _party_window_issue(decision, bundle, content_route, profile, context, checks, now, delivery_dates):
    """A closed tariff cannot return as a card, a comparison or an unmarked copy of its amount."""
    from app.reception_v3.message_references import message_route
    from app.reception_v3.seasonal_quotes import trip_quote_amounts

    tariffs = {r: s for r, s in bundle['routes'].items() if party_windows.calendar_for(s)}
    if not tariffs:
        return None
    view = dict(context or {}, skills=bundle, now=now or (context or {}).get('now'), profile=profile)
    for index, message in enumerate(decision['messages']):
        if structured_quote(message):
            route = message_route(bundle, message, content_route)
            targets = [route] if route in tariffs else []
        else:
            # An omitted marker does not make a withdrawn amount usable.
            # An unrelated figure, separate fee or customer's budget has no
            # match here and remains an ordinary reply.
            amounts = set(trip_quote_amounts(_monetary_text(message.get('text') or ''), repairing=True))
            if not amounts:
                continue
            targets = [r for r, spec in tariffs.items() if any(
                s.get('quote_group_type') and s.get('price_cny') in amounts for s in spec.get('scripts', []))]
        for route in targets:
            window = party_windows.review(view, route, profile, checks=checks)
            if not party_windows.available(window):
                return index, route, window
            # Bind the displayed departure to the exact validated result, not
            # an earlier tool call or a possibly different booked itinerary.
            if (delivery_dates is not None and structured_quote(message) and window
                    and tariffs[route].get('rate_service') == 'chinese_guide'):
                scope = window.get('checked_scope') or {}
                first, last = scope.get('start'), scope.get('end')
                examples = window.get('departure_examples') or []
                if first and first == last and first in examples:
                    delivery_dates[index] = ' / '.join(window.get('comparison_days') or [first])
                elif first and last and first in examples and last in examples:
                    # Reference windows are valid only when every day was
                    # rechecked. Label both endpoints on the standalone card.
                    delivery_dates[index] = ' / '.join((first, last))
            if (not structured_quote(message) and route != (message.get('route') or content_route)
                    and _copied_delivery(view, route, amounts)):
                return index, route, dict(status='check_required', reason_code='product_changed',
                                          reason='該金額來自其他產品的歷史報價，當前方案需按本線條件核對。')
    return None


def _copied_delivery(context, route, amounts):
    """A previous product's receipt cannot fund an unscoped price on this one."""
    from app.reception_v3.contact_policy import DELIVERED
    for m in reversed(context.get('messages') or []):
        marker = m.get('party_quote')
        if (m.get('direction') == 'outgoing' and not m.get('private') and m.get('status') in DELIVERED
                and m.get('quote_template') and isinstance(marker, dict)):
            # This guard only rejects a copied amount. Never use a receipt as
            # authority to quote or accept a different product.
            from app.reception_v3.au_fare_card import members
            if any(item.get('route') == route for item in members(marker)):
                if 'pair' in marker and isinstance(stamp := marker.get('shared_card'), dict):
                    prices = stamp.get('rates')
                    if isinstance(prices, dict) and isinstance(prices.get(route), list):
                        return any(type(price) is int and price in amounts for price in prices[route])
                return bool(amounts & text_amounts(_monetary_text(m.get('content') or '')))
    return False


def scoped_quote_error(decision, bundle, previous, content_route, *, checked=None, now=None, conflict=None,
                       repairing=False, dated_routes=(), references=None, context=None, checks=None, delivery_dates=None):
    """Use the same per-message product scope as delivery for every comparison."""
    from app.reception_v3.markets import has_copy, reply_locale
    from app.reception_v3.message_references import message_route
    if decision['action'] == 'handoff':
        return None
    profile = _quote_profile(previous or {}, decision)
    market = bool(bundle.get('market') and any(s.get('family') for s in bundle['routes'].values()))
    conversion = next((i for i, m in enumerate(decision['messages'])
                       if unsupported_conversion(m.get('text')) or market and _rate_claim(m.get('text'))), None)
    # Budget acknowledgement in isolation is different from combining a
    # customer's foreign amount with a CNY rate. Without an FX source the
    # latter can only be delivered as two independent scopes. This also
    # covers prose implying relative affordability without stating a rate.
    if (conversion is None and market
            and any(r.get('family') and r.get('party_pricing_enabled') for r in bundle['routes'].values())
            and any(map(structured_quote, decision['messages']))):
        conversion = next((i for i, m in enumerate(decision['messages'])
                           if not structured_quote(m) and m.get('text')
                           and _NON_CNY_AMOUNT.search(_monetary_text(m['text']))), None)
    unpriced, decision = _market_money_view(decision, bundle, context)
    comparison = _unbound_comparison(decision['messages'], bundle, content_route, profile)
    locale = reply_locale(bundle, previous, decision.get('profile'))
    original = decision
    if not repairing:
        decision = fare_view(decision, bundle, content_route)
    unbound = (bundle.get('market') and has_copy(bundle, locale)
               and (decision is not original or _unbound_market_fare(original['messages'], bundle)))
    from app.reception_v3.fare_delivery import incomplete_route
    from app.reception_v3 import reference_cards
    eligibility = reference_cards.unsupported_traveler_rate(decision, bundle, content_route, profile)
    incomplete = incomplete_route(decision['messages'], content_route)
    window_issue = _party_window_issue(decision, bundle, content_route, profile, context, checks, now, delivery_dates)
    if incomplete is None and conversion is None and unpriced is None and not (
            eligibility or comparison or unbound or repairing or window_issue
            or any(structured_quote(m) for m in decision['messages'])):
        return None

    message_index = None

    def problem(route, reason, hint, **evidence):
        # Only the model loop needs repair evidence. Rendering rechecks the
        # same contract independently, without trusting a previous correction.
        if conflict is not None:
            conflict.update(product=route, reason=reason, locale=locale,
                            party_size=None if profile.get('party_size_range') else profile.get('party_size'),
                            group_type=profile.get('group_type', 'undecided'), **evidence)
            if message_index is not None:
                conflict['message_index'] = message_index
            if not conflict['party_size'] and profile.get('party_size_min'):
                conflict['party_size_min'] = profile['party_size_min']
        return hint

    if eligibility:
        message_index, product = eligibility
        return problem(product, 'traveler_price_unavailable',
                       '成人参考不能确认另一位旅客的费率。只说明已核范围和还需核实的条件。',
                       **reference_cards.public_terms(bundle, product, profile))
    if decision.get('_trial_needs_terms'):
        return problem(decision['_trial_needs_terms'], 'trial_requires_terms',
                       '试算人数没有唯一的起价。按客户提供的团期和方案核价，不沿用原有档位。')
    if conversion is not None:
        message_index = conversion
        return problem(message_route(bundle, original['messages'][conversion], content_route), 'no_exchange_rate',
                       '没有核准汇率。保留独立答复，客户数字仅作个人预算；说明覆盖项目和待核项，'
                       '不认可合计或给出换算。补充参考只用已核人民币动作。')
    if unpriced is not None:
        message_index = unpriced
        product = message_route(bundle, original['messages'][unpriced], content_route)
        hint = ('本产品只用已核准的 script_id 或 quote_options 交付价格，说明另列。'
                if bundle['routes'].get(product, {}).get('party_pricing_enabled')
                else '本次没有可用价表。先回答有依据的内容，费用另核。')
        # A standalone prose amount never proves a price. Offer the existing
        # scoped action only if the current party and window still qualify.
        action = {}
        if (conflict is not None and not window_issue and context and product
                and bundle['routes'].get(product, {}).get('rate_service') == 'chinese_guide'
                and not any(map(structured_quote, original['messages']))):
            view = dict(context, skills=bundle, profile=profile, now=now or context.get('now'))
            terms = turn_pricing(view, {product}, checks=checks).get(product, {})
            if terms.get('delivery'):
                action['delivery'] = terms['delivery']
        return problem(product, 'market_fare_unbound', hint + '只能按原币种复述客户明确给出的预算。', **action)
    if window_issue:
        message_index, route, window = window_issue
        return problem(route, 'party_window_unavailable', party_windows.UNAVAILABLE, availability=window)
    if incomplete is not None:
        return problem(incomplete, 'fare_without_amount',
                       '报价引言后缺同一产品的有效金额。使用本轮已核对的报价动作，或先回答可确认部分并说明待核事项。')
    if unbound:
        return problem(content_route, 'market_fare_unbound',
                       '本入口人均团费只由价表交付。每条线路单独填写 route，实际人数用 script_id，'
                       '假设或比较人数用 quote_options 引用对应人数的模板，text 留空。保留已确认人数及其他答疑。')

    if comparison:
        route, scripts = comparison
        options = [_party_price(s, reference=False) for s in scripts]
        return problem(route, 'party_comparison_unbound',
                       '多档人均价由价表按人数生成。比较请用一条 quote_options 引用对应的 script_id，'
                       '不要在正文另写各档金额。只回答当前方案时仅用该档价格。', party_options=options)

    def seasonal_problem(route, reason, *, floor=None, comparison=False):
        delivery = seasonal_delivery(bundle, route, locale)
        if not delivery['actions']:
            return problem(route, 'seasonal_locale_unavailable', delivery['usage'])
        offers = [o for o in checked or [] if isinstance(o, dict) and o.get('route') == route]
        if offers and conflict is not None:
            if offers[0].get('party_reference') and seasonal_applicable(offers, bundle, now, profile):
                reference = _party_reference_view(bundle['routes'][route], offers)
                return problem(route, reason, reference['usage'], reference_quote=reference)
            if offers[0].get('reference_window') and seasonal_applicable(offers, bundle, now, profile):
                return problem(route, reason, REFERENCE_USAGE,
                               reference_quote=_reference_view(bundle['routes'][route], offers))
            prices = _checked_prices(bundle, route, offers, profile, now, comparison=comparison)
            if prices:
                ids = [dict(route=route, script_id=p['script_id']) for p in prices]
                usage = seasonal_delivery(bundle, route, locale, ids)['usage']
                return problem(route, reason, '仅引用与本次所问条件一致的已核日期和方案。' + usage,
                               checked_prices=prices)
        # An undated reference must never replace a failed dated quote.
        if offers or floor is None or not has_copy(bundle, locale):
            return problem(route, reason, '已知日期用 get_departure_quote 核对日期及方案。' + PENDING_PRICE)
        if floor.get('status') != 'reference':
            return problem(route, reason, floor.get('reason', '本轮没有可靠参考起价。') + PENDING_PRICE)
        if (bundle['routes'][route].get('seasonal_pricing') or {}).get('schedule_mode') == 'fixed_dates':
            return problem(route, reason, floor['instruction'], starting_price_evidence=floor)
        # The initial task may have used a different party size. Reuse the
        # actual floor without advertising example dates as checked templates.
        evidence = {k: floor[k] for k in ('currency', 'unit', 'price_cny', 'instruction')}
        evidence['examples'] = [{k: x[k] for k in ('example_departure', 'group_type')}
                                for x in floor['examples']]
        return problem(route, reason, '仅询问参考起价时在 text 标明每人起价，币种写在数字前（如 CNY 后接数字），'
                       'is_trip_quote=true，不引用模板。已知日期用 get_departure_quote 核价。',
                       starting_price_evidence=evidence)

    floors = {}
    dated_amounts = _delivered_departure_amounts(decision, bundle, content_route, checked) if checked else {}
    for index, message in enumerate(decision['messages']):
        message_index = index
        if dated_amounts and message.get('text') and not structured_quote(message):
            # Validate the complete action instead of deleting a sentence.
            # Separate fares, budgets and supplements keep their own scope.
            route = message_route(bundle, message, content_route)
            if route in dated_amounts and dated_amounts[route] & text_amounts(_monetary_text(message['text'])):
                hint = seasonal_problem(route, 'duplicate_departure_amount')
                return '团期价表已包含每人全程金额，补充说明不要再写同一团费。' + hint
        # After rejection, removing a price flag is not a correction. Use the
        # existing monetary parser only within this bounded repair, not on
        # ordinary customer budgets, travel dates or standalone service fees.
        if repairing and not structured_quote(message) and repair_amount(message.get('text') or '', context=context):
            return problem(message_route(bundle, message, content_route), 'unmarked_repair_amount', PENDING_PRICE)
        options = message.get('quote_options')
        if message.get('text') and structured_quote(message):
            route = message_route(bundle, message, content_route)
            spec = bundle['routes'].get(route, {})
            # Current approved rate cards are denominated in CNY. An identical
            # number under a different monetary unit is not the approved price.
            if _NON_CNY_AMOUNT.search(normalize('NFKC', message['text'])):
                return problem(route, 'unsupported_fare_currency',
                               '已核金额仅适用于人民币，不同币种不能沿用金额。' + PENDING_PRICE)
            # Fixed prices have no tier or date calculator. Text takes precedence
            # over a script when rendering, so an attached ID alone proves nothing.
            if not spec.get('party_pricing') and not spec.get('seasonal_pricing'):
                fixed = [s['id'] for s in spec.get('scripts', []) if s.get('status') == 'active'
                         and s['id'].startswith('price_') and s.get('answer_text')]
                if fixed:
                    return problem(route, 'fixed_price_unbound',
                                   '本线使用固定价表。报价请单独引用对应模板并留空 text，普通答复另放一条。',
                                   price_scripts=fixed, **reference_cards.public_terms(bundle, route, profile))
                if message.get('is_trip_quote'):
                    return problem(route, 'missing_fare_source', PENDING_PRICE)
        if not options and not (message.get('script_id') or '').startswith('price_') and message.get('is_trip_quote'):
            # Undated seasonal reference amounts have no script to validate.
            # Re-evaluate the floor from the dated catalog, including a party
            # change in this turn. Never scan unrelated budgets or air fares.
            route = message_route(bundle, message, content_route)
            spec = bundle['routes'].get(route, {})
            if spec.get('seasonal_pricing'):
                if _dated_request(route, profile, checked, dated_routes):
                    return seasonal_problem(route, 'dated_price_requires_reference')
                from app.reception_v3.fare_scenario import for_product
                terms = for_product(decision, route, profile, spec)
                if route not in floors:
                    floors[route] = _reference_at(bundle, route, now, terms)
                floor = floors[route]
                if terms is not profile:
                    scope = decision['_fare_scenario']
                    if not _backed_floor(floor, spec, scope):
                        return seasonal_problem(route, 'trial_reference_unavailable')
                    if message.get('text') != reference_text(bundle, route, terms, floor):
                        return problem(route, 'trial_reference_unbound', '此档试算使用 reference_message，text 留空；其他答复另列。',
                                       reference_message=_reference_action(scope))
                if floor.get('status') != 'reference':
                    return seasonal_problem(route, 'starting_price_unavailable', floor=floor)
                text = message.get('text') or ''
                amounts = text_amounts(_monetary_text(text))
                amount = floor.get('price_cny', floor.get('minimum_cny'))
                if amounts != {amount}:
                    reason = 'starting_price_mismatch' if amounts else 'starting_price_unreadable'
                    return seasonal_problem(route, reason, floor=floor)
                if not _qualified_floor(text, amount):
                    return seasonal_problem(route, 'starting_price_unqualified', floor=floor)
                if references is not None:
                    references[index] = floor
        if not options and not (message.get('script_id') or '').startswith('price_'):
            continue
        route = message_route(bundle, message, content_route)
        spec = bundle['routes'].get(route, {})
        policy = spec.get('seasonal_pricing') or {}
        if message.get('script_id') == reference_cards.SCRIPT:
            reference = reference_cards.reference(bundle, route, dict(profile, reply_locale=locale))
            if (not reference or options or message.get('text') or message.get('budget')
                    or message.get('asset_keys') or message.get('material_rule_id')):
                return problem(route, 'standard_reference_unavailable',
                               '当前标准团参考不适用于此方案。保留其他答疑，需要单独核实的费用交顾问核对。')
            if references is not None:
                references[index] = reference
            continue
        if not (policy.get('bands') or policy.get('departures')):
            if options and not (spec.get('party_pricing') or policy.get('group_pricing')):
                return problem(route, 'comparison_unsupported', f'{route}: 此線沒有按人數比價模板，請按本線適用條件分別使用 script_id。')
            continue
        verified = seasonal_markers(checked, route, message, include_ambiguous=True)
        delivery = seasonal_delivery(bundle, route, locale, verified)
        if not delivery['actions']:
            return seasonal_problem(route, 'seasonal_template_unverified', comparison=bool(options))
        if options and 'quote_options' not in delivery['actions']:
            return seasonal_problem(route, 'seasonal_comparison_unsupported', comparison=True)
        exact_departure = (policy.get('schedule_mode') == 'fixed_dates' or
                           any(row['script_id'] == message.get('script_id') for row in policy.get('special_departures', [])))
        if exact_departure:
            from app.reception_v3.scheduled_departures import fare_issue
            if issue := fare_issue(bundle, route, verified, context):
                return problem(route, *issue)
        if (exact_departure or any(o.get('party_reference') for o in verified)) and (
                (options and len(options) < 2) or not now or not seasonal_applicable(verified, bundle, now, profile)):
            return seasonal_problem(route, 'seasonal_template_unverified', comparison=bool(options))
    message_index = None
    for route, messages in quoted_routes(decision, bundle, content_route).items():
        applicable = {} if conflict is not None else None
        from app.reception_v3.fare_scenario import for_product
        spec = bundle['routes'][route]
        terms_profile = for_product(decision, route, profile, spec)
        error = _route_error(messages, spec, terms_profile, applicable=applicable)
        if error:
            if (applicable and applicable.get('party_price') and not bundle.get('market')
                    and any(m.get('budget') and not m.get('quote_options') for m in messages)):
                # A discount-explanation repair asks the model to type amounts.
                # The budget action instead needs one verified, empty-text quote.
                error = ('含机票预算由系统分项合计。本线路仅用一条消息填写 route、下列 party_price 的 '
                         'script_id 和 budget="tour_with_airfare"，text 留空，不另写估算或重复报价。')
            return problem(route, 'party_terms_mismatch', f'{route}: {error}', **(applicable or {}))
    return None


@lru_cache(maxsize=1)
def english_copy():
    from app.pilot_market import catalog_dir
    path = catalog_dir() / 'peach-quotes-en.json'
    return json.loads(path.read_text(encoding='utf8'))


def reviewed_template(source, key):
    item = english_copy()['templates'].get(key)
    policy = source.get('party_pricing')
    return bool(item and policy and all(
        hashlib.sha256(policy.get(kind + '_template', '').encode()).hexdigest() == item['source_sha256'][kind]
        for kind in ('shared', 'private')
    ))


# Amounts are read from the current route's approved terms. These fingerprints
# cover the exact two person room clause and source, not a fallback price list.
_ROOM_TERMS = {
    'peach_9d_2027': ('route.9.price', '2fb12be848105c88726e3dc50f8ac0577ad52352c812b5f933b11ce18a14bb54'),
    'peach_11d_2027': ('route.11.price', 'b59e2e2bbc00a1811887266a66ac07add57f860fff40149dc4481a5620ca68ad'),
}


def _solo_terms(route, spec, script):
    """Calculate only the conditional solo subtotal of a confirmed group fare."""
    if route not in _ROOM_TERMS or not reviewed_template(spec, route):
        return None
    key, digest = _ROOM_TERMS[route]
    facts = [f for f in spec.get('facts', ()) if isinstance(f, dict) and f.get('id') == key]
    if (len(facts) != 1 or hashlib.sha256(json.dumps(
            facts[0], ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest() != digest):
        return None
    amounts = re.findall(r'人民幣([\d,]+)元', facts[0]['text'])
    if len(amounts) != 2:
        return None
    base, supplement = (int(x.replace(',', '')) for x in amounts)
    policy = spec['party_pricing']
    if (policy.get('currency') != 'CNY' or base != policy.get('base_price_cny')
            or base != script.get('price_cny') or script.get('party_size_min') != 1):
        return None
    return dict(source=digest, supplement=supplement, single_total=base + supplement)


def _listed_comparison(spec, selected, profile):
    """A selected alternative is an estimate. It does not edit the booking."""
    if (spec.get('rate_service') != 'chinese_guide' or not spec.get('shared_notice')
            or not spec.get('party_pricing_enabled') or not selected
            or spec.get('quote_locale') not in ('zh-Hans', 'zh-Hant', 'en')):
        return False
    count = profile.get('party_size')
    # The shared AU page also accepts a comparison before anyone commits
    # to a headcount. One common size still has to match every active tier.
    # This never fills a booking profile or licenses a different group size.
    if (count is None and not profile.get('party_size_min') and spec.get('family') == 'au'
            and (profile.get('group_type') or 'undecided') == 'undecided'):
        count = selected[0].get('party_size_min')
    return (type(count) is int and not profile.get('party_size_range')
            and all(s.get('party_size_min') == s.get('party_size_max') == count
                    and s.get('quote_group_type') in ('private', 'shared')
                    and s.get('status') == 'active' and s.get('price_cny') for s in selected))


def _estimate_line(spec, count, amount):
    if (spec.get('rate_service') != 'chinese_guide' or not spec.get('shared_notice')
            or type(count) is not int or count < 2 or type(amount) is not int or amount <= 0):
        return ''
    total = count * amount
    return {'en': f'Indicative tour subtotal for {count}: CNY {total:,}',
            'zh-Hant': f'{count} 位團費參考合計：人民幣 {total:,} 元',
            'zh-Hans': f'{count} 位团费参考合计：人民币 {total:,} 元'}.get(spec.get('quote_locale'), '')


def _alternative_difference(spec, selected):
    if len(selected) != 2:
        return ''
    by_group = {s['quote_group_type']: s for s in selected}
    if set(by_group) != {'shared', 'private'}:
        return ''
    count = selected[0]['party_size_min']
    if not _listed_comparison(spec, selected, {'party_size': count}):
        return ''
    delta = by_group['private']['price_cny'] - by_group['shared']['price_cny']
    if delta < 0:
        return ''
    return {'en': f'Private tour supplement for {count}: CNY {delta:,} per person.',
            'zh-Hant': f'{count} 位獨立包團比拼團每人多人民幣 {delta:,} 元。',
            'zh-Hans': f'{count} 位独立包团比拼团每人多人民币 {delta:,} 元。'}[spec['quote_locale']]


def quote_heading(bundle, marker, text):
    """Display the booking size separately from the published group capacity."""
    if not text or not marker or marker.get('scenario'):
        return text
    key = marker['route']
    if marker.get('market') and bundle['routes'][key].get('shared_notice'):
        from app.reception_v3.inbound_terms import party_basis
        spec = bundle['routes'][key]
        count = marker.get('party_size')
        result = party_basis(text, count, marker['locale'])
        if type(count) is int and not marker.get('options') and spec.get('rate_service') == 'chinese_guide':
            script = _party_script(spec, count, marker['group_type'])
            if script and (line := _estimate_line(spec, count, script['price_cny'])):
                result += '\n' + line
        return result
    if marker.get('market') or marker.get('locale') or bundle.get('market'):
        return text
    if not reviewed_template(bundle['routes'][key], key):
        return text
    count = marker['party_size']
    if type(count) is not int:
        return text
    if room := marker.get('solo_terms'):
        text += (f"\n若未拼成房或選擇單住，另補單房差人民幣 {room['supplement']:,} 元，"
                 f"主團含房差共 {room['single_total']:,} 元。")
    return f'{count}位報名，每人價以兩人一房計\n{text}'


def english_quotes(bundle, profile=None):
    """English display for exact, reviewed 1.0 terms. Keep the original amounts and catalog untouched."""
    if bundle.get('market'):
        return bundle
    copy = english_copy()
    profile = profile or {}
    count = None if profile.get('party_size_range') else profile.get('party_size')
    routes = dict(bundle['routes'])
    for key, item in copy['templates'].items():
        source = routes.get(key, {})
        policy = source.get('party_pricing')
        if not reviewed_template(source, key):
            continue
        policy = dict(policy)
        for kind in ('shared', 'private'):
            policy[kind + '_template'] = '\n'.join(
                (item['title'], copy[kind], '', copy['inclusions'], copy['exclusions']))
        scripts = []
        for script in source['scripts']:
            kind = script.get('quote_group_type')
            if kind in ('shared', 'private') and script.get('price_cny'):
                text = policy[kind + '_template'].format(amount=f"{script['price_cny']:,}")
                if type(count) is int and count == script.get('party_size_min'):
                    text = text.replace('\n', f'\nFor your party of {count} · ', 1)
                script = {**script, 'answer_text':text}
            scripts.append(script)
        routes[key] = {**source, 'quote_locale':'en', 'party_pricing':policy, 'scripts':scripts}
    return {**bundle, 'routes':routes}


def _basis(bundle, route, selected, profile, options, recommendation, scenario=None, *, itemize=False):
    """Bind only the applicable personalized prices and terms, never the entire release."""
    spec = bundle['routes'].get(route, {})
    if not spec.get('party_pricing') or not spec.get('party_pricing_enabled', True):
        return None
    binding = party_windows.binding(spec, route, profile)
    if scenario:
        if (not isinstance(scenario, dict) or scenario.get('route') != route or bundle.get('market')
                or scenario.get('group_type') not in ('private', 'shared')
                or type(scenario.get('party_size')) is not int):
            return None
        binding.update(scenario=scenario, audience=seasonal_context(selected, profile, route, False))
        profile = {**profile, 'party_size': scenario['party_size'], 'party_size_range': None,
                   'group_type': scenario['group_type']}
    group = profile.get('group_type', 'undecided')
    group = 'shared' if group == 'undecided' else group
    # Trial sizes come from the requested alternatives, never customer memory.
    count = None if options or profile.get('party_size_range') else profile.get('party_size')
    if options:
        ids = options
    elif count is None:
        reference = shared_reference(spec)
        if not reference:
            return None
        ids = [reference['id']]
    else:
        ids = [f'price_{group}_{count}']
    scripts = {s['id']: s for s in spec['scripts'] if s.get('status') == 'active'
               and s.get('quote_group_type') and s.get('price_cny')}
    if any(key not in scripts for key in ids):
        return None
    if (any(scripts[k]['quote_group_type'] != group for k in ids)
            and not (options and _listed_comparison(spec, [scripts[k] for k in ids], profile))):
        return None
    if scenario and (ids != [scenario.get('script_id')] or scripts[ids[0]].get('party_size_min') != scenario['party_size']):
        return None
    if (itemize and not scenario and not options and count == 1 and group == 'shared'
            and not bundle.get('market') and not spec.get('quote_locale')
            and (room := _solo_terms(route, spec, scripts[ids[0]]))):
        binding['solo_terms'] = room
    terms = [(key, scripts[key]['price_cny'], scripts[key]['answer_text']) for key in ids]
    market = bundle.get('market') or {}
    return {'route': route, 'selected': selected, 'market': market.get('id'), 'locale': market.get('locale') or spec.get('quote_locale'),
            'discussion': profile.get('discussion_route') if recommendation else None,
            'party_size': count, 'group_type': group, 'options': options, **binding,
            'terms': hashlib.sha256(json.dumps(terms, ensure_ascii=False).encode()).hexdigest()}


def delivery_markers(decision, bundle, previous, content_route, selected):
    """One marker per quoted product, shared by the quote and its price explanations."""
    profile = _quote_profile(previous, decision)
    markers = {}
    for route, messages in quoted_routes(decision, bundle, content_route).items():
        options = [key for m in messages for key in m.get('quote_options', [])]
        if options:
            options.extend(m['script_id'] for m in messages if m.get('script_id') and m['script_id'] not in options)
        # Single occupancy is a condition on the verified fare itself. It
        # must survive an unrelated change in transport or service actions.
        itemize = any(m.get('script_id') and not m.get('text') for m in messages)
        markers[route] = _basis(bundle, route, selected, profile, options, decision.get('route_choice') == 'recommend',
                                decision.get('_fare_scenario'), itemize=itemize)
    return markers


def still_applicable(marker, bundle, selected, profile, *, now=None):
    if isinstance(marker, dict) and ('shared_card' in marker or 'pair' in marker):
        from app.reception_v3 import au_fare_card
        return au_fare_card.current(marker, bundle, selected, profile, now)
    if not isinstance(marker, dict) or not marker.get('route'):
        return False
    market = bundle.get('market') or {}
    if marker.get('market') != market.get('id'):
        return False
    if now and not party_windows.available(party_windows.review(
            dict(skills=bundle, now=now), marker['route'], profile)):
        return False
    if not market and marker.get('locale') == 'en':
        bundle = english_quotes(bundle, profile)
    if market and marker.get('locale') != market.get('locale'):
        # Compare the latest terms in the language of the queued text. A new
        # display language alone cannot change a customer's effective price.
        from copy import deepcopy
        from app.reception_v3 import markets
        if marker.get('locale') not in markets.LOCALES:
            return False
        bundle = markets.localize(deepcopy(bundle), marker['locale'])
    return marker == _basis(bundle, marker['route'], selected, profile, marker.get('options', []),
                            bool(marker.get('discussion')), marker.get('scenario'), itemize='solo_terms' in marker)


def quote_error(decision, bundle, previous, default_route=''):
    from app.reception_v3.route_choice import reply_route
    route = reply_route(decision, previous, default_route)
    spec = bundle['routes'].get(route, {})
    if any(m.get('quote_options') for m in decision['messages']) and not spec.get('party_pricing'):
        return '此線沒有按人數核價模板，不使用quote_options；沿用此線日期核價工具及已核對的報價。'
    if not spec.get('party_pricing') or decision['action'] == 'handoff':
        return None
    return _route_error(decision['messages'], spec, _quote_profile(previous, decision))


def _party_price(script, *, reference):
    return {'script_id': script['id'], 'currency': 'CNY', 'unit': 'per_person',
            'price_cny': script['price_cny'], 'group_type': script['quote_group_type'],
            'party_size': None if reference else script['party_size_min'], 'reference': reference}


def _route_error(messages, spec, profile, *, applicable=None):
    from app.reception_v3.seasonal_quotes import contains_trip_quote
    comparisons = [m for m in messages if m.get('quote_options')]
    pricing = [m for m in messages if (m.get('script_id') or '').startswith('price')
               or m.get('is_trip_quote') or contains_trip_quote(m.get('text', '')) or m.get('quote_options')]
    if not pricing:
        return None
    if comparisons:
        if len(comparisons) != 1:
            return '假設或比較人數請集中在一條quote_options，補充解釋另用text並以對應script_id標記金額來源。'
        message = comparisons[0]
        ids = message['quote_options']
        if (len(ids) < 1 or len(ids) != len(set(ids)) or message.get('text')
                or message.get('script_id') or message.get('asset_keys') or message.get('material_rule_id')):
            return 'quote_options需至少一個人數模板ID且不可重複；本條text、script_id及素材留空，補充說明另放一條。'
        scripts = {s['id']: s for s in spec['scripts'] if s.get('status') == 'active' and s.get('price_cny')}
        if any(key not in scripts or not scripts[key].get('quote_group_type') for key in ids):
            available = [key for key, value in scripts.items() if value.get('quote_group_type')]
            return ('quote_options引用了不存在或停用的ID，請按pricing_evidence中對應方案的script_id修正；'
                    '不要使用資料路徑或改寫客戶的假設人數為已確定人數。可用ID：' + ', '.join(available))
        groups = {scripts[key]['quote_group_type'] for key in ids}
        group = profile.get('group_type', 'undecided')
        if (groups != {group if group in ('shared', 'private') else 'shared'}
                and not _listed_comparison(spec, [scripts[k] for k in ids], profile)):
            return '本次比較需使用同一團型；未選團型先提供拼團參考價，不套用其他團型或猜獨團加價。'
        explanation_ids = [key for key, s in scripts.items() if s.get('quote_group_type') in groups]
        for extra in pricing:
            if extra is not message and not _validated_explanation(extra, spec, explanation_ids):
                return '完整比較報價只發一次；補充解釋可引用本線同團型已有依據的價格，不另發整份報價或猜配置以外的金額。'
        return None
    count = profile.get('party_size')
    if count is None or profile.get('party_size_range'):
        reference = shared_reference(spec)
        if not reference or profile.get('group_type', 'undecided') not in ('shared', 'undecided'):
            return '本次沒有適用的拼團參考價；按已知團型提供可核對方案，不把拼團參考價當包團報價。'
        expected = reference['id']
        full_quotes = [m for m in pricing if not m.get('text')]
        if (len(full_quotes) > 1 or any(m.get('script_id') != expected for m in full_quotes)
                or any(not _validated_explanation(m, spec, [expected]) for m in pricing if m.get('text'))):
            if applicable is not None:
                applicable['party_price'] = _party_price(reference, reference=True)
            return f'人數未定可先用{expected}的拼團參考優惠價，不寫成已確定人數；比較不同人數用quote_options，不能任選較低檔位或編造金額。'
        return None
    if type(count) is not int or count < 1:
        return '人數資料無效，不用它核價；保留客戶實際表達，未知人數可用已配置拼團參考價。'
    group = profile.get('group_type', 'undecided')
    if group not in ('shared', 'private', 'undecided'):
        return '先確認拼團或獨團選擇，不猜團型核價。'
    script = _party_script(spec, count, group)
    if script is None:
        if spec.get('rate_service') == 'chinese_guide':
            return '所询人数或团型没有对应价档。说明费用仍待核对，保留其他答复，不擅自替换团型。'
        return '尚無此人數／團型的完整最終報價模板，不能推斷獨團加價或套用其他團型價格；需要實際報價時靜默交接核對。'
    expected = script['id']
    full_quotes = [m for m in pricing if not m.get('text')]
    if (len(full_quotes) > 1 or any(m.get('script_id') != expected for m in full_quotes)
            or any(not _validated_explanation(m, spec, [expected]) for m in pricing if m.get('text'))):
        if applicable is not None:
            applicable['party_price'] = _party_price(script, reference=False)
        return f'上一候選含本輪方案以外的金額或重複模板，尚未發送。保持客戶問題範圍，只修正沒有依據的金額。只問已含優惠或能否再減，直接用text解釋本方案已核對價格即可，不追加其他人數、不重發包含／不含；可引用{expected}作來源。客戶要完整新報價時才引用此模板並把text留空。'
    return None


def text_amounts(text):
    from app.reception_v3.seasonal_quotes import trip_quote_amounts
    # In fixed copy such as "優惠價：人民幣¥ 9,480 /人" the comma belongs
    # to the amount, not to the set of possible clause terminators.
    text = re.sub(r'(?<=\d),(?=\d{3}(?!\d))', '', text)
    normalized = re.sub(r'(?<![\d.,])(\d[\d,]*(?:\.\d+)?)\s*(CNY|RMB)\b',
                        r'\2 \1', text, flags=re.I)
    return set(trip_quote_amounts(normalized))


def _validated_explanation(message, spec, ids):
    """Verify the model's price source without classifying its wording."""
    if (not message.get('text') or (message.get('script_id') and message['script_id'] not in ids)
            or message.get('quote_options') or message.get('asset_keys') or message.get('material_rule_id')):
        return False
    scripts = {s['id']: s for s in spec['scripts'] if s.get('status') == 'active' and s.get('price_cny')}
    if any(key not in scripts for key in ids):
        return False
    amounts = {scripts[key]['price_cny'] for key in ids}
    quoted = text_amounts(message['text'])
    if message.get('is_trip_quote'):
        # An actual quote must contain a verified amount. A standalone base
        # price is only useful as context when explaining a discount.
        return bool(quoted) and quoted <= amounts
    return quoted <= amounts | {spec['party_pricing']['base_price_cny']}


def comparison_text(spec, ids, *, show_difference=False, notice_first=False):
    """Render verified alternatives, grouping equal effective per-person prices.

    Preserve the configured price line's wording and every surrounding term;
    amounts come from personalized scripts, including any valid legacy ceiling.
    The caller validates the IDs and common group before rendering.
    """
    scripts = {s['id']: s for s in spec['scripts']}
    selected = [scripts[key] for key in ids]
    if (spec.get('seasonal_pricing') or {}).get('group_pricing'):
        # The model selected these precomputed references. No text is inspected
        # or rewritten; equal-price alternatives share one displayed price.
        grouped = {}
        for script in selected:
            grouped.setdefault((script['quote_group_type'], script['price_cny']), []).append(script['party_size_min'])
        return '\n'.join(
            '／'.join(f'{n}位' for n in dict.fromkeys(counts))
            + ('獨立包團' if kind == 'private' else '拼團')
            + f'優惠價：人民幣{amount:,}元／人（兩人一房）。'
            for (kind, amount), counts in grouped.items())
    # Every amount keeps its own group template. Equal amounts from different
    # group types are distinct offers, not interchangeable head-count tiers.
    terms = []
    by_price = {}
    for script in selected:
        kind = script['quote_group_type']
        template = spec['party_pricing'][kind + '_template']
        before, after = template.split('{amount}')
        header, _, price_prefix = before.rpartition('\n')
        price_suffix, _, footer = after.partition('\n')
        terms.append((header, footer))
        by_price.setdefault((kind, script['price_cny'], price_prefix, price_suffix), []).append(script['party_size_min'])
    if len(set(terms)) != 1:
        # Different inclusions or conditions must not borrow the first offer's
        # footer. Preserve each complete approved quote in that case.
        cards = [s['answer_text'] for s in selected]
        if diff := _alternative_difference(spec, selected):
            cards.append(diff)
        return '\n\n'.join(cards)
    header, footer = terms[0]
    locale = spec.get('quote_locale')
    lines = []
    for (_, amount, prefix, suffix), counts in by_price.items():
        counts = list(dict.fromkeys(counts))
        if locale == 'en':
            label = ' / '.join(map(str, counts)) + (' traveller' if counts == [1] else ' travellers') + ' — '
        elif locale in ('zh-Hans', 'zh-Hant'):
            label = '／'.join(f'{count} 位' for count in counts) + '同行，'
        else:
            label = '／'.join(f'{count}位' for count in counts) + '報名：'
        lines.append(f'{label}{prefix}{amount:,}{suffix}')
        if len(counts) == 1 and (total := _estimate_line(spec, counts[0], amount)):
            lines.append(total)
    if diff := _alternative_difference(spec, selected):
        lines.append(diff)
    if ((show_difference or locale in ('en', 'zh-Hans', 'zh-Hant')) and len(selected) == 2
            and len({s['quote_group_type'] for s in selected}) == 1):
        low, high = sorted(selected, key=lambda s:s['price_cny'])
        difference = high['price_cny'] - low['price_cny']
        count = low['party_size_min']
        if difference and low['party_size_min'] != high['party_size_min']:
            if locale == 'en':
                lines.append(f'The rate for {count} is CNY {difference:,} less per person.')
            elif locale == 'zh-Hant' or show_difference:
                lines.append(f"和 {high['party_size_min']} 位相比，{count} 位同行每人少付人民幣 {difference:,} 元。")
            else:
                lines.append(f'{count}人方案每人少付人民币 {difference:,} 元。')
    from app.reception_v3.inbound_terms import quote_note
    body = '\n'.join(part for part in (header, '\n'.join(lines), footer) if part)
    notice = quote_note(spec, selected)
    if notice_first and notice:
        return notice.lstrip('\n') + '\n\n' + body
    return body + notice


def apply_price_scripts(spec, *, legacy_ceiling=None):
    spec['scripts'] = [s for s in spec['scripts'] if not s['id'].startswith('price')]
    if spec.get('party_pricing_enabled', True):
        spec['scripts'] += price_scripts(spec['party_pricing'], legacy_ceiling=legacy_ceiling)
        if spec.get('shared_notice'):
            from app.reception_v3.inbound_terms import label_quotes
            label_quotes(spec)
    # Old static quote groups/facts must not compete with calculated templates.
    for key in ('price_reference', 'price_deferral'):
        if key in spec['groups']:
            spec['groups'][key]['text'] = '人數未定可先用pricing_evidence.reference_script_id提供拼團參考優惠價；比較用quote_options，確認人數後用對應price_*模板。'
    spec['quote_policy'] = None
