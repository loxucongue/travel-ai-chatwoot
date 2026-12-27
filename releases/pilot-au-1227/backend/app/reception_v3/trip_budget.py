"""Derive a conditional per-person budget from verified tour and air prices.

The model chooses the scope. Neither model amounts nor old chat text are
inputs. Fixed departure prices stay paired with their own flight season.
"""
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from hashlib import sha256
import json
import re
from typing import Literal

from app.reception_v3.route_choice import PEACH_ROUTES


AIR_FACT = 'service.taiwan_flights.price_reference'
INTERNATIONAL = 'taiwan_chengdu'
# Translate stable product ids to the labels in the approved service table.
# The table owns both the applicable airport column and all amounts.
PRODUCTS = {
    'peach_9d_2027': '桃花9天', 'peach_11d_2027': '桃花11天',
    'tibet_linzhi_8d': '林芝8天', 'tibet_essence_8d': '精華8天',
    'tibet_overview_10d': '全覽10天', 'tibet_winter_8d': '冬遊8天',
    'tibet_ali_15d': '阿里15天',
}
AIRPORTS = {'linzhi_in_lhasa_out': '林芝進、拉薩出', 'lhasa_in_lhasa_out': '拉薩進出'}
PEACH = '3/20–4/10（含首尾），優先於3月及4月普通行'


def _source(bundle):
    knowledge = bundle.get('service_knowledge')
    facts = knowledge.get('facts') if isinstance(knowledge, dict) else None
    if not isinstance(facts, list):
        return {}
    rows = [f for f in facts
            if isinstance(f, dict) and f.get('id') == AIR_FACT and f.get('enabled', True) is True
            and isinstance(f.get('source_ref'), str) and f['source_ref'].strip()
            and f.get('status', 'active') == 'active']
    return rows[0] if len(rows) == 1 else {}


def table_current(bundle, website_facts):
    """Conflicting publications cannot authorize the original standalone table."""
    source = _source(bundle)
    return bool(source and all(f == source for f in website_facts or () if f.get('id') == AIR_FACT))


def available(bundle):
    return bool(not bundle.get('market') and PRODUCTS.keys() & bundle['routes'].keys() and _source(bundle))


def source_marker(bundle, route):
    # Price validity is checked separately by party_quote / seasonal_quotes.
    if route == '':
        # This leg has no product, calendar or customer-selected airport.
        digest = sha256(json.dumps(_source(bundle), sort_keys=True).encode()).hexdigest()
        return {'route': '', 'air_scope': INTERNATIONAL, 'digest': digest}
    spec = bundle['routes'].get(route, {})
    inputs = [_source(bundle), spec.get('departure_availability'), spec.get('seasonal_pricing')]
    return {'route': route, 'digest': sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()}


def current_source(bundle, marker, *, active_route=''):
    if not isinstance(marker, dict) or bundle.get('market') or not isinstance(marker.get('route'), str):
        return False
    route = marker['route']
    if route == '':
        if not _international_fare(bundle, active_route):
            return False
    elif route not in PRODUCTS or route not in bundle['routes']:
        return False
    return marker == source_marker(bundle, route)


def _range(values):
    if (isinstance(values, list) and len(values) == 2 and all(type(v) is int for v in values)
            and 0 < values[0] <= values[1]):
        return tuple(values)
    return None


def _period(day, policy):
    # No public holiday calendar is connected. Never infer holiday boundaries
    # from a regular fare row, including special tours with their own rate.
    month, md = day.month, day.strftime('%m-%d')
    if (month in (1, 2) or (month in (5, 10) and day.day <= 10)
            or any(start <= md <= end for start, end in policy.get('holiday_ranges', []))):
        return None
    if '03-20' <= md <= '04-10':
        return PEACH
    if month in (3, 4):
        return f'{month}月，桃花節以外'
    return f'{month}月' if month < 11 else '11月–次年2月'


