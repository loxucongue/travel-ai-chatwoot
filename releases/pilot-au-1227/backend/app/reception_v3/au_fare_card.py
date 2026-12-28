"""Present vetted AU shared fares together without flattening product references."""
from hashlib import sha256
import json

from app.reception_v3 import inbound_terms, markets, party_windows

ROUTES = {'peach_9d_2027': 9, 'peach_11d_2027': 11}
# Conservative application budget for one atomic Facebook page message.
MAX_CARD_BYTES = 1500
# Reviewed AU group-formation policy and all three translations of its notice.
# Never apply the explanation to a different policy just because prices exist.
FORMATION = '29f97fccc11fe1566028dc4ba006ce5ca551c1d41d1d51f0a8347ca3bea0f44b'
INTRO = {
    'en': ('No need to fill the group yourself. Parties of 1–3 can ask to join. '
           'We still need to confirm a full group of 4–6.'),
    'zh-Hans': '不用自己凑齐全团。1 至 3 人可申请拼团，全团 4 至 6 人，能否成团还要确认。',
    'zh-Hant': '不用自己湊齊全團。1 至 3 位可申請併團，全團 4 至 6 位，能否成團還要確認。',
}


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def approved_terms(bundle):
    """Both products must still support the same published service, dates and terms."""
    market, routes = bundle.get('market') or {}, bundle.get('routes') or {}
    locale = market.get('locale')
    enabled = (bundle.get('routing') or {}).get('enabled_route_variants') or []
    if (market.get('id') != 'au_page' or not market.get('release_digest') or 'trial_note' in market
            or not all(route in enabled for route in ROUTES)
            or type(market.get('release_version')) is not int or market['release_version'] < 1
            or locale not in INTRO or not ROUTES.keys() <= routes.keys()):
        return None
    edition = markets.for_market('au_page')
    if market.get('revision') != edition['revision']:
        return None
    common = None
    for key, days in ROUTES.items():
        spec, item = routes[key], edition['products'][key]
        scope = item.get('fare_scope') or {}
        terms = inbound_terms.shared_fare_terms(spec)
        calendar = party_windows.calendar_for(spec)
        if (not terms or not calendar or not spec.get('party_pricing_enabled')
                or spec['party_pricing'].get('currency') != 'CNY' or spec.get('family') != 'au'
                or scope.get('service') != 'chinese_guide' or spec.get('passport_notice_days') != item['passport_notice_days']
                or calendar.get('years') != [scope.get('year')]
                or calendar.get('ranges') != [[d, d] for d in scope.get('listed', [])]
                or calendar.get('minimum_notice_days', 0) < scope.get('minimum_notice_days', 0)
                or spec.get('quote_locale') != locale or spec.get('itinerary_days') != days
                or spec.get('name') != item[locale][0] or spec.get('version') != edition['revision']
                or terms['shared'] != scope.get('shared_notice', {}).get(locale)
                or not terms['coverage'].startswith(scope['terms'][locale] + '\n')
                or not any(note in market.get('sales_note', '')
                           and _digest([note, scope['shared_notice']]) == FORMATION
                           for note in item.get('sales_notes', []))):
            return None
        if common is not None and common != (terms, calendar):
            return None
        common = terms, calendar
        for n in (1, 2, 3):
            if not _tier(spec, f'price_shared_{n}'):
                return None
    return common[0]


def _tier(spec, key):
    matches = [s for s in spec.get('scripts', []) if s.get('id') == key and s.get('status') == 'active']
    if len(matches) != 1:
        return None
    script, = matches
    n, amount = script.get('party_size_min'), script.get('price_cny')
    if (script.get('quote_group_type') != 'shared' or type(n) is not int or not 1 <= n <= 6
            or n != script.get('party_size_max') or key != f'price_shared_{n}'
            or type(amount) is not int or amount <= 0):
        return None
    expected = spec['party_pricing']['shared_template'].format(amount=f'{amount:,}')
    if script.get('answer_text') == expected + inbound_terms.quote_note(spec, [script]):
        return script


