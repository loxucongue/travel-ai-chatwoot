"""Check business departure windows without guessing dates or discount amounts."""

from datetime import date, datetime, timedelta

from zoneinfo import ZoneInfo

import re

import calendar





def seasonal_group(group, profile):

    """Use dated accommodation text; undated/cross-season trips get no room photos."""

    override = group.get('seasonal_override')

    if not override:

        return group

    window = str(profile.get('departure_window') or '')

    months = {int(m) for m in re.findall(r'(\d{1,2})\s*月', window)}

    months.update(int(m) for m in re.findall(r'(?:20\d{2}[-/.])?(\d{1,2})[-/.]\d{1,2}', window))

    for i, token in enumerate(('一','二','三','四','五','六','七','八','九','十','十一','十二'), 1):

        if re.search(r'(?<![一二三四五六七八九十])'+token+'月', window):

            months.add(i)

    if re.search(r'春[節节]|過年|过年', window):

        months.add(2)

    if re.search(r'冬[天季]|冬遊|冬游', window):

        months.update((12, 1, 2))

    if not months and not window:

        evidence = profile.get('_departure_check') or {}
        if evidence.get('origin') == 'query':
            evidence = {}

        for key in ('start', 'end'):

            try:

                months.add(date.fromisoformat(evidence[key]).month)

            except (KeyError, ValueError, TypeError):

                pass

    winter = set(override['months'])

    if months and months <= winter:

        return {**group, 'text': override['text'], 'assets': [], 'delivery_mode': 'text_only'}

    if not months or months & winter:

        return {**group, 'text': override['undated_text'], 'assets': [], 'delivery_mode': 'text_only'}

    return group





def mentions_departure_time(text):

    """Pause a running introduction while a newly supplied travel time is checked."""

    return bool(re.search(r'(?:\d{1,2}|[一二三四五六七八九十]{1,3})\s*月|\d{1,2}[/.-]\d{1,2}|春[節节]|過年|过年|冬[天季]', text))





def explicit_date_window(text):

    """Only one unambiguous, fully dated customer proposal may bypass inference."""

    matches=list(re.finditer(r'(?<!\d)(20\d{2})(?:年|[-/])(\d{1,2})(?:月(?=\d{1,2}(?:日(?![游遊])|[號号]))|[-/])(\d{1,2})(?:日|號|号)?(?!\d)',text))

    if len(matches)!=1:

        return None

    match=matches[0]

    if re.search(r'不(?:要|是|去|能)|取消|別|别',text[max(0,match.start()-10):match.start()]):

        return None

    # A second month/day without its own year is still a comparison/range.

    remaining=text[:match.start()]+text[match.end():]

    if re.search(r'\d{1,2}(?:月|[-/])\d{1,2}|(?:至|到|或|還是|还是)\s*\d{1,2}[日號号]',remaining):

        return None

    try:

        value=date(*(int(x) for x in match.groups())).isoformat()

    except ValueError:

        return None

    return {'start':value,'end':value,'customer_month':value,'year_inferred':False}





def reply_calendar_error(decision, context, checks):

    """Validate calendar claims against checked dates, not model arithmetic."""

    if decision['action']=='handoff':

        return None

    target=(decision.get('profile',{}).get('discussion_route') if decision.get('route_choice')=='recommend'

            else decision.get('route_variant') or context.get('route_variant'))

    evidence=checks.get(target) or {}

    if not evidence:

        for key in ('_offered_departure_check','_departure_check'):

            candidate=context.get('profile',{}).get(key) or {}

            if candidate.get('route')==target:

                evidence = candidate
                break

    text='\n'.join(m['text'] for m in decision['messages'])

    year=str(evidence.get('start',''))[:4]

    pattern=r'(?:(20\d{2})(?:年|[-/]))?(\d{1,2})(?:月|[/.-])(\d{1,2})日?\s*(?:是|剛好是|刚好是|正好是|為|为|剛好|刚好)?\s*[（(]?(?:星期|週|周)([一二三四五六日天])'

    for match in re.finditer(pattern,text):

        stated_year=match[1] or year

        if not stated_year.isdigit() or len(stated_year)!=4:

            continue

        try:

            day=date(int(stated_year),int(match[2]),int(match[3]))

        except ValueError:

            return '回覆日期不存在，請按客人原話核對，不發送無效日期。'

        weekday='一二三四五六日'[day.weekday()]

        if match[4].replace('天','日')!=weekday:

            return f'日曆校驗：{day.isoformat()}是週{weekday}，不是週{match[4]}。更正或省略星期，不改客人的日期。'

    policy=context['skills']['routes'].get(target,{}).get('departure_availability') or {}

    try:

        start,end=date.fromisoformat(evidence['start']),date.fromisoformat(evidence['end'])

    except (KeyError,ValueError,TypeError):

        return None

    if start == end:

        # Resolve a date pronoun using the verified inquiry, not an intervening

        # advertised range's endpoint.

        weekdays = re.findall(r'(?:這天|这天|當天|当天|該日|该日|那天)\s*(?:是|為|为|剛好是|刚好是|正好是)\s*(?:星期|週|周)([一二三四五六日天])', text)

        expected = '一二三四五六日'[start.weekday()]

        if any(day.replace('天','日') != expected for day in weekdays):

            return f'日曆校驗：所詢日期{start.isoformat()}是週{expected}。更正或省略「這天」的星期，不改客人的日期。'

    if (start!=end and policy.get('ranges') and

            (not _in_ranges(start,policy['ranges']) or not _in_ranges(end,policy['ranges'])) and

            re.search(r'(?:時間|时间|日期).{0,10}(?:對得上|对得上|吻合|符合|合適|合适|沒問題|没问题|剛好在|刚好在)',text)):

        return '客人只給月份/區間，尚未確認具體出發日；該區間不全在公布團期內。只說明可出發日期，不能說客人時間已對上或已符合。'

    return None





