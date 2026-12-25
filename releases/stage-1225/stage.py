"""Narrow the reply when a traveler is answering our own question before any quote."""
import inspect


def planning_answer(context):
    """A date or headcount is information, not itself a request for a quote.

    Only opt in after an introduction and an actual delivered question. Where the
    customer may be completing a prior price/date request, leave normal tools,
    facts and reply handling untouched, even if this turn is just a number.
    """
    if context.get('event') != 'customer_message' or not (context.get('state') or {}).get('completed_introductions'):
        return ''
    u = context.get('route_understanding') or {}
    when = u.get('travel_time') or {}
    degraded = not u and bool(context.get('route_understanding_fallback'))
    if not degraded and (u.get('has_question') is not False or u.get('answer_topics')
            or u.get('intent') not in ('other', 'acknowledge', 'inquire')
            or when.get('task') != 'none' or when.get('quote_party_sizes') or when.get('available_days')
            or when.get('date_scope') not in (None, 'unspecified', 'departure_window')):
        return ''
    profile = context.get('profile') or {}
    route = profile.get('discussion_route') or context.get('route_variant')
    spec = context['skills']['routes'].get(route) or {}
    if not (spec.get('seasonal_pricing') or {}).get('holiday_ranges'):
        return ''
    if set(u.get('discussed_routes') or []) - {route, context.get('route_variant')}:
        return ''
    history = [m for m in context['messages'] if not m.get('private') and
               (m.get('direction') == 'incoming' or m.get('status') in DELIVERED)]
    if not history or history[-1].get('direction') != 'incoming':
        return ''
    last = history[-1]
    prior = next((m for m in reversed(history[:-1]) if m.get('direction') == 'outgoing'
                  and m.get('content')), {})
    text = (last.get('content') or '').strip()
    if not text or not prior or last.get('id') in context.get('product_title_message_ids', []):
        return ''
    topic = prior.get('question_topic')
    asked = prior['content']
    if not topic and re.search(r'幾月|几月|哪個月|哪月|什麼時候|什么时间|何時|出發時間', asked):
        topic = 'departure'
    if not topic and re.search(r'幾位|幾人|几位|几人|多少人|多少位', asked):
        topic = 'party'
    if topic not in ('party', 'departure'):
        return ''
    if degraded:
        # A failed understanding pass supplies no evidence. Only use an unambiguous
        # bare answer to our last question. Never persist facts from this check.
        bare = (r'[1-9一二兩两三四五六七八九十]\s*(?:個|个)?[人位]' if topic == 'party' else
                r'(?:(?:至少|最快|大概|預計|预计)?(?:明年|20\d\d年)?'
                r'(?:1[0-2]|[1-9]|十[一二]?|[一二三四五六七八九])月(?:初|中|底|份)?|還沒定|未定|還不確定)')
        if not re.fullmatch(bare + r'[。！!~～\s]*', text):
            return ''
    if topic == 'party' and not (answered_party(context) or
            re.fullmatch(r'(?:\d{1,2}|[一二兩两三四五六七八九十]{1,3})\s*(?:個|个)?[人位]?[。！!~～\s]*', text)):
        return ''
    if topic == 'departure' and not (when.get('start') or re.search(
            r'月|還沒|未定|還不確定|没定|不確定|未確定|沒定|沒決定|沒想好|春天|夏天|秋天|冬天', text)):
        return ''
    if any(m.get('id') != last.get('id') for m in (context.get('buffered_questions') or []) if isinstance(m, dict)):
        return ''
    # Exempt prior enquiries, already-quoted conversations, and any open commercial issue.
    if profile.get('unresolved_needs') or (context.get('state') or {}).get('unresolved_needs'):
        return ''
    for m in history:
        content = m.get('content') or ''
        if m.get('direction') == 'incoming':
            if re.search(r'[價价費费錢钱]|[團团]期|日期|[幾几]號|有[團团]|哪天|哪[幾几]天|'
                         r'哪一[天日]|什[麼么][時时]候|[幾几][月日]|何[時时]|出[發发團团][時时][間间]|'
                         r'多少(?![人位天日])|多[貴贵]|可以出[發发]|名額|名额|空位|預算|预算|'
                         r'price|cost|how much|depart|availability|schedule|dates?', content, re.I):
                return ''
        elif (m.get('is_trip_quote') or m.get('quote_options') or
              (m.get('script_id') or '').startswith('price_') or
              re.search(r'(?:每[人位]|[團团][費费]|優惠價).{0,10}\d[,\d]{3,}|'
                        r'(?:核[價价]|報[價价]|查[詢询]?[團团]期).{0,26}[？?]', content)):
            return ''
    return topic


def planning_instruction(topic):
    if not topic:
        return ''
    next_step = ('保留原話的範圍。「至少九月」指最快九月，不能推論九月以後都可以、可成行或已選定當月。'
                 '未定就讓客人慢慢想。'
                 '還不知道人數且沒問過，可順口問幾位。'
                 if topic == 'departure' else
                 '簡單接住實際人數，省略房型及拼包團安排。剛問完月份和人數，換個輕鬆的旅行話題。')
    return ('本輪是客人回答上句，沒有待答的費用或團期問題。' + next_step +
            '依最近正在聊的行程自然接一句，最多補一個確實的新亮點，問一個容易回答的未知偏好即可。'
            '不要重講路線，不展開日期、出團規律、長假、費用或核價條件，不追問哪週哪天。'
            '不把未確認安排說成已確定。保留原選線和討論線。下次客人問價格或日期時再據實核實。')


def planning_excess(decision, topic):
    """One quality retry for plain text only. Never discard a validated answer on a second miss."""
    if not topic or decision.get('action') != 'reply' or decision.get('start_introduction'):
        return False
    parts = decision.get('messages') or []
    if any(m.get('script_id') or m.get('asset_keys') or m.get('quote_options') for m in parts):
        return False
    text = '\n'.join(m.get('text') or '' for m in parts if m.get('purpose') != 'contact_invitation')
    return bool(re.search(r'[核報报比漲涨加調调差][價价]|[價价]格|[團团][費费期]|[費费]用|'
                          r'淡旺季|長假|长假|連假|每[週周]|星期[一二三四五六日]|'
                          r'\d{1,2}[/／]\d{1,2}|哪[一個个]?[週周]|哪[一幾几]?天|[幾几]號', text)
                or (topic == 'departure' and re.search(r'月.{0,6}(?:都可以|都能|沒問題|可以走|可以安排)', text))
                or (topic == 'party' and re.search(r'幾月|几月|哪個月|幾位|幾人|[兩两二2]人一[房間间]|房型', text))
                or len(text) > 125)


def patch(src):
    return src.rstrip() + '\n\n\n' + '\n\n'.join(inspect.getsource(fn) for fn in
        (planning_answer, planning_instruction, planning_excess))
