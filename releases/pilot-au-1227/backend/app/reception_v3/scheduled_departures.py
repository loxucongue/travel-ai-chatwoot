"""Exact published departures; no inferred weekly schedule or shared discounts."""
from datetime import date


def validate(policy):
    if (not isinstance(policy.get('years'), list) or not policy['years']
            or any(type(y) is not int or not 2000 <= y <= 2100 for y in policy['years'])
            or type(policy.get('minimum_notice_days')) is not int
            or not 1 <= policy['minimum_notice_days'] <= 365
            or not isinstance(policy.get('departures'), list) or not policy['departures']):
        raise ValueError('fixed_departures_invalid')
    seen, scripts = set(), set()
    for entry in policy['departures']:
        day = date.fromisoformat(entry['date'])
        script = entry.get('script_id', '')
        if (day.year not in policy['years'] or day in seen or script in scripts
                or not script.startswith('price_')
                or any(type(entry.get(k)) is not int or entry[k] <= 0
                       for k in ('price_cny','single_supplement_cny','minimum_party_size'))
                or not isinstance(entry.get('advisory', ''), str)):
            raise ValueError('fixed_departure_invalid')
        seen.add(day)
        scripts.add(script)


def quote(route, policy, begin, finish, today, party_size, group_type):
    entries = [e for e in policy['departures'] if begin <= date.fromisoformat(e['date']) <= finish]
    if not entries:
        return {'status':'unavailable','reason_code':'date_unpublished',
                'reason':'本線在詢問範圍沒有已公布團期；不要推算每週或其他年份團期。',
                'published_departures':[e['date'] for e in policy['departures'] if date.fromisoformat(e['date']) >= today]}
    if group_type == 'private' or party_size is not None and party_size >= 7:
        return {'status':'advisor','reason_code':'group_fare_review',
                'reason':'公布金額為拼團每人價；獨立包團須顧問核對，不套拼團價或常規線多人折扣。'}
    if len(entries) > 1:
        return {'status':'ask_date','reason':'詢問範圍有多個獨立團期，請確認想選哪個月份；不自行選便宜日期。',
                'departure_examples':[e['date'] for e in entries]}
    entry = entries[0]
    if (date.fromisoformat(entry['date']) - today).days < policy['minimum_notice_days']:
        return {'status':'advisor','reason_code':'permit_notice','reason':'距實際團期不足所需辦證時間，請顧問先核對。'}
    if entry['minimum_party_size'] > 1 and (party_size is None or party_size < entry['minimum_party_size']):
        return {'status':'ask_date','reason':'這個團期需先確認報名人數達到指定門檻；人數不足請討論其他公布團期，不擅自改日期。',
                'minimum_party_size':entry['minimum_party_size'], 'party_size':party_size,
                'departure_examples':[e['date'] for e in policy['departures'] if date.fromisoformat(e['date']) > date.fromisoformat(entry['date'])][:2]}
    return {'status':'quoted','route_variant':route,'script_id':entry['script_id'],
            'departure_start':entry['date'],'departure_end':entry['date'],'departure_examples':[entry['date']],
            'price_cny':entry['price_cny'],'single_supplement_cny':entry['single_supplement_cny'],
            'advisory':entry.get('advisory',''),'reason':'已公布拼團每人價，名額仍需確認；條件提示須先向客人說明，不外推其他日期。'}


# Retain the incumbent's reviewed date and mountain-closure evidence contract
# (guard-1226, 57cb229). A tool request does not establish a customer's choice.
_MONTH_WORDS = ('', '一', '二', '三', '四', '五', '六', '七', '八', '九', '十', '十一', '十二')


def _date_text(raw):
    """Never read 4-6 人 or 13-14 公里 as a date."""
    import re
    import unicodedata
    text = re.sub(r'\s+', '', unicodedata.normalize('NFKC', raw or ''))
    return re.sub(r'\d+[-.–—~至到]\d+(?:個|个)?(?:人|位|天|日遊|公里|小時|小时|歲|岁|萬|万|元)', '', text)


def _dates(raw):
    """Explicit customer dates only."""
    import re
    text = _date_text(raw)
    token = r'(?:1[0-2]|0?[1-9]|十[一二]?|[一二三四五六七八九])'
    def month(value):
        return int(value) if value.isdigit() else _MONTH_WORDS.index(value)
    dates = set()
    for match in re.finditer(
            rf'(?<![\d十])(?:(20\d\d)[年/.-])?({token})(?:月(?:(\d{{1,2}})[號号日])?'
            rf'|(?=(?:[、或和跟至到~–—-]{token})+月)|[/.-](\d{{1,2}})(?!\d))', text):
        year, mon, day, numeric_day = match.groups()
        dates.add((int(year or 0), month(mon), int(day or numeric_day or 0)))
    for first, last in re.findall(rf'(?<![\d十])({token})月?[至到~–—-]({token})月', text):
        dates.update((0, n, 0) for n in range(month(first)+1, month(last)))
    return dates