def month_answer_window(text, now, known_window=''):

    """Resolve short affirmative month answers; questions/negatives/ranges stay with the model."""

    match = re.fullmatch(r'\s*(?:希望|想要|想|預計|预计)?\s*(?:(20\d{2})年|(?P<relative>明年|今年))?\s*(?P<month>1[0-2]|0?[1-9]|十一|十二|[一二三四五六七八九十])\s*月(?:份)?[。！!～~\s]*', text)

    if not match:

        return None

    token = match['month']

    month = int(token) if token.isdigit() else ['一','二','三','四','五','六','七','八','九','十','十一','十二'].index(token)+1

    today = datetime.fromisoformat(now.replace('Z', '+00:00')).astimezone(ZoneInfo('Asia/Taipei')).date()

    year = int(match[1]) if match[1] else today.year + (match['relative'] == '明年' or (not match['relative'] and month < today.month))

    # Preserve a previously stated year. Do not treat a tool's inferred year

    # as customer confirmation, or pick a year from a multi-year comparison.

    known_years = set(re.findall(r'(20\d{2})(?=年|[-/]\d{1,2})', str(known_window or '')))

    if (not match[1] and not match['relative'] and not known_years

            and re.search(r'今年|明年|後年|后年', str(known_window or ''))):

        # Relative history needs its original message time; the raw slot does

        # not carry that anchor. Let the full conversation resolve it instead

        # of contradicting it with this turn's default next-future month.

        return None

    if not match[1] and not match['relative'] and known_years:

        if len(known_years) != 1:

            return None

        year = int(next(iter(known_years)))

    begin = date(year, month, 1)

    finish = date(year, month, calendar.monthrange(year, month)[1])

    # A month-only answer includes the remaining days of this month. Do not

    # call it a past-year mistake just because the first day has passed.

    # A wholly past, explicitly stated month stays past and needs clarification.

    if begin < today <= finish:

        begin = today

    return {'start': begin.isoformat(), 'end': finish.isoformat(),

            'customer_month': (f'{year}年{month}月' if known_years and not match[1] and not match['relative'] else text.strip()),

            'year_inferred': not bool(match[1] or match['relative'] or known_years)}





def validate_availability(policy):

    if (not isinstance(policy, dict) or not policy.get('years') or not policy.get('ranges')

            or not policy.get('weekdays')):

        raise ValueError('departure_availability_invalid')

    if any(type(y) is not int or not 2000 <= y <= 2100 for y in policy['years']):

        raise ValueError('departure_availability_year_invalid')

    if any(type(w) is not int or not 0 <= w <= 6 for w in policy['weekdays']):

        raise ValueError('departure_availability_weekday_invalid')

    if type(policy.get('minimum_notice_days')) is not int or not 1 <= policy['minimum_notice_days'] <= 365:

        raise ValueError('departure_availability_notice_invalid')

    _validate_private_departure(policy)

    _validate_departure_overrides(policy)

    for pair in policy['ranges']:

        if not isinstance(pair, list) or len(pair) != 2:

            raise ValueError('departure_availability_range_invalid')

        begin, end = [date.fromisoformat('2028-' + x) for x in pair]

        if begin > end:

            raise ValueError('departure_availability_range_order')





def _in_ranges(day, ranges):

    return any(lo <= day.strftime('%m-%d') <= hi for lo, hi in ranges)





def _validate_departure_overrides(policy):

    for begin, end in policy.get('operating_periods', []):

        if date.fromisoformat(begin) > date.fromisoformat(end):

            raise ValueError('operating_period_order')

    seen = set()

    for item in policy.get('special_departures', []):

        day = date.fromisoformat(item['date'])

        if (day.isoformat() in seen or day.year not in policy['years']

                or type(item.get('price_cny')) is not int or item['price_cny'] <= 0

                or not str(item.get('script_id', '')).startswith('price_')

                or not item.get('source_ref') or item.get('group_type') != 'shared'):

            raise ValueError('special_departure_invalid')

        seen.add(day.isoformat())





def _within_operating_period(day, policy):

    periods = policy.get('operating_periods')

    return not periods or any(lo <= day.isoformat() <= hi for lo, hi in periods)





def _special_departure(policy, day):

    return next((item for item in policy.get('special_departures', []) if item['date'] == day.isoformat()), None)





def _validate_private_departure(policy):

    minimum = policy.get('private_departure_min_party_size')

    if minimum is not None and (type(minimum) is not int or minimum < 1):

        raise ValueError('private_departure_min_party_size_invalid')





def _can_choose_date(policy, party_size, group_type):

    minimum = policy.get('private_departure_min_party_size')

    return (type(minimum) is int and type(party_size) is int and party_size >= minimum

            and group_type != 'shared')





def _non_scheduled_result(spec, days, today, party_size, group_type):

    policy = spec.get('seasonal_pricing') or spec.get('departure_availability')

    if (policy.get('private_departure_min_party_size') == 4 and type(party_size) is int
            and party_size >= 4 and (group_type == 'shared' or party_size == 4 and group_type == 'undecided')):
        return {'status':'shared_departure_request','departure_examples':[d.isoformat() for d in days[:3]],
                'minimum_party_size':4,'group_type':'shared',
                'reason':'4位起可在本产品可安排区间内协助申请自选开新拼团，不等于独立包团；实际车辆名额与费用仍须核对。',
                'guidance':'先承接日期与人数，不能要求必须改到定班日，不将group_type改成private；此结果不授权套固定拼团日期的价格。可自然邀请联系方式由顾问进一步核对。'}

    if _can_choose_date(policy, party_size, group_type):

        return {'status': 'private_departure', 'departure_examples': [d.isoformat() for d in days[:3]],

                'minimum_party_size': policy['private_departure_min_party_size'],

                'reason': '已達獨團自選日期的人數門檻，可選所詢日期，不受拼團每週定班限制；不是名額或訂位確認。',

                'guidance': '此結果是日期可用性依據，不是每輪都要重述獨團條件的話術。首次被問能否自選日期時才說明；'

                            '已解釋過而本輪只補月份、原因或收尾，不再複述人數門檻與自選日期。客人明確重問可針對問題再說明。'

                            '尚未選獨團且有必要時可確認意願，不要求改到定班日、不索取聯絡方式。'

                            '未問價不報價；若問這個自選日期的實際獨團總報價，靜默交接核對，不能直接套拼團模板。'

                            '4位獨團每人加400元的已知條件仍可單獨回答；優惠叠加與其他未確認費用不猜。'}

    if policy.get('private_departure_min_party_size') and party_size is None and group_type != 'shared':

        return {'status': 'ask_date', 'reason_code': 'party_size_required',

                'reason': '所問日期不是拼團定班日，但人數未知；先問預計幾位。4位起可獨團自選日期，不能先要求改到定班日。'}

    suggestions = _available_departures(spec, [days[0]+timedelta(days=i) for i in range(1, 8)], today)

    return {'status': 'ask_date', 'reason': '所問日期不是拼團定班日；不足4位或明確選拼團，需按本線定班日期安排。',

            'scheduled_weekdays': policy.get('weekdays', [policy.get('weekday')]),

            'suggested_departures': suggestions[:3]}





