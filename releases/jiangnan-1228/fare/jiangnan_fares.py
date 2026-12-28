"""Validate only the Shanghai five-day reference offer, before any delivery."""
from calendar import monthrange
from datetime import date
import re
import unicodedata

from app.reception_v3 import consultation
from app.reception_v3.party_quotes import effective_profile

ROUTE = 'jiangnan_micro_5d'
_PRICE_IDS = {'price_2_3', 'price_4_5', 'price_6_7'}
_REVIEW = ('本線只有非假期標準五日、2～7位成人的每人參考價。此條件需另核費用，'
           '不報任何金額或套用其他線路。承接客人的需求，僅補問尚缺的條件或協助確認。')


def _normal(text):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(text or '')))


# Five days inclusive. Review departures Apr 27–May 5 and Sep 27–Oct 7
# before quoting. These are precautionary windows, not holiday calendars.
_REVIEW_WINDOWS = ((427, 505), (927, 1007))
_DATE = re.compile(
    r'(?<!\d)(0?[459]|10)(?:月|[./-])(\d{1,2})(?!\d|位|人|大|小|名|天|晚|間|间|個|个)')


def _holiday_risk(text):
    for month, day in _DATE.findall(text):
        if 1 <= int(day) <= 31 and any(lo <= int(month)*100 + int(day) <= hi for lo, hi in _REVIEW_WINDOWS):
            return True
    return bool(re.search(
        r'(?:[四九49]月(?:底|末|[廿二]十?[七八九]|三十)|(?:五|5)月(?:初|[一二三四五][日號号])|'
        r'(?:十|10)月(?:初|[一二三四五六七][日號号]))', text))


def _dated_window(start, end):
    if not start or not end or start == end:
        return _holiday_risk(_normal(start))
    try:
        first, last = date.fromisoformat(str(start)), date.fromisoformat(str(end))
    except ValueError:
        return _holiday_risk(_normal(start)) or _holiday_risk(_normal(end))
    # Whole-month preferences can still receive a non-holiday estimate.
    if first.day == 1 and last.day == monthrange(last.year, last.month)[1]:
        return False
    if first.year != last.year:
        return _holiday_risk(first.isoformat()) or _holiday_risk(last.isoformat())
    return any(first.month*100 + first.day <= hi and last.month*100 + last.day >= lo
               for lo, hi in _REVIEW_WINDOWS)


def _exceptions(text):
    """Check concrete exclusions in the cited terms, not a destination classifier."""
    text = _normal(text)
    text = re.sub(r'(?:不帶|不带|沒有|没有|不含|無|无)(?:小孩|小朋友|兒童|儿童|孩子)', '', text)
    text = re.sub(r'(?:避開|避开|錯開|错开|排除|不選|不选|不在|非)(?:春節|春节|五一|十一|國慶|国庆)', '', text)
    return _holiday_risk(text) or bool(re.search(
        r'小孩|小朋友|兒童|儿童|孩子|嬰兒|婴儿|寶寶|宝宝|幼兒|幼儿|'
        r'[1-9一二三四五六七八九兩两](?:大人?|成人|位|人)[+加和、,帶带另含]*[1-9一二三四五六七八九兩两]小(?!時|时)|'
        r'(?<!\d)(?:[0-9]|1[0-7])[岁歲]|春[節节]|[過过]年|[農农][曆历]新年|'
        r'五一(?![零一二三四五六七八九十])|國慶|国庆|(?<![一二三四五六七八九])十一(?:長假|长假|連假|连假|出[發发]|假期|期間|期间|$)', text))


def _restricted(context, decision, profile):
    if (profile.get('jiangnan_fare_exception') not in (None, '', 'none')
            or profile.get('trip_days') not in (None, '', 5, '5')
            or profile.get('children') or profile.get('child_count')):
        return True
    history = context.get('messages') or []
    recent = []
    for row in reversed(history):
        if row.get('private'):
            continue
        if row.get('direction') == 'outgoing':
            break
        if row.get('direction') == 'incoming':
            recent.append(row.get('content'))
    evidence = dict(profile.get('_consultation_needs') or {})
    evidence.update({e['topic']: e for e in decision.get('need_evidence') or []})
    party = decision.get('party_evidence') or profile.get('_party_evidence') or {}
    when = (context.get('route_understanding') or {}).get('travel_time') or {}
    terms = [
        *recent, (evidence.get('companions') or {}).get('quote'), party.get('quote'),
        (evidence.get('departure') or {}).get('quote'), profile.get('departure_window'),
        profile.get('holiday_window'),
    ]
    # An entire month is not a holiday. The reference offer excludes actual
    # holidays, even if the caller cannot yet supply an exact travel date.
    for start, end in ((profile.get('departure_date_start'), profile.get('departure_date_end')),
                       (when.get('start'), when.get('end'))):
        if _dated_window(start, end):
            return True
    return any(_exceptions(t) for t in terms if t)


def _conflicting_count(context, count):
    travel = (context.get('route_understanding') or {}).get('travel_time') or {}
    # A comparison or changed hypothetical headcount must not silently get
    # the fare of a previously discussed party.
    if any(n != count for n in travel.get('quote_party_sizes') or []):
        return True
    incoming = next((m.get('content') for m in reversed(context.get('messages') or [])
                     if m.get('direction') == 'incoming' and not m.get('private')), '')
    return consultation.explicit_size(_normal(incoming)) not in (None, count)


def offer_error(context, decision):
    """No generic trip-price fallback or headcount extrapolation for this product."""
    route = consultation.fare_route(context, decision)
    offers = []
    for message in decision.get('messages', []):
        ids = consultation._fare_identifiers(message)
        selected = message.get('route') or route
        if selected != ROUTE and _PRICE_IDS.isdisjoint(ids):
            continue
        text = message.get('text') or ''
        if not (ids or message.get('is_trip_quote') or consultation.fare_amounts(text)
                or re.search(r'(?<!\d)6,?\d{3}(?!\d)', _normal(text))):
            continue
        if selected != ROUTE:
            return '江南5天的價目不能用於其他線路。請核對本次詢問的產品，按對應線路資料處理。'
        offers.append(message)
    if not offers:
        return ''
    if context.get('event') not in ('customer_message', 'introduction_completed'):
        return '主動跟進不重發江南團費，保留原任務或等待。'
    profile = effective_profile(context.get('profile') or {}, decision.get('profile') or {})
    count = profile.get('party_size')
    if _restricted(context, decision, profile):
        return _REVIEW
    if type(count) is not int or profile.get('party_size_range') or _conflicting_count(context, count):
        return '江南五日團費按實際人數。人數未明先問幾位同行，不列整張價表或猜人數。'
    if not 2 <= count <= 7:
        return _REVIEW
    scripts = context['skills']['routes'][ROUTE].get('scripts') or []
    eligible = [m['id'] for m in scripts if m['id'] in _PRICE_IDS and m.get('status') == 'active'
                and m['party_size_min'] <= count <= m['party_size_max']]
    if len(eligible) != 1:
        return _REVIEW
    if (len(offers) != 1 or offers[0].get('script_id') != eligible[0]
            or any(offers[0].get(k) for k in ('text', 'quote_options', 'material_rule_id', 'asset_keys'))):
        return (f'僅在本輪適合標準參考價時，選用一條 route={ROUTE}、script_id={eligible[0]}，'
                'text留空，圖片及quote_options留空，其他訊息不要另列金額。若須核實條件則不報價。')
    return ''
