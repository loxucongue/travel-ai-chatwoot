"""Reference floors from the same dated quote engine used for final quotes."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from app.reception_v3.seasonal_quotes import _available_departures, departure_quote


def _eligible_dates(policy, now):
    """Skip conditional departures when presenting an unrestricted starting price."""
    today = datetime.fromisoformat(now.replace('Z', '+00:00')).astimezone(ZoneInfo('Asia/Taipei')).date()
    earliest = today + timedelta(days=policy.get('minimum_notice_days', 0))
    if policy.get('schedule_mode') == 'fixed_dates':
        for row in policy['departures']:
            if (row['date'] >= earliest.isoformat() and row['minimum_party_size'] == 1
                    and not row.get('advisory')):
                yield row['date']
        return
    for year in policy.get('years', []):
        if year < earliest.year:
            continue
        day = max(date(year, 1, 1), earliest)
        while day.year == year:
            yield day.isoformat()
            day += timedelta(days=1)


def regular_window(bundle, route, now, profile):
    """The full remaining regular schedule, independent of prior model lookups."""
    from app.reception_v3.traveler_documents import scoped_bundle
    policy = scoped_bundle(bundle, profile)['routes'][route]['seasonal_pricing']
    days = list(_eligible_dates(policy, now))
    return [min(days), max(days)] if days else []


def shared_calendar(bundle, route, now, profile):
    """Chronological published departures, independent of the lowest tariff.

    A private departure, conditional application or unreviewed date is never
    inferred from a gap. Fixed-date products have their own per-date conditions.
    """
    from app.reception_v3.traveler_documents import scoped_bundle

    spec = bundle.get('routes', {}).get(route) or {}
    policy = spec.get('seasonal_pricing') or spec.get('departure_availability')
    if (not now or bundle.get('market') or not policy or policy.get('schedule_mode') == 'fixed_dates'
            or not policy.get('years') or type(policy.get('minimum_notice_days')) is not int
            or profile.get('group_type') not in ('shared', 'undecided', None, '')):
        return None
    party = profile.get('party_size') or profile.get('party_size_min')
    private_from = (policy.get('group_pricing') or {}).get('private_from')
    if party is not None and (type(party) is not int or party < 1 or private_from and party >= private_from):
        return None
    spec = scoped_bundle(bundle, profile)['routes'][route]
    policy = spec.get('seasonal_pricing') or spec['departure_availability']
    today = datetime.fromisoformat(now.replace('Z', '+00:00')).astimezone(ZoneInfo('Asia/Taipei')).date()
    days = [date.fromisoformat(day) for day in _eligible_dates(policy, now)]
    dates = sorted(set(_available_departures(spec, days, today, party, 'shared')))
    if not dates:
        return None
    return dict(route=route, group_type='shared', dates=dates, inventory_confirmed=False,
                usage='按時間順序列出的拼團參考出發日，含指定團期。未列日期須另核。價格與人數條件另按所詢日期核價。')


def calendar_view(calendar, check, result):
    """A model-only result. Do not expand the customer window or authorize a fare."""
    if (not calendar or check.get('route') != calendar['route'] or check.get('group_type') == 'private'
            or result.get('status') not in ('unavailable', 'ask_date', 'holiday', 'advisor', 'special_options')):
        return result
    within = [d for d in calendar['dates'] if check['start'] <= d <= check['end']]
    after = next((d for d in calendar['dates'] if d > check['end']), None)
    return dict(result, shared_schedule=dict(route=calendar['route'], in_window=within,
                next_listed_after_window=after, inventory_confirmed=False,
                usage='僅供對照拼團班期，非客人改期或訂位。空白表示未查到，不能斷言停團。'))


def _quote_days(spec, now, count, group):
    """Avoid a full single-day quote and alternative search for closed days.

    Use the catalog's own availability filter as a superset, then let the
    ordinary quote engine verify every candidate. A large party may qualify
    for a private date even when initially asking about a shared departure.
    """
    policy = spec['seasonal_pricing']
    days = _eligible_dates(policy, now)
    if policy.get('schedule_mode') == 'fixed_dates':
        return days
    private_from = (policy.get('group_pricing') or {}).get('private_from')
    if private_from and count is not None and count >= private_from:
        group = 'private'
    today = datetime.fromisoformat(now.replace('Z', '+00:00')).astimezone(ZoneInfo('Asia/Taipei')).date()
    return _available_departures(spec, (date.fromisoformat(d) for d in days), today, count, group)


def reference(bundle, route, now, profile):
    spec = bundle['routes'][route]
    policy = spec.get('seasonal_pricing')
    if not policy:
        return None  # Fixed-price routes already expose their effective approved scripts.
    from app.reception_v3.traveler_documents import scoped_bundle
    bundle = scoped_bundle(bundle, profile)
    policy = bundle['routes'][route]['seasonal_pricing']
    count = profile.get('party_size') or profile.get('party_size_min')
    group = profile.get('group_type', 'undecided')
    if group == 'private' and not policy.get('group_pricing'):
        return {'status':'advisor','reason':'独团无已配置价格，不能以拼团起价代替。'}
    if group == 'private' and not count:
        return {'status':'unavailable','reason':'独团按人数核价，人数未定不能套用拼团底价。'}
    found = []
    for day in _quote_days(bundle['routes'][route], now, count, group):
        result = departure_quote(bundle, route, day, day, now, party_size=count, group_type=group)
        if result.get('status') == 'quoted':
            for item in result.get('options') or [result]:
                if type(item.get('price_cny')) is int:
                    found.append({'price_cny':item['price_cny'], 'group_type':item.get('group_type', 'shared'),
                                  'example_departure':day, 'script_id':item.get('quote_script_id') or result.get('script_id','')})
    if not found:
        return {'status':'unavailable','reason':'现行价格数据没有可用于起价的未来适用团期；不要编造价格。'}
    minimum = min(x['price_cny'] for x in found)
    # Show the earliest example for each eligible group at this floor. A
    # disconnected list of cheap dates can look like a complete timetable.
    examples = {}
    for item in sorted(found, key=lambda x: x['example_departure']):
        if item['price_cny'] == minimum:
            examples.setdefault(item['group_type'], item)
    return {'status':'reference','currency':'CNY','unit':'per_person','price_cny':minimum,
            'examples': list(examples.values()),
            'instruction':'仅用于日期未定时的参考起价，示例只说明该价格适用。团期按拼团日历或指定日期查询结果，已知日期另核价。'}