def _available_departures(spec, days, today, party_size=None, group_type='undecided'):

    policy = spec.get('seasonal_pricing') or spec.get('departure_availability')

    if not policy:

        return []  # Missing availability is not evidence of a saleable product.

    if policy.get('schedule_mode') == 'fixed_dates':

        if group_type == 'private' or party_size is not None and party_size >= 7:

            return []

        return [entry['date'] for entry in policy['departures']

                if date.fromisoformat(entry['date']) in days

                and (date.fromisoformat(entry['date'])-today).days >= policy['minimum_notice_days']

                and (entry['minimum_party_size'] == 1

                     or party_size is not None and party_size >= entry['minimum_party_size'])]

    result = []

    for day in days:

        if day.year not in policy['years'] or (day-today).days < policy['minimum_notice_days']:

            continue

        if not _within_operating_period(day, policy):

            continue

        if _special_departure(policy, day) and group_type != 'private' and (party_size is None or party_size <= 6):

            result.append(day.isoformat())

            continue

        if day.month in policy.get('advisor_months', []) + policy.get('review_months', []):

            continue

        if _in_ranges(day, policy.get('holiday_ranges', []) + policy.get('unavailable_ranges', [])):

            continue

        if spec.get('seasonal_pricing'):

            allowed = ((day.weekday() == policy['weekday'] or _can_choose_date(policy, party_size, group_type)) and

                       sum(_in_ranges(day, b['ranges']) for b in policy['bands']) == 1)

        else:

            allowed = (day.weekday() in policy['weekdays'] or _can_choose_date(policy, party_size, group_type)) and _in_ranges(day, policy['ranges'])

        if allowed:

            result.append(day.isoformat())

    return result





def _unavailable_result(bundle, route, days, today, reason, code, party_size=None, group_type='undecided'):

    alternatives = []

    for key, spec in bundle['routes'].items():

        if key == route:

            continue

        departures = _available_departures(spec, days, today, party_size, group_type)

        if departures:

            alternatives.append({'route_variant': key, 'name': spec.get('name', key),

                                 'departure_examples': departures[:3]})

    result = {'status': 'unavailable', 'reason_code': code, 'reason': reason,

            'alternatives': alternatives,

            'next_action': 'offer_alternatives' if alternatives else 'offer_reopening_notification',

            'guidance': '只推薦返回且符合客人天數/景點偏好的線路，日期例子不是庫存保證；先問意願，不自動改線。'

                        '沒有合適選擇時，可在客人主動詢問的本輪輕邀一種聯絡方式，方便開放後由我們聯絡。'

                        '已留資、拒絕留資、上一邀請未回或留資關閉時不重複索取；不在沉默事件索取。'

                        '僅邀請時reply，真正留資或要求真人才靜默handoff，內部登記開放通知意願。'

                        '不保證尚未公布的開放日期，不聲稱已登記或會自動通知。'}

    recommendation = (bundle['routes'][route].get('seasonal_pricing') or {}).get('winter_recommendation')

    if (recommendation and 'tibet_winter_8d' not in bundle['routes']
            and not alternatives and all(d.month in recommendation['months'] for d in days)):

        # Approved advice is distinct from a bookable route with dates/prices.

        # This also covers Dec -> Feb spanning an unpublished calendar year.

        result.update(next_action='offer_winter_recommendation', winter_recommendation=recommendation,

                      guidance='先說明冬季絨布旅館關閉、改住山下珠峰小鎮，推薦季節限定冰川行程並詢問興趣。'

                               '不能只說等下次開放或立即索取QR Code；不自動換線、不套常規線照片或報價。'

                               '客人要完整冬遊資料、團期或費用時靜默交接，內部註明冬遊需求。')

    return result





def validate_pricing(policy):

    group = policy.get('group_pricing') if isinstance(policy, dict) else None

    if group is not None:

        if (not isinstance(group, dict) or not group.get('source_ref')

                or type(group.get('private_from')) is not int or group['private_from'] < 1):

            raise ValueError('seasonal_group_pricing_invalid')

        for key in ('discounts_per_person', 'private_supplements_per_person'):

            rates = group.get(key)

            if not isinstance(rates, dict) or not rates or any(

                    not isinstance(n, str) or not n.isdigit() or int(n) < 1 or type(v) is not int or v < 0

                    for n, v in rates.items()):

                raise ValueError('seasonal_group_pricing_rates_invalid')

        exceptions = group.get('no_additional_early_booking', [])

        if not isinstance(exceptions, list) or any(

                not isinstance(rule, dict) or any(type(rule.get(k)) is not int or rule[k] <= 0

                    for k in ('base_price_cny', 'party_size')) for rule in exceptions):

            raise ValueError('seasonal_early_booking_exceptions_invalid')

    if isinstance(policy, dict) and policy.get('schedule_mode') == 'fixed_dates':

        from app.reception_v3.scheduled_departures import validate

        return validate(policy)

    if not isinstance(policy, dict) or not policy.get('years') or not policy.get('bands'):

        raise ValueError('seasonal_pricing_invalid')

    if any(type(y) is not int or not 2000 <= y <= 2100 for y in policy['years']):

        raise ValueError('seasonal_pricing_year_invalid')

    if type(policy.get('minimum_notice_days')) is not int or not 1 <= policy['minimum_notice_days'] <= 365:

        raise ValueError('seasonal_pricing_notice_invalid')

    _validate_private_departure(policy)

    _validate_departure_overrides(policy)

    if type(policy.get('weekday')) is not int or not 0 <= policy['weekday'] <= 6:

        raise ValueError('seasonal_pricing_weekday_invalid')

    if not isinstance(policy.get('advisor_months', []), list) or any(type(m) is not int or not 1 <= m <= 12 for m in policy.get('advisor_months', [])):

        raise ValueError('seasonal_pricing_month_invalid')

    if (not isinstance(policy.get('review_months', []), list)

            or any(type(m) is not int or not 1 <= m <= 12 for m in policy.get('review_months', []))

            or (policy.get('review_months') and not str(policy.get('review_reason') or '').strip())):

        raise ValueError('seasonal_pricing_review_invalid')

    groups = [policy.get('holiday_ranges', []), policy.get('unavailable_ranges', [])]

    recommendation = policy.get('winter_recommendation')

    if recommendation is not None and (not isinstance(recommendation, dict)

            or recommendation.get('months') != [12, 1, 2]

            or any(not isinstance(recommendation.get(k), str) or not recommendation[k].strip()

                   for k in ('name', 'explanation', 'source_ref'))):

        raise ValueError('seasonal_pricing_winter_recommendation_invalid')

    ids = set()

    for band in policy['bands']:

        if not isinstance(band.get('script_id'), str) or not band['script_id'].startswith('price_') or band['script_id'] in ids:

            raise ValueError('seasonal_pricing_script_invalid')

        ids.add(band['script_id'])

        if any(type(band.get(k)) is not int or band[k] <= 0 for k in ('price_cny', 'single_supplement_cny')):

            raise ValueError('seasonal_pricing_amount_invalid')

        if group and any(v >= band['price_cny'] for v in group['discounts_per_person'].values()):

            raise ValueError('seasonal_group_discount_exceeds_price')

        groups.append(band['ranges'])

    for ranges in groups:

        if not isinstance(ranges, list):
            raise ValueError('seasonal_pricing_range_invalid')

        for pair in ranges:

            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError('seasonal_pricing_range_invalid')

            begin, end = [date.fromisoformat('2028-' + x) for x in pair]

            if begin > end:
                raise ValueError('seasonal_pricing_range_order')