def _line(locale, count, amount):
    unit = ('guest' if count == 1 else 'guests') if locale == 'en' else '位'
    return f'{count} {unit} · {amount:,} / {count * amount:,}'


def _comparison(locale, rows, terms):
    scope, _, coverage = terms['coverage'].partition('\n')
    blocks = [INTRO[locale] + '\n' + scope,
              {'en': 'Shared tour estimates (CNY)\nPer person / total for your party',
               'zh-Hant': '併團參考價（人民幣）· 每人 / 同行合計',
               'zh-Hans': '拼团参考价（人民币）· 每人 / 同行合计'}[locale]]
    differences = []
    for _, title, rates in rows:
        lines = [title, *(_line(locale, n, rate) for n, rate in rates.items())]
        diff = ''
        if len(rates) == 2 and len(set(rates.values())) == 2:
            low, high = sorted(rates, key=rates.get)
            delta = rates[high] - rates[low]
            diff = {
                'en': f'CNY {delta:,} less per person for {low} vs {high} guests.',
                'zh-Hant': f'{low} 位同行比 {high} 位每人少付人民幣 {delta:,} 元。',
                'zh-Hans': f'{low} 位同行比 {high} 位每人少付人民币 {delta:,} 元。',
            }[locale]
        differences.append(diff)
        blocks.append('\n'.join(lines))
    if differences[0] == differences[1] and differences[0]:
        both = {'en': 'Both tours', 'zh-Hant': '兩條路線', 'zh-Hans': '两条线路'}[locale]
        blocks.append(f'{both} · {differences[0]}')
    else:
        for i, diff in enumerate(differences):
            if diff:
                blocks[i + 2] += '\n' + diff
    # Use the customer's effective rates. A ceiling can change the gap by tier.
    (_, _, nine), (_, _, eleven) = sorted(rows, key=lambda row: row[0])
    gap = {eleven[n] - nine[n] for n in nine}
    if len(gap) == 1 and (delta := gap.pop()):
        low, high = (9, 11) if delta > 0 else (11, 9)
        blocks.append({
            'en': f'The {low}-day tour costs CNY {abs(delta):,} less per person than the {high}-day tour.',
            'zh-Hant': f'{low} 日行程比 {high} 日每人少付人民幣 {abs(delta):,} 元。',
            'zh-Hans': f'{low} 日行程比 {high} 日每人少付人民币 {abs(delta):,} 元。',
        }[locale])
    if 1 in nine:
        blocks.append(terms['shared']['solo'])
    blocks.append(coverage)
    return '\n\n'.join(blocks)


