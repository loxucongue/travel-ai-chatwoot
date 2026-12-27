"""Optional itinerary evidence for a priced period, never a mandatory extra message."""
import re
from unicodedata import normalize

from app.reception_v3.contact_policy import DELIVERED
from app.reception_v3.markets import reply_locale

# Reviewed Taiwan material in 1.0 releases/month-1226/months.py (fd6285ae).
# Month advice is a companion to a verified fare, never an input to pricing.
# Sources: approved itinerary groups and the 25 Dec commercial note for May/June.
# No forecast, crowd level, altitude/oxygen or availability promises.
_MONTH_ROUTES = {'tibet_overview_10d', 'tibet_essence_8d', 'tibet_linzhi_8d'}
_MONTH_WORDS = ('', '一', '二', '三', '四', '五', '六', '七', '八', '九', '十', '十一', '十二')
_MONTH_STORIES = {
    'spring': ('lhasa', '八廓街', '春天來拉薩，這趟除了看布達拉宮，還能走走八廓街，看看老城裡的日常～'),
    'green': ('lhasa', '八廓街', '正好能感受拉薩漸漸多了綠意，逛逛八廓街，看看老城裡的日常～'),
    'forest': ('nyingchi', '魯朗', '可以從林芝一路欣賞魯朗林海和巴松措的湖光山色，喜歡山林風景的話很值得期待～'),
    'lake': ('basum', '巴松措', '喜歡湖景的話，巴松措這一站很值得期待～除了沿岸看湖，還會走到湖心島，換個角度看四周的山。'),
    'city': ('lhasa', '大昭寺', '夏天來拉薩，可以把大昭寺和八廓街連著看，從寺院走到熱鬧的老街，一路感受拉薩的日常～'),
    'ridge': ('everest', '珠峰', '除了逛拉薩老城，也能到珠峰大本營，天晴時還有機會看到陽光灑在雪山上～'),
    'tea': ('lhasa', '下午茶', '秋天來拉薩，走過八廓街之後，行程裡還有一段看著布達拉宮喝下午茶的時光～'),
}


def _month_story(route, month):
    if month in (3, 4):
        return 'spring' if route == 'tibet_essence_8d' else ''
    if month in (5, 6):
        return 'green'
    if month in (7, 8):
        return {'tibet_overview_10d':'forest', 'tibet_linzhi_8d':'lake', 'tibet_essence_8d':'city'}[route]
    if month in (9, 10, 11):
        return 'tea' if route == 'tibet_linzhi_8d' else 'ridge'
    return ''


_ALSO_REQUIRED = {
    'spring': '布達拉宮', 'forest': '巴松措', 'lake': '湖心島', 'city': '八廓街',
    'ridge': '大本營', 'tea': '布達拉宮',
}
_MENTION = re.compile(r'(?<![0-9一二三四五六七八九十])(1[012]|0?[1-9]|十一|十二|[一二三四五六七八九十])\s*(?=月|、)')


def current_months(context):
    """Product titles and previous turns cannot activate a new seasonal suggestion."""
    messages = [m for m in context.get('messages', []) if m.get('direction') == 'incoming'
                and not m.get('private') and m.get('status') not in ('cancelled', 'failed')]
    titles = set(context.get('product_title_message_ids') or ())
    pending = {m.get('id') if isinstance(m, dict) else m for m in context.get('buffered_questions', [])}
    months = set()
    for m in messages if pending else messages[-1:]:
        if m.get('id') in titles or (pending and m.get('id') not in pending):
            continue
        text = normalize('NFKC', m.get('content') or '')
        if '月' in text:
            months.update(int(token) if token.isdigit() else _MONTH_WORDS.index(token)
                          for token in _MENTION.findall(text))
    return months


def with_month_advice(context, check, view):
    """Show evidence to the main model, without editing offers or customer preferences."""
    route, bundle = check.get('route'), context['skills']
    if (route not in _MONTH_ROUTES or bundle.get('market') or context.get('event') != 'customer_message'
            or reply_locale(bundle, context.get('profile')) != 'zh-Hant'
            or view.get('status') != 'quoted' or view.get('route_variant', route) != route
            or not any(o.get('price_cny') for o in view.get('options') or [view])):
        return view
    start, end = check['start'], check['end']
    if start[:4] != end[:4]:
        return view
    first, last = int(start[5:7]), int(end[5:7])
    if last not in (first, first + 1) or not {first, last} <= current_months(context):
        return view
    story = _month_story(route, first)
    if not story or _month_story(route, last) != story:
        return view
    source, subject, benefit = _MONTH_STORIES[story]
    spec = bundle['routes'].get(route, {})
    group = (spec.get('groups') or {}).get(source) or {}
    if (source not in spec.get('introduction_sequence', []) or group.get('seasonal_override')
            or not all(word in (group.get('text') or '') for word in (subject, _ALSO_REQUIRED.get(story, '')))):
        return view
    if any(benefit in (m.get('content') or '') for m in context.get('messages', [])
           if m.get('direction') == 'outgoing' and m.get('status') in DELIVERED and not m.get('private')):
        return view
    return dict(view, itinerary_benefit=dict(
        route=route, months=sorted({first, last}), source=source, example=benefit,
        usage='僅供比較這段出發時間的體驗。依客人喜好取捨，不當成已選日期、天氣保證或額外必發消息。'))