def _partial_window_result(spec, days, today, party_size, group_type):
    departures = _available_departures(spec, days, today, party_size, group_type)
    return {'status': 'ask_date', 'reason_code': 'partial_window',
            'requested_start': days[0].isoformat(), 'requested_end': days[-1].isoformat(),
            'availability_checked': True, 'departure_examples': departures[:3],
            'has_available_departures': bool(departures),
            'reason': ('所問範圍只有部分日期不適用，不能概括成整月或整段沒有團。'
                       'departure_examples是範圍內核驗過的可出發日，不代表剩餘名額。'
                       '先簡短說明適用日期；可推薦桃花，但不能以原線整月不開團作理由。'
                       '沒有列出可出發日也不等於整月停團，需確認具體日期。'
                       '尚未核定本次價格，不借用其他日期或其他線路報價。')}


def _reference_dates(spec, days, today, party_size, group_type):
    """The reviewed fare dates only cover part of the advertised season."""
    start, end = map(date.fromisoformat, spec['reference_season'])
    if days[-1] < start or days[0] > end:
        return dict(status='unavailable', reason_code='outside_reference_season', inventory_confirmed=False,
                    reason='所询日期不在本版桃花出发季内，不能沿用本季团价。可按当季景点比较其他已选入的线路。')
    # reference_calendar projects only the published starts. The first of a
    # requested month need not be one of them, nor its last day the last start.
    policy = spec['departure_availability']
    notice = policy['minimum_notice_days']
    listed = [d for d in days if start <= d <= end and d.year in policy['years']
              and _in_ranges(d, policy['ranges'])]
    if listed and (listed[-1] - today).days < notice:
        return dict(status='advisor', reason_code='minimum_notice', minimum_notice_days=notice,
                    inventory_confirmed=False, reason=f'所询范围内的已列出发日均不足{notice}天，需另核能否安排。')
    dates = _available_departures(spec, listed, today, party_size, group_type)
    if not dates:
        # An alternative is a comparison, never a change to the customer's date.
        later = [days[-1] + timedelta(days=i) for i in range(1, (end - days[-1]).days + 1)]
        next_dates = _available_departures(spec, later, today, party_size, group_type)
        return dict(status='check_required', reason_code='unlisted_reference_date', inventory_confirmed=False,
                    suggested_departures=next_dates[:2],
                    reason='所询时段与桃花季有交集，价表未列对应日期，团期和费用待核。'
                           '如可调整，可比较后续已列日，另按新日期核价和名额。')
    if len(days) > 1:
        return dict(status='ask_date', reason_code='partial_window', inventory_confirmed=False,
                    requested_start=days[0].isoformat(), requested_end=days[-1].isoformat(),
                    availability_checked=True, has_available_departures=True, departure_examples=dates[:3],
                    minimum_notice_days=notice,
                    reason=f'所举出发日已列入华语价表且符合提前{notice}天要求。先核具体出发日，不能按整段报价，名额另核。')
    # A calendar match can be used for comparisons even when this party has
    # no automatic price. Do not infer a booking or force another group type.
    from app.reception_v3.inbound_terms import reference_party
    result = dict(status='not_seasonal', availability_checked=True, inventory_confirmed=False,
                  departure_examples=dates[:3], reason='所询日期在华语参考价表内，按报名人数和团型核价。成团、名额和办件另核。')
    if party := reference_party(spec, party_size, group_type):
        result['party_terms'] = party
        if not party['reference_scripts']:
            result['reason'] = '日期在表内，所询人数或团型无对应价档，费用另核。可继续介绍或讨论替代安排。'
    return result


def _calendar_day(bundle, now):
    zone = (bundle.get('market') or {}).get('timezone') or 'Asia/Taipei'
    return datetime.fromisoformat(now.replace('Z', '+00:00')).astimezone(ZoneInfo(zone)).date()


def remaining_reference(bundle, route, profile, now):
    """A regular reference needs at least one published day still meeting the notice period."""
    from app.reception_v3.traveler_documents import scoped_bundle

    spec = scoped_bundle(bundle, profile, party_size=profile.get('party_size'))['routes'][route]
    policy = spec['departure_availability']
    today = _calendar_day(bundle, now)
    earliest = today + timedelta(days=policy['minimum_notice_days'])
    for year in policy['years']:
        first = max(date(year, 1, 1), earliest)
        last = date(year, 12, 31)
        days = (first + timedelta(days=i) for i in range((last - first).days + 1))
        regular = (day for day in days if not _special_departure(policy, day))
        if _available_departures(spec, regular, today):
            return None
    return dict(status='unavailable', reason_code='no_reference_departure',
                minimum_notice_days=policy['minimum_notice_days'],
                reason='目前沒有符合提前期的已公布常規團期，沒有可用的參考團費。')