def _window(start, end, policy):
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    span = (last - first).days
    if not 0 <= span <= 366:
        return None
    periods = {_period(first + timedelta(days=i), policy) for i in range(span + 1)}
    return periods.pop() if len(periods) == 1 else None


def _domestic(table, period, column):
    rows = table.get('domestic_ranges')
    if not period or not isinstance(rows, list) or not table.get('exceptions'):
        return None
    matches = [r for r in rows if isinstance(r, dict) and r.get('period') == period]
    return _range(matches[0].get(column)) if len(matches) == 1 else None


@dataclass(frozen=True)
class Cost:
    kind: Literal['tour', 'international', 'domestic', 'single_room', 'private_fee', 'lodging', 'optional']
    bounds: tuple[int, int] | None
    source: str
    condition: str
    status: Literal['quoted', 'reference', 'pending']
    currency: str = 'CNY'
    unit: Literal['per_person', 'per_group', 'per_room'] = 'per_person'
    included_in_tour: bool = False


@dataclass(frozen=True)
class Estimate:
    label: str
    items: tuple[Cost, ...]

    def component(self, kind):
        # A repeated reference is one charge. Conflicting sources are unresolved.
        matches = {item for item in self.items if item.kind == kind}
        return matches.pop() if len(matches) == 1 else None

    def subtotal(self, *requested, currency='CNY', unit='per_person'):
        """No inferred group multiplication, currency exchange or missing-as-zero."""
        if not requested:
            return None
        low = high = 0
        for kind in set(requested):
            item = self.component(kind)
            if item is None:
                return None
            if item.included_in_tour and kind != 'tour' and 'tour' in requested:
                continue
            if (item.currency != currency or item.unit != unit or item.status == 'pending'
                    or not item.source or not item.condition or not item.bounds or len(item.bounds) != 2
                    or any(type(x) is not int for x in item.bounds) or not 0 <= item.bounds[0] <= item.bounds[1]):
                return None
            low += item.bounds[0]
            high += item.bounds[1]
        return low, high

    @property
    def total(self):
        return self.subtotal('tour', 'international', 'domestic')


def _amount(value):
    return (value, value) if type(value) is int and value >= 0 else None


def _air_table(bundle):
    source = _source(bundle)
    table = source.get('details')
    if (not isinstance(table, dict) or table.get('currency') != 'CNY'
            or not isinstance(table.get('unit'), str) or '每人往返' not in table['unit']):
        table = {}
    return source, table, _range(table.get('international_taiwan_chengdu_roundtrip'))


def _air_inputs(bundle, route):
    source, table, international = _air_table(bundle)
    columns = table.get('route_columns')
    matches = [key for key, labels in columns.items() if key in AIRPORTS and isinstance(labels, list)
               and PRODUCTS[route] in labels] if isinstance(columns, dict) else []
    column = matches[0] if len(matches) == 1 else None
    return source, table, international, column


