"""Assemble the 1.0 optional 15-minute interaction. No scheduling or delivery changes."""
import inspect


def _interaction_scope(context):
    """Use only catalog route IDs in instructions. A previous comparison isn't a switch."""
    profile = context.get('profile') or {}
    routes = (context.get('skills') or {}).get('routes') or {}
    selected = context.get('route_variant')
    discussion = profile.get('discussion_route')
    current = selected if isinstance(selected, str) and selected in routes else '未確認'
    topic = discussion if isinstance(discussion, str) and discussion in routes else '無可用討論線'
    return (f'原選線 route_variant={current}，既有討論線 discussion_route={topic}。'
            '討論過另一條線不代表客人已換線。順著最近實際聊的景點或體驗問偏好，'
            '不替客人做決定、不再推薦或比較。話題不確定就問不限定線路的旅行喜好。')


def _recent_party_reply(context):
    """Read the latest public turn only. Never infer or persist a party size here."""
    import re
    latest = next((m for m in reversed(context.get('messages') or [])
                   if m.get('direction') == 'incoming' and not m.get('private')), {})
    evidence = (context.get('profile') or {}).get('_party_evidence') or {}
    if (isinstance(evidence, dict) and latest.get('id')
            and evidence.get('message_id') == latest['id'] and evidence.get('kind') == 'actual'):
        return True
    return bool(re.fullmatch(r'\s*(?:[1-9１-９][0-9０-９]?|[一二兩两三四五六七八九十])\s*(?:個|个)?[人位][。！!~～\s]*',
                             latest.get('content') or ''))


def _interaction_format():
    return ('只輸出決策 JSON。route_choice=unchanged，省略 route_variant、profile 和時間設定。'
            '只可 action=reply，messages 僅一項，只填 text，100字以內的一個新問題，以問號結尾。'
            '或 action=wait，messages=[]。不附話術、圖片、素材、報價、邀聯或介紹。')


def repair_hint(context):
    if context.get('event') != 'interaction_due':
        return ''
    return ('上一稿未送出。這次只修正15分鐘輕互動，捨棄上一稿的轉薦、交接和附加動作。'
            + _interaction_scope(context) + _interaction_format()
            + '沒有合適新問題就輸出 {"action":"wait","messages":[]}。')


def task(context):
    if context.get('event') != 'interaction_due':
        return None
    focus = ('剛回覆人數，不再追問幾位、月份或團期，別回到價格。改聊旅行偏好。'
             if _recent_party_reply(context) else '')
    return {'kind': 'conversation_reengagement', 'instruction': (
        '回答後沉默15分鐘的一次輕互動。沒有新發言，前面的問答只供承接，勿再答一次。'
        '已問未答、已邀聯或客人說考慮、討論、晚點聊，仍可問別的輕鬆問題。'
        '明確拒絕再聯絡、約定聯絡時間、醫療待評估或沒有合適新問題就wait。'
        '只願原平台聊仍可問偏好，切勿請客人換平台或留資料。'
        '已知、未定、拒答或問過的內容不重問，不因語言推定身份。'
        '不查價、不列團期、不索取聯絡方式、不改資料或下次時間，不佔每日洗單額度。'
        + _interaction_scope(context) + conversation_focus(context) + focus + _interaction_format())}


def _interaction_output_error(decision, context):
    """wait must be silent. The worker builds a plan from every nonempty message."""
    import re
    from app.reception_v3.seasonal_quotes import contains_trip_quote
    messages = decision.get('messages') or []
    if (decision.get('route_choice', 'unchanged') != 'unchanged'
            or decision.get('route_variant') not in (None, '', context.get('route_variant'))
            or any(v != (context.get('profile') or {}).get(k)
                   for k, v in (decision.get('profile') or {}).items()
                   if k in ('discussion_route', 'peach_preference', 'everest_preference', 'altitude_concern'))):
        return '沉默輕互動只承接原話題，route_choice=unchanged，不改選線、討論線或偏好。'
    if decision.get('action') == 'wait':
        if messages:
            return 'wait 必須是 messages=[]，不附任何文字或素材。'
        return
    state = context.get('state') or {}
    if not eligible(state, context.get('profile') or {}) or state.get('interaction_appointment'):
        return '本輪不符合互動條件，只能wait，messages=[]。'
    if len(messages) != 1:
        return _interaction_format()
    part = messages[0]
    text = (part.get('text') or '').strip()
    if (not text or not re.fullmatch(r'[^？?]*[^？?\s][？?]+', text)
            or part.get('is_trip_quote') or part.get('material_rule_id')
            or part.get('alternative_offer_route') or decision.get('notify_contact')
            or decision.get('opt_out')):
        return _interaction_format()
    # The worker sends text, even if a model omitted purpose or is_trip_quote.
    if contains_trip_quote(text) or re.search(
            r'(?<![a-z])(?:line|whats\s*app|wechat|e-?mail|qr\s*code)(?![a-z])'
            r'|微信|[聯联][絡络繫系]方式|二[維维][碼码]|信箱|[郵邮]箱', text, re.I):
        return '輕互動不詢問聯絡資料或列價格。只問一個旅行偏好，沒有合適話題就wait。'
    if _recent_party_reply(context) and part.get('question_topic') in ('party', 'departure'):
        return '剛回答人數，不追問人數和日期，改問一個新偏好或wait。'


def patch(src):
    start = src.index('def task(context):')
    end = src.index('def delivery_allowed(', start)
    if 'def _interaction_scope(' in src or src.count('def task(context):') != 1:
        raise ValueError('unexpected interaction task')
    anchor = '    error = interaction_contract(decision, context)'
    if src.count(anchor) != 1:
        raise ValueError('unexpected interaction validation')
    functions = (_interaction_scope, _recent_party_reply, _interaction_format, repair_hint,
                 task, _interaction_output_error)
    new = ''.join(inspect.getsource(fn) + '\n\n' for fn in functions)
    result = src[:start] + new + src[end:]
    return result.replace(anchor, '    error = _interaction_output_error(decision, context) or interaction_contract(decision, context)')