def departure_quote(bundle, route, start, end, now, *, party_size=None, group_type='undecided', traveler_profile=None):
    from app.reception_v3.traveler_documents import scoped_bundle, status, is_tibet
    result = _departure_quote(scoped_bundle(bundle, traveler_profile, party_size=party_size), route, start, end, now,
                              party_size=party_size, group_type=group_type)
    if is_tibet(route, bundle.get('routes', {}).get(route, {})):
        state = status(traveler_profile, party_size=party_size)
        result['traveler_permit_status'] = state
        if state == 'unknown' and result.get('status') == 'advisor' and result.get('reason_code') == 'permit_notice':
            result = {**result, 'status': 'ask_document', 'reason': '先確認旅客身份及本次使用證件，再核對辦證期限；不能先認定需要入藏函。'}
        if state == 'exempt':
            result['permit_note'] = '已確認港澳普通回鄉證旅客無需入藏函；不代表同行者也適用或名額、提前抵達已獲確認。'
    return result


def nonholiday_quote(bundle, scope, now, profile):
    """Recheck one contiguous remainder of an already validated holiday query."""
    route = scope['route']
    spec = bundle['routes'][route]
    policy = spec.get('seasonal_pricing') or {}
    holidays = policy.get('holiday_ranges')
    if not holidays or policy.get('schedule_mode') == 'fixed_dates':
        return None
    large = spec.get('large_party') or {}
    if not policy.get('group_pricing') and (scope['group_type'] == 'private'
            or large.get('enabled') and (scope['party_size'] or 0) >= large['minimum']):
        return None
    begin, end = date.fromisoformat(scope['start']), date.fromisoformat(scope['end'])
    days = (begin + timedelta(days=i) for i in range((end - begin).days + 1))
    regular = [day for day in days if not _in_ranges(day, holidays)]
    # Never choose between two periods, or skip an intervening excluded day.
    if not regular or (regular[-1] - regular[0]).days + 1 != len(regular):
        return None
    start, stop = regular[0].isoformat(), regular[-1].isoformat()
    result = departure_quote(bundle, route, start, stop, now, party_size=scope['party_size'],
                             group_type=scope['group_type'], traveler_profile=profile)
    if result['status'] == 'quoted' and not result.get('special_departure'):
        return dict(result, checked_scope=dict(scope, start=start, end=stop))
    return None


def _departure_quote(bundle, route, start, end, now, *, party_size=None, group_type='undecided'):

    if party_size is not None and (type(party_size) is not int or party_size < 1):

        raise ValueError('party_size_invalid')

    if group_type not in ('undecided', 'shared', 'private'):

        raise ValueError('group_type_invalid')

    spec = bundle.get('routes', {}).get(route, {})

    seasonal = spec.get('seasonal_pricing')

    policy = seasonal or spec.get('departure_availability')

    if not policy:

        return {'status':'not_seasonal', 'reason':'請使用該線路當前報價資料'}

    group_policy = policy.get('group_pricing')

    if group_policy and party_size is not None and party_size >= group_policy['private_from']:

        group_type = 'private'

    try:

        begin, finish = date.fromisoformat(start), date.fromisoformat(end or start)

        today = _calendar_day(bundle, now)

    except (ValueError, TypeError):

        return {'status':'ask_date', 'reason':'需要客人已表達的出發日期或日期範圍，不能猜日期'}

    if finish < begin or (finish-begin).days > 366:

        return {'status':'ask_date', 'reason':'日期範圍不完整或過長'}

    if begin < today:

        return {'status':'ask_date', 'reason':'出發日期已過，先確認年份'}

    if policy.get('schedule_mode') == 'fixed_dates':

        from app.reception_v3.scheduled_departures import quote

        return quote(route, policy, begin, finish, today, party_size, group_type)

    days = [begin + timedelta(days=i) for i in range((finish-begin).days+1)]

    if not seasonal and spec.get('reference_season') and spec.get('rate_service') == 'chinese_guide':
        return _reference_dates(spec, days, today, party_size, group_type)

    if (begin-today).days < policy['minimum_notice_days']:
        notice = policy['minimum_notice_days']
        if notice != 30:
            return {'status': 'advisor', 'reason_code': 'minimum_notice', 'minimum_notice_days': notice,
                    'reason': f'距出發不足本線要求的{notice}天，需先核對能否安排。'}
        return {'status':'advisor', 'reason_code':'permit_notice', 'reason':'不足30天辦理入藏函，需先由顧問確認'}

    if any(y not in policy['years'] for y in range(begin.year, finish.year+1)):

        return _unavailable_result(bundle, route, days, today, '這個年份的本線團期尚未公布，不代表公司沒有其他產品。', 'year_unpublished', party_size, group_type)

    if not any(_within_operating_period(d, policy) for d in days):

        return _unavailable_result(bundle, route, days, today, '本線在這個日期沒有已公布團期。', 'season_closed', party_size, group_type)

    if not all(_within_operating_period(d, policy) for d in days):

        return _partial_window_result(spec, days, today, party_size, group_type)

    specials = [item for item in policy.get('special_departures', []) if begin.isoformat() <= item['date'] <= finish.isoformat()]

    if specials:

        if party_size is not None and party_size >= 7 or group_type == 'private':

            return {'status': 'advisor', 'reason_code': 'group_fare_review',
                    'reason': '已公布特別團期為拼團價；獨團或7位以上需另行確認，不套特價或疊加常規加價。'}

        if begin == finish:

            special = specials[0]

            return {'status': 'quoted', 'route_variant': route, 'script_id': special['script_id'],

                    'departure_start': begin.isoformat(), 'departure_end': finish.isoformat(),

                    'departure_examples': [begin.isoformat()], 'price_cny': special['price_cny'],

                    'special_departure': True, 'group_type': 'shared',

                    'reason': '已確認指定日期的特別拼團價，優先於常規星期、冬季及長假規則；不代表剩餘名額，不外推其他日期或房差。'}

        return {'status': 'special_options', 'route_variant': route,

                'departures': [{'date': item['date'], 'price_cny': item['price_cny']} for item in specials],

                'reason': '此範圍含指定日期特價，先推薦適合的出發日；完整報價需核對該單日，不能把特價當整月或一般團期價。'}

    def overlaps(ranges):

        return any(_in_ranges(d, ranges) for d in days)

    if not seasonal:

        departures = _available_departures(spec, days, today)

        if not departures and not overlaps(policy['ranges']):

            return _unavailable_result(bundle, route, days, today, '本線是季節性行程，您詢問的時段目前沒有開放團期。', 'season_closed', party_size, group_type)

        if not departures:

            eligible_days = [d for d in days if _in_ranges(d, policy['ranges'])]

            return _non_scheduled_result(spec, eligible_days, today, party_size, group_type)

        return {'status': 'not_seasonal', 'availability_checked': True,

                'departure_examples': departures[:3], 'reason': '可介紹這些已公布團期，名額仍需確認；問價時使用本線現行模板。'}

    if all(_in_ranges(d, policy.get('unavailable_ranges', [])) for d in days):

        return _unavailable_result(bundle, route, days, today, '本線是季節性行程，您詢問的時段目前沒有開放團期。', 'season_closed', party_size, group_type)

    if overlaps(policy.get('holiday_ranges', [])):

        return {'status':'holiday', 'reason':'與長假日期重疊，不報普通價；先問是否有彈性，確定只能此時則靜默轉人工'}

    if any(d.month in policy.get('advisor_months', []) for d in days):

        if 'tibet_winter_8d' in bundle['routes']:
            return _unavailable_result(bundle, route, days, today,
                '本線這段時間沒有一般拼團班期。冬遊是不同產品，日期、行程及價格分開核對。',
                'season_closed', party_size, group_type)
        return _unavailable_result(bundle, route, days, today, '冬季需另用冬遊產品，當前可自動介紹的目錄尚未開放冬遊；不能用常規線代替。', 'winter_catalog_unavailable', party_size, group_type)

    if any(d.month in policy.get('review_months', []) for d in days):

        return {'status':'advisor', 'reason_code':'business_confirmation_required',

                'reason':policy['review_reason']}

    if overlaps(policy.get('unavailable_ranges', [])):

        return _partial_window_result(spec, days, today, party_size, group_type)

    matches = [b for b in policy['bands'] if all(any(lo <= d.strftime('%m-%d') <= hi for lo,hi in b['ranges']) for d in days)]

    if len(matches) != 1:

        return {'status':'ask_date', 'reason':'日期跨季或缺價，先縮小出發範圍，不能自行選最低價'}

    private_dates = (group_policy and group_type == 'private'

                     and _can_choose_date(policy, party_size, group_type))

    departures = [d for d in days if private_dates or d.weekday() == policy['weekday']]

    if not departures:

        return _non_scheduled_result(spec, days, today, party_size, group_type)

    band = matches[0]

    result = {'status':'quoted', 'route_variant':route, 'script_id':band['script_id'],

            'departure_start':begin.isoformat(), 'departure_end':finish.isoformat(),

            'departure_examples':[d.isoformat() for d in departures[:3]], 'price_cny':band['price_cny'],

            'single_supplement_cny':band['single_supplement_cny']}

    if group_policy:

        return group_quote(result, group_policy, party_size, group_type)

    return result