def estimates(bundle, route, message, offers, party=None):
    """Only called after price scope validation. Each option has its own basis."""
    spec = bundle['routes'][route]
    policy = spec.get('seasonal_pricing') or {}
    scripts = {s['id']: s for s in spec['scripts'] if s.get('status') == 'active'}
    source, table, international, column = _air_inputs(bundle, route)
    departures = {r['script_id']: r for field in ('departures', 'special_departures')
                  for r in policy.get(field, [])}
    alternatives = message.get('quote_options')
    lines = []
    for key in alternatives or [message.get('script_id')]:
        script = scripts.get(key, {})
        fixed = departures.get(key)
        band = next((b for b in policy.get('bands', []) if b['script_id'] == key), None)
        fare = (fixed or band or script).get('price_cny')
        if type(fare) is not int or fare <= 0:
            return [], ''
        label = ''
        if offers:
            windows = {(o['start'], o['end']) for o in offers if o['script_id'] == key}
            if fixed and windows:
                windows = {(fixed['date'], fixed['date'])}
            if len(windows) != 1:
                return [], ''
            start, end = windows.pop()
            period = _window(start, end, policy)
            label = (start if start == end else f'{start}～{end}') + ' '
            if not fixed and not band:
                # A calculated party script has its own price but the same
                # conditional room supplement as its checked seasonal band.
                from app.reception_v3.seasonal_quotes import _in_ranges
                dates = (date.fromisoformat(start), date.fromisoformat(end))
                bands = [b for b in policy.get('bands', []) if all(_in_ranges(d, b['ranges']) for d in dates)]
                band = bands[0] if len(bands) == 1 else None
        elif route in PEACH_ROUTES:
            # A product's full availability may supply the season, never an
            # advertised interval silently stored as a customer's chosen day.
            calendar = spec.get('departure_availability') or {}
            period = PEACH if calendar.get('ranges') == [['03-20', '04-10']] else None
        else:
            return [], ''
        if script.get('quote_group_type'):
            if alternatives:
                label += f"{script['party_size_min']}位"
            label += '包團' if script['quote_group_type'] == 'private' else '拼團'
        domestic = _domestic(table, period, column)
        group = spec.get('party_pricing') or policy.get('group_pricing') or {}
        is_private = script.get('quote_group_type') == 'private'
        extra = group.get('private_supplements_per_person', {}).get(str(script.get('party_size_min'))) if is_private else None
        room = (fixed or band or {}).get('single_supplement_cny')
        basis = offers[0] if offers else party or {}
        reference = bool(alternatives or not basis.get('party_size'))
        price_ref = f'{route}/{key}'
        flight_ref = source.get('source_ref', '')
        lines.append(Estimate(label.strip(), (
            Cost('tour', _amount(fare), price_ref, label.strip() or route, 'reference' if reference else 'quoted'),
            Cost('international', international, flight_ref, '台灣往返成都', 'reference' if international else 'pending'),
            Cost('domestic', domestic, flight_ref, f'{column}/{period}', 'reference' if domestic else 'pending'),
            Cost('single_room', _amount(room), price_ref, '需單房或未拼成房', 'quoted' if room else 'pending'),
            Cost('private_fee', _amount(extra), price_ref, '選擇該人數包團', 'quoted' if extra is not None else 'pending',
                 included_in_tour=is_private),
            Cost('lodging', None, 'service.taiwan_flights.costs', '成都前後住宿', 'pending', unit='per_room'),
            Cost('optional', None, '', '選購自費項目', 'pending'),
        )))
    return lines, AIRPORTS.get(column, '')


def _display(pair):
    return f'{pair[0]:,}～{pair[1]:,}元' if pair else '待核'


def _air_scope(bundle, route, locale):
    if (bundle.get('market') or locale not in ('zh-Hant', 'zh-Hans')
            or not isinstance(route, str) or route not in PRODUCTS
            or not isinstance(bundle.get('routes', {}).get(route), dict)):
        return None
    _, table, international, column = _air_inputs(bundle, route)
    if not column or not (international or table.get('domestic_ranges') and table.get('exceptions')):
        return None
    return table, international, column


def _international_fare(bundle, active_route):
    # Once a product is in focus, use its own action and airport column.
    # Without one, the service still needs an enabled Taiwan Tibet catalog.
    routes = bundle.get('routes') or {}
    if active_route or bundle.get('market') or not any(isinstance(routes.get(key), dict) for key in PRODUCTS):
        return None
    _, _, international = _air_table(bundle)
    return international


