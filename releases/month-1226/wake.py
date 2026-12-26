def _current_highlight(context):
    if context.get('event') != 'interaction_due':
        return None
    for m in reversed(context.get('messages') or []):
        if m.get('private'):
            continue
        if m.get('direction') == 'incoming':
            break
        if (m.get('direction') == 'outgoing' and m.get('status') in DELIVERED
                and m.get('month_highlight') and not m.get('proactive')):
            return m['month_highlight']
    return None


def _month_focus(context):
    info = _current_highlight(context)
    if not info:
        return ''
    from app.reception_v3 import consultation
    story = consultation._MONTH_STORIES.get(info.get('story'))
    if not story:
        return ''
    return ('報價後已向客人介紹選這個月份的好處，也談過' + story[1] +
            '。請換一個話題，只問一個尚未聊過的旅行偏好，不再談季節、出發時間或景色賣點。沒有合適問題就wait。')


def _month_repeat_error(context, part):
    info = _current_highlight(context)
    if not info:
        return
    import re
    from app.reception_v3 import consultation
    story = info.get('story')
    entry = consultation._MONTH_STORIES.get(story)
    if not entry:
        return
    text = part.get('text') or ''
    related = {
        'green': r'八[廓郭]街|老城|街景|[綠绿]色|新[綠绿]|[發发]芽',
        'spring': r'布[達达]拉[宮宫]|八[廓郭]街|老城',
        'forest': r'巴松措|湖光山色|山林|森林',
        'lake': r'湖心[島岛]|湖景|湖畔',
        'city': r'八[廓郭]街|老城|拉[薩萨]的日常',
        'ridge': r'老城|珠穆朗[瑪玛]|大本[營营]|日照金山',
        'tea': r'八[廓郭]街|布[達达]拉[宮宫]',
    }
    if (part.get('question_topic') == 'departure' or consultation.month_story_overlap(text, story)
            or entry[1] in text or re.search(related[story], text) or re.search(
                r'幾月|哪個月|出發時間|季節|[適适]合出[發发]|[一二三四五六七八九十\d]+月|五一|春夏|夏天|秋天|春天|綠意|绿意',text)):
        return _month_focus(context)