def group_quote(result, policy, count, group):

    """Compute configured seasonal group prices before generation, never rewrite replies."""

    base = result['price_cny']

    result = {**result, 'script_id': '', 'base_price_cny': base, 'currency': 'CNY',

              'party_size': count, 'source_ref': policy['source_ref'],

              'tax_status': 'not_specified',

              'early_booking_discount_cny': 0,

              'early_booking_status': 'requires_confirmation',

              'early_booking_note': '0僅表示本次未計入早鳥，不代表不適用；能否另減須確認基礎價是否已包含及當期活動條件。',

              'usage': '按本次options的quote_script_id引用短報價，單方案script_id、多方案quote_options，日期條件另用text，不引用未扣優惠的季節模板；'

                       '金額已含多人優惠，不再扣一次，不稱原價。稅費口徑未提供，不能自行標為含稅或另加稅。加價為0不描述為另有加價。人數或日期變更須重新核價。'

                       '未確認早鳥不能先扣，也不能說公司沒有或不適用；客人問時說需核對能否再享優惠。六人獨團說明完全不拼其他人、可另選出發日期，'

                       '新日期仍需重新核價並確認名額及辦證時間。'}

    if any(rule['base_price_cny'] == base and rule['party_size'] == count

           for rule in policy.get('no_additional_early_booking', [])):

        result.update(early_booking_status='no_additional_discount',

                      early_booking_note='此檔位與人數已確認最終優惠價，不再額外扣早鳥。')

        result['usage'] += ' 本次early_booking_status已確認不再額外扣早鳥，按最終價回答，不再說需確認早鳥。'

    if count is None:

        result.update(price_kind='reference', reason='這是季節參考價，尚未按人數及團型核價。')

        return result

    discount = policy['discounts_per_person'].get(str(count))

    supplement = policy['private_supplements_per_person'].get(str(count))

    if discount is None or (group == 'private' and supplement is None):

        result.pop('price_cny')

        result.update(status='advisor', reason_code='group_fare_review', group_type=group,

                      reason='獨團安排可以承接；本人數的完整費用尚未配置，請顧問核價，不用季節基準價冒充最終價。')

        return result

    kinds = ['shared', 'private'] if group == 'undecided' and supplement is not None else [

        'shared' if group == 'undecided' else group]

    options = []

    for kind in kinds:

        extra = supplement if kind == 'private' else 0

        amount = base + extra - discount

        if amount <= 0:

            raise ValueError('seasonal_group_price_nonpositive')

        options.append({'quote_script_id': f'price_group_{base}_{kind}_{count}', 'group_type': kind, 'party_size': count, 'base_price_cny': base,

                        'tax_status': 'not_specified',

                        'private_supplement_per_person_cny': extra,

                        'discount_per_person_cny': discount, 'price_cny': amount,

                        'total_price_cny': amount * count,

                        'exclusive_group': kind == 'private',

                        'can_choose_departure_date': kind == 'private'})

    result['options'] = options

    if len(options) == 1:

        result.update(options[0], price_kind='final')

    else:

        result.pop('price_cny')

        result.update(price_kind='comparison', reason='直接列出拼團與獨團兩種最終每人價，不必先追問團型。')

    return result