def air_action(bundle, route, locale, *, active_route='') -> dict | None:
    if route == '':
        if locale not in ('zh-Hant', 'zh-Hans') or not _international_fare(bundle, active_route):
            return None
        return {
            'message': {'budget': 'airfare_only', 'air_scope': INTERNATIONAL},
            'source': AIR_FACT,
            'usage': '线路未定，问台湾往返成都或经成都两段机票时，直接复制 message 到 messages。'
                     '已核台湾往返成都参考，若另有内陆段，按进出城市和月份另核。'
                     '出发地未定仅作条件示例，明确从其他地区出发时不用。不要另写金额或换算。',
        }
    scope = _air_scope(bundle, route, locale)
    if not scope:
        return None
    # The short view omits the detailed fare table. Keep its airport column
    # available for booking questions, even when a price was not requested.
    return {
        'message': {'route': route, 'budget': 'airfare_only'},
        'source': AIR_FACT,
        'flight_path': {'transfer': '成都', 'tibet': AIRPORTS[scope[2]]},
        'usage': '按台湾经成都往返西藏的方案，自购票先分清中转和本线进出城市，接送以行程首末日为准。'
                 '问两段机票参考时才将 message 放入 messages，text 和报价字段留空。'
                 '所问月份填 air_month 整数 1–12，未知省略，不改团期。仅有人民币参考，无换算依据。',
    }


def _figures(line):
    """Read explicit units next to figures, never inherit one across customer messages."""
    from app.reception_v3.party_quotes import _FARE_CURRENCY, _monetary_text
    pattern = (rf'(?<![A-Za-z\d./-])(?:(?P<before>{_FARE_CURRENCY})\s*)?'
               rf'(?P<number>\d{{3,9}}(?:\.\d{{1,2}})?)(?!\d|[./-]\d|\s*[年月日天位])'
               rf'(?:\s*(?P<after>{_FARE_CURRENCY}))?')
    for match in re.finditer(pattern, _monetary_text(line), re.I):
        yield match['number'], match['before'] or match['after']


def constraint_sources(context):
    """Identify customer figures, without assigning purpose, unit or party.

    The advisor decides whether a figure is a goal, another quote, or unrelated.
    Only source identifiers are projected. Never promote a figure to a rate.
    """
    from app.reception_v3.consultation import DELIVERED, source
    from app.reception_v3.contact_policy import fresh_questions

    if context.get('event') != 'customer_message':
        return []
    result = []
    history = context.get('messages', [])
    # An unanswered charge stays in the review queue. It cannot authorize
    # the same comparison again after an answer or pending notice went out.
    for i in range(len(history) - 1, -1, -1):
        previous = history[i]
        if (previous.get('direction') == 'outgoing' and not previous.get('private')
                and previous.get('status') in DELIVERED and previous.get('v3_kind') not in ('opening', 'greeting')):
            history = history[i + 1:]
            break
    for m in fresh_questions(context):
        key, text = m.get('id'), m.get('content')
        if (not isinstance(key, str) or not key or not isinstance(text, str)
                or m.get('content_type') not in (None, '', 'text') or m.get('attachments')
                or key in context.get('product_title_message_ids', [])
                or key in (context.get('state') or {}).get('operator_resume_history_ids', [])):
            continue
        item = source(history, key, 'incoming')
        if (item and item.get('content') == text and not item.get('attachments')
                and any(len(value.split('.')[0]) <= 7 for value, _unit in _figures(text))):
            result.append(key)
    return result


CONSTRAINT_SCOPE = (
    '数字只指向客户原话。先分清预算、旧报价与其他数字，币种和人均口径按原话。'
    '问如何调整时，先说明保留什么、改变什么、影响什么。可以不复述金额，'
    '不把目标当报价或承诺省钱。另问新价才用核价动作。'
)


def _customer_figures(context):
    from app.reception_v3.contact_policy import fresh_questions

    entries = []
    for m in fresh_questions(context):
        if not m.get('id') or m.get('content_type', 'text') != 'text':
            continue
        for index, line in enumerate((m.get('content') or '').splitlines(), 1):
            for number, unit in _figures(line):
                entries.append(dict(message_id=m['id'], line=index, number=number, currency=unit))
                if len(entries) > 4:
                    return []
    explicit = {r['number'] for r in entries if r['currency']}
    unlabelled = {r['number'] for r in entries if not r['currency']} - explicit
    return entries if explicit and unlabelled else []


