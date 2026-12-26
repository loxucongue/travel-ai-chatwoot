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


def _month_window(travel, incoming, check):
    """Require an actual customer month, separate from a product title or tool date."""
    import unicodedata
    raw = unicodedata.normalize('NFKC', incoming.get('content') or '')
    if (not raw or re.search(
            r'【|「|https?://|[廣广]告|[點点][擊击]|按[鈕钮]|(?:只|直接|[純纯]).{0,7}(?:[報报][價价]|[價价][格錢钱]|[費费]用|[團团][費费])'
            r'|不(?:用|要|想|能|方便|行|合[適适]|[適适]合|一定|打算|考[慮虑]|去|可以|好|喜[歡欢]|太|是)|[沒没](?:空|辦法|办法|有[時时][間间])'
            r'|[還还][沒没]|未定|不[確确]定|[暫暂]不|[別别]再|排除|避[開开](?!五一)|至少|以[後后]|之前|之[後后]'
            r'|[無无沒没]法|不[會会]|[別别](?:說|说|提|推薦|推荐)|排不[開开]|不[願愿]|不[優优]先|改期|去不了'
            r'|多少[錢钱]|[費费]用|[團团][費费期]|[價价]格|[報报][價价]|有[團团]|[幾几][號号]|哪一天|哪[幾几]天'
            r'|[?？嗎吗]|[幾几][錢钱]|便宜|[五5]一|月\s*(?:\d|[一二三四五六七八九十]+\s*[日號号])|[0-9]+[/.-][0-9]+',raw)):
        return None
    evidence = [e for e in travel.get('evidence') or [] if e.get('message_id') == incoming.get('id')
                and e.get('quote') and e['quote'] in (incoming.get('content') or '')]
    if not evidence or travel.get('date_scope') not in ('departure_window','unspecified',None):
        return None
    token = r'(?:1[012]|0?[1-9]|十[一二]?|[一二三四五六七八九])'
    def months(text):
        return {int(m) if m.isdigit() else _MONTH_WORDS.index(m) for m in
                re.findall(r'(?<![\d十])('+token+r')(?=\s*(?:月|(?:或|、|到|至|跟|和|~|～|-)\s*'+token+r'\s*月))', text)}
    spoken = months(raw)
    if not spoken or len(spoken) > 2 or max(spoken)-min(spoken) > 1:
        return None
    if not spoken.issubset(months(unicodedata.normalize('NFKC',' '.join(e['quote'] for e in evidence)))):
        return None
    begin, end = travel.get('start') or '', travel.get('end') or travel.get('start') or ''
    if (not begin and not end) or (months(begin)=={min(spoken)} and months(end)=={max(spoken)}
            and all(re.fullmatch(token+'月', d) for d in (begin,end))):
        # Sometimes the model extracts a verbatim preference without a year.
        # Require both endpoints from this quote to agree with the spoken months.
        begin, end = check.get('start') or '', check.get('end') or ''
    if any(year != begin[:4] for year in re.findall(r'(\d{4})年', raw)):
        return None
    if not all(re.fullmatch(r'\d{4}-(?:0[1-9]|1[012])(?:-\d{2})?', d) for d in (begin,end)):
        return None
    if begin[:4] != end[:4] or (int(begin[5:7]),int(end[5:7])) != (min(spoken),max(spoken)):
        return None
    if len(begin)==10 and begin==end:
        return None
    return sorted(spoken), begin[:7], end[:7]


def month_highlight(route, spec, travel, incoming, check, amount, history, parts):
    """Return an optional separate statement. Never rewrite the quote, inclusions or question."""
    if route not in _MONTH_ROUTES or check.get('route') != route:
        return None
    result = check.get('result') or {}
    if result.get('status') != 'quoted' or result.get('route_variant',route) != route:
        return None
    dates = _month_window(travel, incoming, check)
    if not dates:
        return None
    months, low, high = dates
    start, end = check.get('start') or '', check.get('end') or ''
    if not (low == start[:7] and end[:7] == high):
        return None
    verified = {v.get('price_cny') for v in result.get('options') or []}
    verified.add(result.get('price_cny'))
    if not amount or not amount.issubset(verified):
        return None
    story = _month_story(route, months[0])
    if not story or _month_story(route, months[-1]) != story:
        return None
    key, subject, benefit = _MONTH_STORIES[story]
    if subject not in ((spec.get('groups') or {}).get(key) or {}).get('text',''):
        return None
    # A delivered recommendation is sufficient for this route/season even if
    # headcount changes or a later turn narrows the departure month.
    for m in history:
        if m.get('direction') != 'outgoing' or m.get('private') or m.get('status') not in DELIVERED:
            continue
        seen = m.get('month_highlight') or {}
        if seen.get('route') == route and seen.get('story') == story:
            return None
        if story=='green' and re.search(r'拉[薩萨].{0,16}[綠绿]意|[綠绿]意.{0,12}拉[薩萨]',m.get('content') or ''):
            return None
    if any(month_story_overlap(p.get('content') or '', story) for p in parts):
        return None
    label = '、'.join(_MONTH_WORDS[n] for n in months)+'月'
    if story=='green':
        timing = '避開五一連假，' if 5 in months and not any(
            re.search(r'長假|五一|連假', p.get('content') or '') for p in parts) else ''
        text = f'{label}選得很好～{timing}{benefit}'
    else:
        text = f'您選的{label}，{benefit}'
    return dict(content=text, content_type='text',
                month_highlight=dict(route=route, months=months, story=story, round_id=incoming['id']))


def month_story_overlap(text, story):
    """Already covered seasonal language, including paraphrases independent of exact month labels."""
    if story not in _MONTH_STORIES:
        return False
    generic = r'(?:[0-9一二三四五六七八九十]+月|這個時間|這段時間|季節|這時候|這個時候).{0,14}(?:選得|[適适]合|推薦|很棒|很不錯|剛好|好時機)'
    detail = {'green':r'[綠绿]意|五一.{0,8}(?:避|人潮)|[綠绿]油油|[轉转]綠|[綠绿]起[來来]',
              'spring':r'春天|春季', 'forest':r'魯朗|鲁朗|林海', 'lake':r'巴松措|湖心島',
              'city':r'大昭寺|老街', 'ridge':r'秋天|秋季|秋[日景]|[雪神]山', 'tea':r'下午茶'}[story]
    return bool(re.search(generic+'|'+detail,text))