def prepared_group_quotes(context):

    """Price normalized model date fields before reply generation, without parsing customer prose."""

    route = context.get('route_variant')

    spec = context['skills']['routes'].get(route, {})

    policy = spec.get('seasonal_pricing') or {}

    group = policy.get('group_pricing')

    if not group:

        return None

    travel = (context.get('route_understanding') or {}).get('travel_time') or {}

    prior = context.get('profile', {}).get('_departure_check') or {}

    date_source = 'current_understanding'

    if not travel.get('start') and prior.get('route') == route and prior.get('origin') != 'query':

        travel = prior

        date_source = 'latest_checked_window'

    def normalized(value, finish=False):

        if len(value) == 7:

            first = date.fromisoformat(value + '-01')

            return first.replace(day=calendar.monthrange(first.year, first.month)[1]) if finish else first

        return date.fromisoformat(value)

    try:

        begin = normalized(travel.get('start', ''))

        end = normalized(travel.get('end') or travel.get('start', ''), True)

    except (ValueError, TypeError):

        return None

    if end < begin or (end - begin).days > 366:

        return None

    boundaries = {begin, end + timedelta(days=1)}

    ranges = [pair for band in policy['bands'] for pair in band['ranges']]

    ranges += policy.get('holiday_ranges', []) + policy.get('unavailable_ranges', [])

    for year in range(begin.year, end.year + 1):

        for month in range(1, 13):

            boundaries.add(date(year, month, 1))

        for lo, hi in ranges:

            boundaries.update((date.fromisoformat(f'{year}-{lo}'),

                               date.fromisoformat(f'{year}-{hi}') + timedelta(days=1)))

    boundaries = sorted(d for d in boundaries if begin <= d <= end + timedelta(days=1))

    requested_group = travel.get('group_type', 'undecided')

    if requested_group not in ('shared', 'private'):

        requested_group = 'undecided'

    requested_counts = (context.get('route_understanding') or {}).get('travel_time', {}).get('quote_party_sizes', [])

    counts = list(dict.fromkeys(n for n in requested_counts if type(n) is int and n > 0))

    if not counts:

        counts = [int(n) for n in group['discounts_per_person']]

    periods = []

    for lo, stop in zip(boundaries, boundaries[1:]):

        hi = stop - timedelta(days=1)

        options = []

        checks = []

        unquoted = []

        for count in counts:

            check = departure_quote(context['skills'], route, lo.isoformat(), hi.isoformat(),

                                    context['now'], party_size=int(count), group_type=requested_group, traveler_profile=context.get('profile'))

            checks.append(check)

            if check['status'] == 'quoted':

                options.extend(check.get('options', []))

            else:

                unquoted.append({'party_size': int(count), 'group_type': requested_group,

                                 'status': check['status'], 'reason': check.get('reason', '')})

        periods.append({'start': lo.isoformat(), 'end': hi.isoformat(), 'options': options, 'unquoted': unquoted,

                        'early_booking': [{'party_size': c.get('party_size'),

                                          'status': c.get('early_booking_status'),

                                          'note': c.get('early_booking_note')} for c in checks if c.get('early_booking_status')],

                        'status': 'quoted' if options else checks[0]['status'],

                        'reason': '' if options else checks[0].get('reason', '')})

    # Keep alternative seasons on the same party basis. Otherwise an unquoted
    # holiday leaves only old, undiscounted historical prices for a comparison.
    reference_seasons = []
    for band in spec['seasonal_pricing']['bands']:
        options = []
        for count in counts:
            options.extend(group_quote({'price_cny': band['price_cny'], 'status': 'quoted'},
                                       group, count, requested_group).get('options', []))
        reference_seasons.append({'ranges': band['ranges'], 'options': options})
    return {'route': route, 'start': begin.isoformat(), 'end': end.isoformat(), 'periods': periods,
            'other_season_reference_prices': reference_seasons,
            'reference_scope': '其他季節參考也已按同一詢價人數和團型計算；不適用於本輪假期或未核實日期。僅比較改期費用時使用，具體新日期另核對，不能把基準價當多人最終價。',
            'date_source': date_source,

            'usage': '這是按本輪已知時間逐段調用核價工具的結果。只選客人詢問人數的options，'

                     '不同月份分開報價；沒有options的期間不能報普通團費。'

                     'unquoted明列尚不能報價的人數；客人問五人獨團，不能拿四人或六人的價代答，也不能插值。'

                     '未列人數或團型一律缺少核准價格，需顧問核對。early_booking逐人數提供早鳥判斷，no_additional_discount表示這筆已確認最終價、不再額外扣；requires_confirmation才需核實，不等於公司沒有早鳥優惠。'

                     'latest_checked_window表示本輪沒有新日期，沿用最近一次核價區間，不倒退到更早討論的月份。'

                     '這些是比較方案，並未確認報名人數、團型或名額。'}





def trip_quote_amounts(text, *, repairing=False):

    # Block whole-trip quotes in common monetary formats while still allowing

    # answers about small per-person charges (for example a 60-yuan gratuity).

    # A separator after a year belongs to the sentence, not the currency that follows.
    number = r'\d(?:[\d,]*\d)?(?:\.\d+)?'

    pattern = (rf'(?P<per_person>{number})\s*元?\s*/\s*人'

               rf'|每人\s*(?:¥|￥|人民幣|人民币|RMB|CNY)?\s*(?P<each>{number})\s*元'

               # A price label must directly introduce its amount. Crossing

               # arbitrary prose mistakes "優惠價已包含每人200元優惠" for

               # a 200-yuan tour and rejects an otherwise correct explanation.

               rf'|(?:團費|团费|優惠價|优惠价|精緻小團)[\s：:=為为是]*'

               rf'(?:人民幣|人民币|RMB|CNY|¥|￥)?\s*[¥￥]?\s*(?P<label>{number})'

               rf'(?=\s*(?:元|[。！？!?；;\n，,（(]|$))'

               rf'|(?:人民幣|人民币|RMB|CNY|¥|￥)\s*[¥￥]?\s*(?P<currency>{number})'

               rf'|(?P<yuan>{number})\s*元')

    if repairing:
        # A model correcting a rejected price can omit the currency or marker.
        # Keep the same fee-subject exemptions, including separately asked air fares.
        pattern += (rf'|(?P<suffix>{number})\s*(?:CNY|RMB|圓|塊|块)'
                    r'|(?<!\d)(?P<bare>\d{1,3}(?:,\d{3})+|\d{4,})(?!\d|\s*年)')

    for match in re.finditer(pattern, text, re.I):

        group = next(k for k, v in match.groupdict().items() if v is not None)

        amount = match.group(group)

        # A year embedded in a full calendar date is not a bare fare.
        # A currency, fee label or another number still has to pass its
        # own check, including later in the very same sentence.
        if group == 'bare' and len(amount) == 4:
            from app.reception_v3.fare_date_source import date_year_spans
            if match.span(group) in date_year_spans(text):
                continue

        if not repairing and group != 'label' and float(amount.replace(',', '')) < 1000:

            continue

        # A separately asked room/flight/tip amount is not a whole-trip quote.

        # Use the nearest fee subject in this clause, so mentioning a room

        # supplement earlier cannot exempt a later unvalidated tour price.

        prefix = re.split(r'[。！？!?；;\n，,]', text[:match.start(group)])[-1]

        subjects = list(re.finditer(r'(?P<extra>單人?房差|单人?房差|房差|機票|机票|小費|小费|賠償|赔偿|預算|预算'

                                    r'|(?:獨立成團|独立成团)(?:加價|加价)|(?:基礎|基础)上(?:每人)?(?:另)?加(?:收)?'

                                    r'|(?:另|額外|额外)加(?:收)?|(?:每人|每位)(?:需)?(?:另)?加(?:收)?|加完|再加)'

                                    r'|(?P<trip>團費|团费|行程|優惠價|优惠价|總價|总价)', prefix))

        if subjects and subjects[-1].group('extra'):

            continue

        # A monetary subject may follow its figure (e.g. a per-person
        # budget). Keep the exception local to this number, never the next.
        if re.match(r'\s*多?\s*元?\s*的?\s*(?:預算|预算)', text[match.end(group):]):
            continue

        yield float(amount.replace(',', ''))