BUDGET_SCOPE = (
    '按 last_airfare.customer_figures 逐条看客户的预算原话。币种只属于明确标出的数字，'
    '多条数字的关系和对应航段都未核实。只解释已报的范围和仍缺的依据，'
    '不把预算拆段、相加或换算。客户另问报价时仍用已核动作。'
)


def customer_budget_error(decision, receipt):
    """A partial fare receipt cannot assign a new unit to a pair of customer figures."""
    entries = (receipt or {}).get('customer_figures')
    if not entries or decision.get('action') != 'reply':
        return
    labelled = {r['number'] for r in entries if r['currency']}
    unlabelled = {r['number'] for r in entries} - labelled
    for message in decision.get('messages', []):
        text = (message.get('text') or '').strip()
        if (not text or text.endswith(('?', '？')) or message.get('purpose', 'reply') != 'reply'
                or any(message.get(k) for k in ('script_id', 'is_trip_quote', 'budget', 'quote_options'))):
            continue
        # Do not reject an isolated budget, separate service prices, a clarification
        # or a program-rendered tariff. Only check a paired restatement in one draft.
        claims = {number: unit for number, unit in _figures(text) if unit}
        # Published CNY ranges next to the customer's separate foreign budget
        # are not a pair of same-currency customer prices.
        for a in claims.keys() & unlabelled:
            for b in claims.keys() & labelled:
                if claims[a].casefold() == claims[b].casefold():
                    return BUDGET_SCOPE


def recent_air_scope(context, actions, locale):
    """Recover coverage, not a price, from the last delivered standalone estimate.

    Live receipt filtering happens before the turn. Rebuild the expected
    undated card from the current source, including its product and locale.
    A subtotal with a verified second leg, a different product, or a prior
    customer turn must never supply this context.
    """
    bundle = context['skills']
    selected = context.get('route_variant') or ''
    discussion = (context.get('profile') or {}).get('discussion_route', '')
    pending = {m.get('id') for m in context.get('buffered_questions') or ()}
    if not actions or not pending or not table_current(bundle, context.get('website_facts')):
        return None
    for m in reversed(context.get('messages') or []):
        if m.get('private') or m.get('id') in pending:
            continue
        if m.get('direction') == 'incoming':
            break
        if (m.get('direction') != 'outgoing' or not m.get('air_context') or not m.get('id')
                or m.get('status') not in ('delivered', 'read', 'simulated_delivered', 'submitted', 'sent')):
            continue
        marker = m.get('air_budget')
        if (m['air_context'] != {'selected': selected, 'discussion': discussion}
                or not current_source(bundle, marker, active_route=selected or discussion)):
            return None
        route = marker['route']
        key = route or INTERNATIONAL
        if key not in actions or (route and _air_periods(bundle['routes'][route], route, None)):
            return None
        expected = air_reference(bundle, route, None, locale, air_scope=marker.get('air_scope', ''),
                                 active_route=selected or discussion)
        if not expected or m.get('content') != expected or not _air_table(bundle)[2]:
            return None
        figures = _customer_figures(context)
        return dict(message_id=m['id'], scope=key, covered='台湾往返成都参考',
                    **({'customer_figures': figures, 'leg_assignment': None} if figures else {}),
                    pending='进藏段的出发月份' if route else '进藏段的进出城市和出发月份',
                    currency='CNY', total=None, exchange_rate=None,
                    advice='已报单段，合计和换汇均无依据。客户自估仅作预算目标，回应其顾虑和缺项，'
                           '无需认可或复述数字。普通时段与假期票价条件不同。')
    return None


def _air_periods(spec, route, month):
    # Only month/day affect the fare. A leap year covers every possible day
    # without assigning a departure date or guessing a holiday calendar.
    policy = spec.get('seasonal_pricing') or {}
    if route in PEACH_ROUTES:
        calendar = spec.get('departure_availability') or {}
        if month not in (None, 3, 4) or calendar.get('ranges') != [['03-20', '04-10']]:
            return []
        start = date(2000, 4, 1) if month == 4 else date(2000, 3, 20)
        end = date(2000, 3, 31) if month == 3 else date(2000, 4, 10)
    elif month is None:
        return []
    else:
        start, end = date(2000, month, 1), date(2000, month, monthrange(2000, month)[1])
    return list(dict.fromkeys(_period(start + timedelta(days=i), policy)
                              for i in range((end - start).days + 1)))


