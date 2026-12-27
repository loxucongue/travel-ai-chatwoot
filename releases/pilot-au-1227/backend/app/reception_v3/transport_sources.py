"""Public rail statements backed by the current web snapshot and product package.

The caller supplies active_web_facts (before the compact model view) and the
effective bundle, including on delivery. No timetable, inventory or booking
receipt is available from either source.
"""
from hashlib import sha256
import json
import re


# Audited excerpts, not a fallback catalogue. A changed source must be reviewed
# before its old excerpt can be used again. Reordering other facts is harmless.
# Website: reviewed-library.json, transport_and_transfers, [text, source URL].
_ASSISTANCE = 'b4451973f0e8cbffbb352cfe5f72e29aab9a571b90f6e6e77af8c50e2bb4eb9b'
# A published rail fee statement is scoped to the facts and, where
# applicable, the active airfare script reviewed for this product.
_RAIL = '這條行程的團費包含行程內的拉日鐵路票，不含往返西藏的火車票。'
_INCLUSION = {
    'tibet_essence_8d': (('included', 'excluded'), 'airfare', _RAIL,
                         'bb5b669209070b0ebf44334097903aeb45d91549d329b0d13d4c52faa9aa1c01'),
    'tibet_overview_10d': (('included', 'excluded'), 'airfare', _RAIL,
                           '52aa632004efac94917d3a362fa9ce201aa5c892a0a5381c2816a0b0ced02813'),
    'tibet_linzhi_8d': (('included', 'excluded'), 'airfare', _RAIL,
                        'bdbbd27334dbe582e228bad207b35ea9b487e06e825bc0fec7bf68ee090ea4af'),
    'tibet_ali_15d': (('inclusions', 'exclusions'), None,
                      '阿里15日團費含拉薩機場或火車站的接送，不含往返拉薩的火車票。',
                      '2f426e19269ed92038e85c051307879b190d839fc8b79949a12d07378c165362'),
}
# Route package: [daily itinerary fact]. This supports no fee statement.
_ITINERARY = {
    'peach_9d_2027': (9, '7a4e6b371196b609a4e50aa09ad4933c467b50f35598bdef31d91c5d9e7ca887'),
    'peach_11d_2027': (11, 'ed1f63d66f39627eed14f671129346ea67930d7bf445f26e8fee0780db65301e'),
}


def _digest(records):
    data = json.dumps(records, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return sha256(data.encode()).hexdigest()


def _unique(records, key):
    matches = [r for r in records or [] if isinstance(r, dict) and r.get('id') == key]
    return matches[0] if len(matches) == 1 else None


def _assistance(knowledge):
    if not isinstance(knowledge, dict) or not knowledge.get('version'):
        return False
    facts = knowledge.get('facts') or []
    matches = [f for f in facts if isinstance(f, dict) and f.get('module_key') == 'transport_and_transfers'
               and _digest([f.get('text'), f.get('source')]) == _ASSISTANCE]
    if len(matches) != 1:
        return False
    fact = matches[0]
    key = fact.get('id')
    return (isinstance(key, str) and re.fullmatch(r'web\.[1-9]\d*\.[1-9]\d*\.\d+\.\d+', key)
            and _unique(facts, key) is fact and fact.get('verified_at')
            and fact.get('status', 'active') == 'active' and fact.get('enabled', True) is True
            and not fact.get('branches') and not fact.get('answer_requirements'))


def checked_tour_span(context, route):
    """The itinerary's end is computable. The transfer and arrival are not."""
    from datetime import date, timedelta
    from app.reception_v3.party_quotes import customer_period
    profile = context.get('profile') or {}
    checked = profile.get('_departure_check') or {}
    if (checked.get('origin') != 'customer' or checked.get('route') != route
            or not checked.get('start') or checked['start'] != checked.get('end')
            or (checked.get('result') or {}).get('departure_examples') != [checked['start']]
            or 'rail_itinerary' not in capabilities(None, context['skills'], route)):
        return None
    period = customer_period(context, route, profile)
    if period != {'start': checked['start'], 'end': checked['start']}:
        return None
    try:
        first = date.fromisoformat(checked['start'])
        last = first + timedelta(days=_ITINERARY[route][0] - 1)
    except (ValueError, TypeError, OverflowError):
        return None
    return dict(departure=first.isoformat(), final_tour_day=last.isoformat(),
                scope='仅按当前查询的已公布团期推算行程末日，未确认名额、离团班次或下一站到达日。')


def published_date(bundle, route, day):
    """Only a fixed, unique catalogue departure can survive a rejected train claim."""
    from datetime import date
    if not isinstance(day, str):
        return False
    try:
        date.fromisoformat(day)
    except ValueError:
        return False
    policy = (active_product(bundle, route) or {}).get('seasonal_pricing') or {}
    return (policy.get('schedule_mode') == 'fixed_dates'
            and sum(item.get('date') == day for item in policy.get('departures', [])) == 1)


def active_product(bundle, route):
    """An empty scope permits generic questions. A disabled product does not."""
    if bundle.get('market') or (route is not None and not isinstance(route, str)):
        return None
    spec = bundle.get('routes', {}).get(route) if route else {}
    enabled = bundle.get('routing', {}).get('enabled_route_variants')
    if (not isinstance(spec, dict) or spec.get('enabled', True) is not True
            or spec.get('status', 'active') != 'active' or (route and enabled is not None and route not in enabled)):
        return None
    return spec


def capabilities(knowledge, bundle, route) -> dict[str, str]:
    """A general service may be discussed before a product is chosen."""
    spec = active_product(bundle, route)
    if spec is None:
        return {}
    result = {}
    if _assistance(knowledge):
        result['rail_assistance'] = ('我們有提供火車和青藏鐵路的搭乘建議與代訂協助。'
                                     '具體路段能否代訂、車次、票價和銜接時間仍需另行核實。')
    facts = spec.get('facts', [])
    if route in _INCLUSION:
        sources, script, terms, digest = _INCLUSION[route]
        evidence = [_unique(facts, f'{route}.{key}') for key in sources]
        if script:
            evidence.append(_unique(spec.get('scripts', []), script))
        if _digest(evidence) == digest:
            result['rail_inclusion'] = terms
            if route == 'tibet_ali_15d':
                result['rail_transfer'] = '拉薩火車站接送'
    elif route in _ITINERARY:
        days, digest = _ITINERARY[route]
        if _digest([_unique(facts, f'route.{days}.days')]) == digest:
            result['rail_itinerary'] = (f'桃花{days}日行程第{days - 1}天從日喀則搭拉日鐵路回拉薩，'
                                        f'第{days}天在拉薩送機或送到火車站。')
    return result
