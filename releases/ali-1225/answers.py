"""Keep calendar provenance and the scope of the current question in the existing 1.0 loop."""
import inspect


def ali_kora_detail(question: str) -> str:
    """Select a useful diagram only for the two-day stage, not every mention of Ali."""
    import re
    # A thank-you for the last detailed explanation isn't a request for another one.
    raw = re.sub(r'^\s*(?:謝謝|谢谢|感謝|感谢|多謝|多谢)[^。！？!?\n]{0,60}?(?:解說|解说|講解|讲解|介紹|介绍|說明|说明)',
                 '', question or '')
    q = re.sub(r'\s+', '', raw)
    if not re.search(r'[轉转]山|精[華华]徒步|卓[瑪玛]拉|止[熱热]寺|經幡廣場|不動地釘', q):
        return ''
    if re.search(r'不(?:想|用|去|要|打算|方便|參加|参加)?[轉转]山|只(?:要|想)[^，。？]{0,4}(?:價格|价钱|團期|出發日)', q):
        return ''
    if re.search(r'路[線线段]|[地路示意][圖图]|[轉转]山的?[圖图]|怎[麼么樣样]走|如何走|哪一?段|每天.{0,3}走|'
                 r'公里|里程|多[遠远]|海拔|[幾几多少][個个]?[小時时]+|接[駁驳]|登山口|'
                 r'第[一二12][天日].{0,3}(?:走|到|去)|(?:行走|徒步)[安路]|走法|起[點点]|終點|终点', q):
        return 'route'
    if re.search(r'[轉转]山.{0,9}(?:[幾几哪兩两二三23多少][個个]?[天日]|天[數数]|多久)|'
                 r'(?:[幾几哪兩两二三23多少][個个]?[天日]|多久|天[數数]).{0,5}[轉转]山', q):
        if re.search(r'夠|够|足不足|走[得不]?完|[為为]什|難|难|累|差[別别異异]|[區区][別别]|'
                     r'[傳传][統统]|比[較较]|[體体]力|[詳详][細细]|介[紹绍]|安排怎|怎[麼么麽]|一般|'
                     r'注意|[風风][險险]|高反|高山症|安全|不舒服|[騎骑][馬马]|[體体]能|有氧|供氧', q):
            return 'route'
        return 'duration'
    return ''


def _advertised_months(text):
    """Extract a numeric interval without converting a single date to a month range."""
    import re
    import unicodedata
    if not isinstance(text, str):
        return None
    value = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text))
    value = value.translate(str.maketrans('一二三四五六七八九', '123456789'))
    m = re.search(r'(?<!\d)(1[0-2]|0?[1-9])月?[~–—至到-](1[0-2]|0?[1-9])月', value)
    return tuple(map(int, m.groups())) if m else None


def _unconfirmed_titles(incoming, titles, routes):
    """Preserve an independent repetition by the guest (including a mixed message)."""
    ad, customer = set(), set()
    for msg in incoming:
        text = msg.get('content') or ''
        months = _advertised_months(text)
        if months:
            if msg.get('id') in titles:
                if _ali_ad_title(text, routes):
                    ad.add(months)
            else:
                customer.add(months)
    return sorted(ad - customer)


def _calendar_dates(context):
    """Summarize only the contiguous dates in the active catalog. No implied availability."""
    from datetime import date
    spec = context['skills']['routes'].get(_ALI) or {}
    policy = spec.get('seasonal_pricing') or {}
    if policy.get('schedule_mode') != 'fixed_dates' or not policy.get('departures'):
        return []
    try:
        days = sorted(date.fromisoformat(row['date']) for row in policy['departures'])
    except (KeyError, ValueError, TypeError):
        return []
    first = days[0]
    if len(days) < 2 or any(d.year != first.year or d.day != first.day or d.month != first.month+i
                           for i, d in enumerate(days)):
        return []
    question = _ali_scope(context)
    u = context.get('route_understanding') or {}
    if (re.search(r'\d{1,2}\s*月|[一二三四五六七八九十]月', question)
            or any(int(y) != first.year for y in re.findall(r'20\d\d', question))
            or (u.get('travel_time') or {}).get('start')
            or (context.get('now') or '')[:10] > first.isoformat()):
        return []
    return days


def _calendar_hint(context):
    days = _calendar_dates(context)
    if not days:
        return ''
    first = days[0]
    return f'公布日曆可合併寫成「{first.year}年{first.month}～{days[-1].month}月，每月{first.day}號出發」。'


def _overview(context, question):
    topics = (context.get('route_understanding') or {}).get('answer_topics') or []
    if 'price' in topics or re.search(
            r'逐[一月團团]|列[出舉举給给]|各[個个]?[月團团]|分[別别]|清[單单]|明[細细]|一一|所有日期|'
            r'每[一個个]?[團团]|具[體体]|確切|确切|比[較较]|[價价][格錢钱]?|多少[錢钱]|'
            r'\d{1,2}[/／月]\s*\d{1,2}|[一二三四五六七八九十]月[一二三四五六七八九十]', question):
        return False
    return 'departure' in topics or bool(re.search(r'[團团]期|出[發发團团]日|哪天|[幾几][號号]|日期', question))


def _month_already_asked(context):
    previous = ((context.get('profile') or {}).get('_consultation_asked') or {}).get('departure')
    return any(m.get('direction') == 'outgoing' and not m.get('private') and m.get('status') in DELIVERED
               and ((previous and previous == m.get('id')) or m.get('question_topic') == 'departure'
                    or re.search(r'(?:哪[一個个]*月|[幾几]月)[^。！？!?\n]{0,14}[？?]', m.get('content') or ''))
               for m in context.get('messages', []))