def _localized(text, locale):
    if locale == 'zh-Hans':
        from app.reception_v3.party_quotes import _simplified
        return _simplified().convert(text)
    return text


def air_reference(bundle, route, month: int | None, locale, *, air_scope='', active_route='') -> str:
    """Two separate flight references, independent of party and tour prices."""
    if month is not None and (type(month) is not int or not 1 <= month <= 12):
        return ''
    if air_scope:
        if air_scope != INTERNATIONAL or route != '' or locale not in ('zh-Hant', 'zh-Hans'):
            return ''
        bounds = _international_fare(bundle, active_route)
        if not bounds:
            return ''
        return _localized(
            f'若從台灣出發，往返成都的機票每人約人民幣{_display(bounds)}。'
            '建議提早買，旺季可能更貴，實際票價依日期和航班而定。\n'
            '若還要從成都往返西藏，內陸段另計，需按進出城市和出發月份核對。', locale)
    scope = _air_scope(bundle, route, locale)
    if not scope:
        return ''
    table, international, column = scope
    periods = _air_periods(bundle['routes'][route], route, month)
    fares = []
    for period in periods:
        if not period:
            continue
        label = '桃花季（3/20～4/10）' if period == PEACH else f'{month}月一般時段'
        if month in (3, 4) and period != PEACH:
            label = f'{month}月桃花季以外'
        bounds = _domestic(table, period, column)
        fares.append(label + ('約' + _display(bounds) if bounds else '票價待核'))
    if None in periods:
        if month in (1, 2):
            fares.append(f'{month}月需按日期另核，春節前後15天票價變動較大')
        else:
            fares.append('黃金週等假期票價需另核')
    domestic = '，'.join(fares) if fares else '票價需按日期另核'
    if not periods and month is None and international:
        domestic += '，還缺出發月份，遇到黃金週或春節前後票價變動較大。上面的金額只含台灣往返成都'
    lines = [
        f'若從台灣出發，{PRODUCTS[route]}每人往返機票參考（人民幣）',
        '台灣往返成都' + ('約' + _display(international) if international else '票價待核') + '。',
        f'成都往返西藏（{AIRPORTS[column]}，含機建燃油）{domestic}。',
        '台灣往返成都建議提早買，實際票價依日期和航班而定。',
    ]
    return _localized('\n'.join(lines), locale)


def render(bundle, route, message, offers, locale, party=None):
    if (message.get('budget') != 'tour_with_airfare' or bundle.get('market') or route not in PRODUCTS
            or locale not in ('zh-Hant', 'zh-Hans') or message.get('text')):
        return ''
    lines, airports = estimates(bundle, route, message, offers, party)
    if not lines:
        return ''
    head = f'若從台灣出發，{PRODUCTS[route]}每人參考預算（人民幣）'
    international = lines[0].subtotal('international')
    result = [head, '台灣往返成都約' + _display(international) if international
              else '台灣往返成都票價待核']
    for line in lines:
        label = line.label + ' ' if line.label else ''
        domestic = line.subtotal('domestic')
        detail = f"{label}團費{line.subtotal('tour')[0]:,}元"
        if domestic:
            detail += f'，成都往返西藏（{airports}）約{_display(domestic)}（含機建燃油）'
        else:
            detail += '，成都往返西藏票價需按日期另核'
        if line.total:
            detail += f'，團費加兩段機票約{_display(line.total)}'
        result.append(detail + '。')
    result.append('成都住宿和可能的單房差另計。建議提早買票，實際票價依日期及航班而定。')
    return _localized('\n'.join(result), locale)