def contains_trip_quote(text):

    return next(trip_quote_amounts(text), None) is not None





def quote_error(decision, bundle, checked, availability=None, *, require_interrupt=True):

    route = decision['route_variant']

    spec = bundle['routes'].get(route, {})

    if ((availability or {}).get(route, {}).get('reason_code') == 'business_confirmation_required'

            and decision['action'] != 'handoff' and decision.get('start_introduction')):

        return '本線此時段銷售口徑待確認，不開始完整介紹；可推薦已確認且符合客人日期的產品，堅持本線則靜默交顧問核對。'

    if (availability or {}).get(route, {}).get('status') in ('private_departure','shared_departure_request') and decision['action'] != 'handoff':

        if any(m.get('quote_options') or (m.get('script_id') or '').startswith('price') or contains_trip_quote(m.get('text', ''))

               for m in decision['messages']):

            return '此自選日期只確認可申請安排，沒有核定費用，不套定班拼團價。依工具區分新開拼團與獨團；只問日期先承接申請，實際總價需顧問核對。'

    if (availability or {}).get(route, {}).get('status') == 'unavailable' and decision['action'] != 'handoff':

        if (decision.get('start_introduction') or (require_interrupt and not decision.get('interrupt'))

                or decision['action'] == 'queue'

                or (availability[route].get('winter_recommendation') and

                    any(m.get('asset_keys') for m in decision['messages']))

                or any(m.get('quote_options') or (m.get('script_id') or '').startswith('price') or contains_trip_quote(m.get('text', ''))

                       for m in decision['messages'])):

            if availability[route].get('reason_code') == 'outside_reference_season':
                return ('所询日期在本版桃花季之外。停止本线介绍，不排队、不套用团费，按实际月份继续讨论合适行程。'
                        + ('用 interrupt=true 停止原介绍。' if require_interrupt else ''))

            return ('上一候选未发送。已核對本線在客人所問時段未開放：即使前一句问过费用，也必须删除本线的所有团费金额和price_*消息，'

                    '不能一边说无团期一边报本线价格；不能只把script_id改成自由文字保留金额。'

                    '先回答最新日期是否可行，不为不可售的本线追问核价人数。本輪不開始介紹、不queue，'

                    + ('interrupt=true，' if require_interrupt else '沉默回合沒有進行中的介紹，不要求interrupt=true，') +

                    '停止原介紹且不報價；冬遊推薦只用已確認說明，不發常規線素材；依工具返回的同期產品先推薦，否則依留資偏好輕邀開放通知。'

                    '僅邀請不能直接交接，實際留資或明確要求真人仍靜默handoff。')

    if not spec.get('seasonal_pricing') or decision['action'] == 'handoff':

        return None

    scripts = {s['id']:s['answer_text'] for s in spec['scripts']}

    for message in decision['messages']:

        script = message.get('script_id') or ''

        if script.startswith('price_'):

            if (route, script) not in checked:

                return '季節報價未核對：先呼叫 get_departure_quote，只有 status=quoted 才引用它返回的 script_id。'

            if message.get('text') and message['text'] != scripts.get(script):

                return '季節報價用已核對的 script_id 並把 text 留空；輕鬆收尾問句另放一條。'

        elif contains_trip_quote(message.get('text', '')):

            return '常規線團費不能自由改寫或跳過日期核對；先呼叫get_departure_quote，再以price_* script_id引用完整模板。'

    return None





def apply_group_price_scripts(spec):

    """Prepare short, calculated quote references before model generation."""

    seasonal = spec.get('seasonal_pricing') or {}

    policy = seasonal.get('group_pricing')

    if not policy:

        return

    scripts = {}

    for band in seasonal['bands']:

        for n in policy['discounts_per_person']:

            count = int(n)

            quote = group_quote({'price_cny': band['price_cny'], 'status': 'quoted'}, policy, count,

                                'private' if count >= policy['private_from'] else 'undecided')

            for option in quote.get('options', []):

                kind = option['group_type']

                scripts[option['quote_script_id']] = {

                    'id': option['quote_script_id'], 'status': 'active', 'asset_ids': [], 'topics': ['price'],

                    'name': f"{count}位已核算的季節團型優惠價",

                    'answer_text': f"{count}位{'獨立包團' if kind == 'private' else '拼團'}優惠價：人民幣{option['price_cny']:,}元／人（兩人一房）。",

                    'price_cny': option['price_cny'], 'quote_group_type': kind,

                    'party_size_min': count, 'party_size_max': count,

                    'usage_note': '只在本輪核價options列出此quote_script_id時引用；日期條件由核價結果另行說明。這是短報價，不自動重發包含不含。'}

    spec['scripts'] = [s for s in spec.get('scripts', []) if not s['id'].startswith('price_group_')] + list(scripts.values())