def answer_scope(context):
    if context.get('event') != 'customer_message':
        return ''
    notes = []
    question = _ali_scope(context)
    if question:
        detail = ali_kora_detail(question)
        if detail == 'duration':
            notes.append('天數直接答「全程15天，第7、8天安排兩天精華轉山」。'
                         '未問路程時不要加里程、海拔、時數、傳統走法或逐日解說。保留其他問題的答覆。')
        elif detail == 'route':
            notes.append('轉山走法只展開客人問的細節。圖由系統按已發紀錄安排，勿自行承諾發圖。')
        if _overview(context, question):
            notes.append('問一般出團日期只說一次適用月份和每月幾號，指定月份就只說該月，不再拆出廣告月份，不重問已問過的月份。'
                         + _calendar_hint(context) +
                         '僅供概覽，不代表餘位。確切日期、逐一列出、其他年份、特殊限制及實際核價依原規則核實。')
            if _month_already_asked(context):
                notes.append('已經問過客人出發時間，這次答完即可收尾，不要再追問想幾月出發。')
    if context.get('unconfirmed_ali_months'):
        notes.append('廣告月段只有標題及我方歷史提過。客人沒選這段時間，切勿歸給客人，留資確認也不能記成出行時間。')
    return '\n' + ''.join(notes) if notes else ''


def _ali_answer_error(decision, context):
    """Use the existing single correction, retaining the customer's other questions."""
    if decision.get('action') != 'reply':
        return
    import re
    text = '\n'.join(m.get('text') or '' for m in decision.get('messages', []))
    ads = context.get('unconfirmed_ali_months') or []
    if ads:
        if any(_advertised_months((decision.get('profile') or {}).get(k)) in ads
               for k in ('candidate_departure_window', 'departure_window')):
            return '不能把廣告月份回寫成客人的候選或確定出發時間。保留其他真實資料。'
        for clause in re.split(r'[。！？!?\n]', text):
            if (_advertised_months(clause) in ads and
                    (re.search(r'(?:您|你|之前|剛才|刚才|先前).{0,10}(?:提到|說的|说的|想去|預計|预计|選的|选的|打算|想走|想在|希望).{0,10}\d', clause)
                     or re.search(r'記下|记下|已記|幫您登記|已登記', clause))):
                return '月份只出現在廣告。請撤銷對客人月份的推定，留資確認只記已知需求，詢問日曆可正常回答。'
    if context.get('event') != 'customer_message':
        return
    question = _ali_scope(context)
    if not question:
        return
    if ali_kora_detail(question) == 'duration':
        if len(re.findall(r'公里|小時|小时|5[,，]?648|52\s*公', text)) >= 2:
            return '只問天數時回答全程15天、轉山兩天（第7、8天），不展開逐日數據。其他提問照答。'
    if not _overview(context, question):
        return
    if _month_already_asked(context) and re.search(
            r'(?:哪[一個个]*月|[幾几]月)[^。！？!?\n]{0,14}[？?]', text):
        return '已問過客人想幾月出發，請保留問題答案，直接收尾，不再追問月份。'
    dates = _calendar_dates(context)
    if dates and sum(bool(re.search(fr'(?<!\d)0?{d.month}\s*[/／月]\s*0?{d.day}(?!\d)', text)) for d in dates) >= 3:
        return '出發日規律相同，請以「適用月份、每月幾號」概括一次，保留必要條件，不重列日期。'


def patch(files):
    key = 'reception_v3/consultation.py'
    src = files[key]

    def edit(before, after):
        nonlocal src
        if src.count(before) != 1:
            raise ValueError('Unexpected base: ' + before)
        src = src.replace(before, after)

    edit("    result['product_title_message_ids'] = sorted(x for x in titles if x)", """    unconfirmed = _unconfirmed_titles(incoming, titles, context.get('skills', {}).get('routes', {}))
    if unconfirmed:
        result['unconfirmed_ali_months'] = unconfirmed
        if _advertised_months(profile.get('candidate_departure_window')) in unconfirmed:
            profile.pop('candidate_departure_window', None)
    result['product_title_message_ids'] = sorted(x for x in titles if x)""")
    edit("    error = _ali_button_error(decision, context)",
         "    error = _ali_button_error(decision, context) or _ali_answer_error(decision, context)")
    edit("    notes = [text for search, text in _ALI_TOPICS if re.search(search, question)]",
         """    notes = [text for search, text in _ALI_TOPICS if re.search(search, question)]
    if ali_kora_detail(question) == 'duration':
        notes = [line for line in notes if not line.startswith('傳統徒步一圈')]""")
    helpers = (ali_kora_detail, _advertised_months, _unconfirmed_titles, _calendar_dates, _calendar_hint,
               _overview, _month_already_asked, answer_scope, _ali_answer_error)
    files[key] = src.rstrip() + '\n\n\n' + '\n\n'.join(inspect.getsource(fn) for fn in helpers)
    key = 'reception_v3/runtime.py'
    src = files[key]
    edit('    reply_focus = consultation.reply_focus(context)',
         '    reply_focus = consultation.reply_focus(context) + consultation.answer_scope(context)')
    edit("            focus = reply_focus + _ali_pricing_hint(context, ali_checked)",
         """            focus = reply_focus + _ali_pricing_hint(context, ali_checked)
            if (context.get('event') == 'customer_message'
                    and (context.get('route_understanding') or {}).get('has_question')):
                focus += ('\\n優先直接答完本輪每個問題，只問天數或日期等單項時用短句。'
                          '未問的背景和已介紹的細節留待追問。明確要細節時再展開，保留必要限制、完整報價及安全提示。')""")
    files[key] = src