def _render(bundle, markers, day):
    """Build from the two independent tariffs. Never parse or shorten a generated answer."""
    from app.reception_v3 import party_quotes

    terms = approved_terms(bundle)
    if not terms:
        return None
    market = bundle['market']
    locale = market['locale']
    if len(markers) == 2 and {m['route'] for m in markers} != ROUTES.keys():
        return None
    rows, originals = [], []
    ending = ''
    if day:
        label = {'en': 'Proposed tour start', 'zh-Hant': '參考參團日', 'zh-Hans': '参考参团日'}[locale]
        ending = f'\n{label} · {day}'
    for marker in markers:
        route = marker['route']
        options = marker.get('options') or []
        if (route not in ROUTES or marker.get('group_type') != 'shared' or marker.get('locale') != locale
                or marker.get('market') != 'au_page' or marker.get('scenario') or len(options) > 2):
            return None
        spec = bundle['routes'][route]
        ids = options or [f"price_shared_{marker.get('party_size')}"]
        scripts = [_tier(spec, key) for key in ids]
        if not all(scripts) or len(set(ids)) != len(ids):
            return None
        rates = {s['party_size_min']: s['price_cny'] for s in scripts}
        rows.append((ROUTES[route], spec['name'], rates))
        if options:
            original = party_quotes.comparison_text(spec, options)
        else:
            original = party_quotes.quote_heading(bundle, marker, scripts[0]['answer_text'])
        originals.append(original + ending)
    if len(rows) == 2:
        if rows[0][2].keys() != rows[1][2].keys() or bool(markers[0]['options']) != bool(markers[1]['options']):
            return None
        text = _comparison(locale, rows, terms)
        raw = {'pair': markers}
    else:
        # Keep the original rate template and solo-room condition. Only the
        # delivered explanation changes, never the catalog or approval hash.
        display = dict(spec, shared_notice=dict(spec['shared_notice'], formation=INTRO[locale]))
        if options:
            text = party_quotes.comparison_text(display, options, notice_first=True)
        else:
            intro = inbound_terms.quote_note(display, scripts).lstrip('\n')
            template = spec['party_pricing']['shared_template'].format(amount=f"{scripts[0]['price_cny']:,}")
            text = intro + '\n\n' + party_quotes.quote_heading(bundle, marker, template)
        raw = marker
    text += ending
    if len(text.encode('utf8')) > MAX_CARD_BYTES:
        return None
    stamp = dict(day=day, proof=_digest([market['release_version'], market['release_digest'], raw, text]))
    if len(rows) == 2:
        # The channel table has one currency header. Keep each line's unit
        # rates separate for the copied-price guard, even after a tariff change.
        stamp['rates'] = {m['route']: list(row[2].values()) for m, row in zip(markers, rows)}
    return originals, text, dict(raw, shared_card=stamp)


def present(parts, bundle, dates):
    """Replace only adjacent, complete, independently validated catalog cards."""
    indices = [i for i, part in enumerate(parts) if 'party_quote' in part]
    if len(indices) not in (1, 2) or indices[-1] - indices[0] != len(indices) - 1:
        return parts
    cards = [parts[i] for i in indices]
    metadata = [{k: v for k, v in p.items() if k not in ('content', 'party_quote')} for p in cards]
    if (not all(m == metadata[0] and m.get('quote_template') and m.get('content_type') == 'text' for m in metadata)
            or metadata[0].keys() - {'content_type', 'quote_template', 'is_trip_quote', 'post_quote_minutes'}):
        return parts
    markers = [p['party_quote'] for p in cards]
    days = {dates.get(m['route'], '') for m in markers}
    if len(days) != 1:
        return parts
    result = _render(bundle, markers, days.pop())
    if not result or result[0] != [p['content'] for p in cards]:
        return parts
    _, text, marker = result
    card = dict(metadata[0], content=text, party_quote=marker)
    return [*parts[:indices[0]], card, *parts[indices[-1] + 1:]]


def members(marker):
    """Unwrap only the internal display marker, never accept nested comparisons."""
    if not isinstance(marker, dict):
        return []
    if 'pair' in marker:
        items = marker['pair']
        if (not isinstance(items, list) or len(items) != 2 or set(marker) != {'pair', 'shared_card'}
                or any(not isinstance(m, dict) or 'pair' in m or 'shared_card' in m for m in items)):
            return []
        return items
    return [{k: v for k, v in marker.items() if k != 'shared_card'}]


def current(marker, bundle, selected, profile, now, *, content=None):
    """A single stale product invalidates the complete presentation, including common text."""
    from app.reception_v3 import party_quotes

    items = members(marker)
    stamp = marker.get('shared_card')
    if not items or not isinstance(stamp, dict) or not isinstance(stamp.get('day'), str):
        return False
    locale = items[0].get('locale')
    if not isinstance(locale, str) or locale not in INTRO or (bundle.get('market') or {}).get('id') != 'au_page':
        return False
    view = markets.localized_view(bundle, locale)
    for item in items:
        route, keys = item.get('route'), item.get('options')
        if (not isinstance(route, str) or route not in ROUTES or not isinstance(keys, list)
                or any(not isinstance(key, str) for key in keys)
                or not party_quotes.still_applicable(item, view, selected, profile, now=now)):
            return False
    result = _render(view, items, stamp['day'])
    return bool(result and result[2] == marker and (content is None or result[1] == content))