def _risk_accepted(context, route, day):
    """A catalog advisory requires an earlier delivered warning and a later customer answer."""
    from app.reception_v3 import consultation
    import re
    # A month in a comparison or an options question is not consent. Require
    # a positive choice tied to this date, or a direct answer to its warning.
    target = (rf'(?:{day.year}[年/.-])?(?:0?{day.month}|{_MONTH_WORDS[day.month]})'
              rf'(?:月(?:0?{day.day}[號号日])?|[/.-]0?{day.day})')
    choice = (r'(?:好的?[,。!]?)?(?:我[們们]?)?(?:[還还]是|仍然?|照[樣样]|就)?'
              r'(?:(?:[確确][認认定]|[決决]定|[堅坚]持)(?:要)?(?:[選选][擇择]?)?|(?:想要?|要)?[選选][擇择]?)'
              + target + r'(?:的?(?:[團团]期?|出[發发]))?[!。~]*')
    warned = direct = confirmed = False
    for m in context.get('messages', []):
        if not consultation._visible(m) or m.get('id') in (context.get('product_title_message_ids') or []):
            continue
        text = m.get('content') or ''
        if m.get('direction') == 'outgoing' and m.get('status') in consultation.DELIVERED:
            direct = False
            if m.get('route_variant') in ('', None, route) and re.search(r'封山|山口.{0,6}[關关封][閉闭]', text):
                dates = _dates(text)
                warned = bool(dates) and all(month == day.month and year in (0, day.year) and n in (0, day.day)
                                             for year, month, n in dates)
                direct = warned and re.search(
                    r'(?:[選选][擇择]?|[確确][認认定]|接受|[還还]想|仍想)'
                    r'.{0,8}(?:[這这]個?日期|[這这][天團团]|[團团]期|風險|风险|出[發发]|參加|参加|'
                    + target + r')[嗎吗呢?？]', _date_text(text))
                confirmed = False
            elif m.get('question_topic') or re.search('[？?]', text):
                warned = False
        elif (warned or confirmed) and m.get('direction') == 'incoming':
            dates = _dates(text)
            reply = _date_text(text)
            if re.search(r'不[想要選选去行能會会確确]|取消|改[成為为]|[暫暂]不', text) or any(
                    month != day.month or year not in (0, day.year) or n not in (0, day.day) for year, month, n in dates):
                warned = confirmed = False
            elif (warned and re.fullmatch(choice, re.split(r'[,。](?=[請请麻費费團团價价])', reply, 1)[0])
                  or direct and re.fullmatch(r'(?:是的?|對的?|[確确][認认]|好[的啊]?|可以|沒問題|没问题)[!。~]*', reply)):
                confirmed = True
            direct = False
    return confirmed


def _incoming_dates(context, bundle):
    from app.reception_v3 import consultation
    public = [m for m in context.get('messages', []) if m.get('direction') == 'incoming'
              and consultation._visible(m)]
    pending = {m.get('id') for m in context.get('buffered_questions') or []}
    candidates = [m for m in public if m['id'] in pending] if pending else public[-1:]
    titles = context.get('product_title_message_ids') or []
    return {value for m in candidates if m['id'] not in titles
            and not consultation.product_title_only(m.get('content') or '', bundle['routes'])
            for value in _dates(m.get('content'))}


def fare_issue(bundle, route, offers, context):
    """Limit price delivery only. Schedule enquiries remain available."""
    policy = (bundle['routes'].get(route) or {}).get('seasonal_pricing') or {}
    if policy.get('schedule_mode') != 'fixed_dates' or not offers:
        return None
    context = context or {}
    requested = _incoming_dates(context, bundle)
    rows = {d['script_id']: d for d in policy['departures']}
    for offer in offers:
        entry = rows.get(offer.get('script_id'))
        if not entry:
            continue  # The catalogue and template checks report invalid references.
        day = date.fromisoformat(entry['date'])
        if requested and not any(m == day.month and y in (0, day.year) and n in (0, day.day)
                                 for y, m, n in requested):
            return 'different_departure', '核價日期與客人所問日期不同。只核對客人詢問的團期，不能改報其他月份。'
        if entry.get('advisory') and (route != 'tibet_ali_15d' or not _risk_accepted(context, route, day)):
            return 'advisory_pending', f"可先說明 {day.isoformat()} 團期。{entry['advisory']}本輪先不報價。"
    return None
