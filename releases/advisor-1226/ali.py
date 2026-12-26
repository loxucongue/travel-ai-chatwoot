"""Use the existing verified Ali fare path for questions held during an introduction."""


def _change(src, old, new):
    if src.count(old) != 1:
        raise ValueError(f'Unexpected Ali worker anchor: {old[:65]}')
    return src.replace(old, new)


def patch_runtime(src):
    src = _change(src, '            focus = reply_focus + _ali_pricing_hint(context, ali_checked) + fare_focus',
        """            focus = reply_focus + _ali_pricing_hint(context, ali_checked) + fare_focus
            if (context.get('event') == 'introduction_completed' and context.get('route_variant') == _ALI_ID
                    and not context.get('buffered_questions')):
                focus += ('\\n阿里介紹結束，沒有新提問。先聊行程興趣，從已介紹的湖泊、村落或轉山中'
                          '挑兩個亮點，簡短問顧客對哪個感興趣。已有偏好就順著聊，不重問。'
                          '廣告月份不是意向，本輪不帶出月份、團期或價格。')""")
    src = _change(src, """def _ali_relevant(context):
    if context.get('event') != 'customer_message':""", """def _ali_quote_turn(context):
    # A buffered question belongs to the customer even though the introduction
    # delivery, not a new inbound message, triggered this generation.
    event = context.get('event')
    return event == 'customer_message' or (event == 'introduction_completed' and any(
        isinstance(m, dict) and not m.get('private') and m.get('direction', 'incoming') == 'incoming'
        for m in context.get('buffered_questions') or []))


def _ali_relevant(context):
    if not _ali_quote_turn(context):""")
    src = _change(src, '''    """Render only selected empty price slots; never overwrite free-form answers."""
    if decision.get('action') != 'reply' or context.get('event') != 'customer_message':''',
        '''    """Render only selected empty price slots; never overwrite free-form answers."""
    if decision.get('action') != 'reply' or not _ali_quote_turn(context):''')
    # Leave ordinary price/calendar/tool turns byte-identical. Add sales guidance
    # only while discussing joining, including questions buffered during the intro.
    src = _change(src, "    if not _ali_relevant(context):\n        return ''",
        """    if not _ali_relevant(context):
        return ''
    u = context.get('route_understanding') or {}
    travel = u.get('travel_time') or {}
    joining = (context.get('event') == 'introduction_completed'
               or (context.get('state') or {}).get('delivery_kind') == 'introduction'
               or len(context.get('buffered_questions') or []) > 1
               or (u.get('intent') == 'inquire' and not u.get('answer_topics')
                   and travel.get('task','none') == 'none'))
    if not joining:
        return _ali_standard_hint(checked)
    return ('介紹中累積的問題也逐項答覆。客人問拼團門檻時，先接住同行人數。一般拼團兩位可報名，'
            '由我們協助與其他旅客併團，不必自行湊人。滿4位即可成團、不必等齊6位，最多6位。'
            '可協助核對進度，不推測成團機率、名額或保證出發，不承諾兩位獨團。指定日期的報名限制優先。'
            '同時問團費時，拼團說明與報價分開。未選月份不用查廣告區間，查到跨月ask_date也不列全年。'
            '指定5月先核人數門檻，10月先提示封山風險並確認意願。' + _ali_standard_hint(checked))


def _ali_standard_hint(checked):""")
    # The fixed-date tool also returns ask_date with multiple *alternative*
    # examples when the requested departure has a minimum party requirement.
    # Alternatives can never authorize replacing that date with a generic fare.
    return _change(src, """    if travel.get('start') or profile.get('departure_date_start') or profile.get('departure_window') or (not button_only_dates and any(""",
        """    if not button_only_dates and any(c['result'].get('minimum_party_size') for c in checked.values()):
        raise ValueError('所問團期需先核實報名人數，請說明門檻，不改報其他月份起價。')
    if travel.get('start') or profile.get('departure_date_start') or profile.get('departure_window') or (not button_only_dates and any(""")
