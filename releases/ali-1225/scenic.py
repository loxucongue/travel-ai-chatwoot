"""Scoped catalog advice for the existing 1.0 reply prompt."""
import inspect


def _scenic_advice(context):
    """Supply planning facts, never classify a booking or change the selected route."""
    import unicodedata
    u = context.get('route_understanding') or {}
    if (context.get('event') != 'customer_message' or u.get('selected_route')
            or u.get('intent') in ('select', 'decline', 'acknowledge', 'ambiguous')):
        return ''
    pending = context.get('buffered_questions') or []
    if not pending:
        pending = [m for m in context.get('messages', []) if not m.get('private')
                   and m.get('direction') == 'incoming'][-1:]
    # The adviser may have mentioned a road earlier. Only the customer's current
    # merged turn can retrieve the facts below, not a previous suggestion or a note.
    text = '\n'.join(m.get('content') or '' for m in pending
                     if not m.get('private') and m.get('direction', 'incoming') == 'incoming')
    text = unicodedata.normalize('NFKC', text).strip()
    if not text:
        return ''
    skills = context.get('skills') or {}
    routes = skills.get('routes') or {}
    routing = skills.get('routing') or {}
    travel = u.get('travel_time') or {}
    road = re.search(r'川藏(?:南[線线]|[線线]|公路)|(?<![a-z0-9])(?:g\s*)?318(?![a-z0-9]|[元塊块]|公里)', text, re.I)
    if not road:
        if (routing.get('outside_catalog_action') == 'consult_advisor'
                and u.get('intent') in ('inquire', 'compare') and not u.get('discussed_routes')
                and u.get('has_question') and u.get('answer_topics') == ['itinerary']
                and travel.get('task', 'none') == 'none'):
            return ('僅當客人確實問到目錄外的走法，先回應想怎麼玩，簡短說明可請顧問核實的部分。'
                    '若客人願意比較，且有符合假期與偏好的已啟用行程，只舉一條並解釋相符之處。'
                    '尊重指定路線，不憑空承諾。單純詢問有沒有行程先答疑，別急著邀聯。')
        return ''
    if not any(k.startswith(('tibet_', 'peach_')) for k in routes):
        return ''
    if travel.get('task') in ('check_actual_connections', 'explain_connections'):
        return ''
    if not re.search(r'川藏|成都|四川|[進进入]藏', text):
        if re.fullmatch(r'(?:[gG]\s*)?318(?:國道|国道|公路)?[？?。!！]*', text):
            return '若只提318而前文也不清楚，只問是想從四川一路進藏，還是想看原行程途經的路段。'
        return ''
    hint = ('僅用於從四川走318川藏線進藏的詢問。若只問原行程途經路段、轉機或已放棄這個想法，'
            '直接答當前問題，不帶出以下方案。'
            '問整段走法時，簡短說常規拼團沒有從四川一路走318進藏，4位以上可以討論規劃包團。'
            '人數是規劃條件，勿當成客人已確認的人數。只問有沒有時別展開航班、日期、費用。可行性請顧問核實，不套其他線報價，'
            '不承諾成行，不貶低318或臆測路況、天氣。')
    days = travel.get('available_days') or (context.get('profile') or {}).get('trip_days')
    if (_ALI in routes and _ALI in routing.get('enabled_route_variants', routes)
            and not (isinstance(days, (int, float)) and 0 < days < 15)):
        hint += ('若指定只走318、時間不夠或不想換線，就只談原需求。'
                 '若明說喜歡沿途停靠看風景，回答包團條件後，接著主動給一個具體比較，別只反問偏好。'
                 '例「喜歡一路停下來看景的話，也推薦您看看阿里環線15天，沿途有一座座高原湖泊，還會走進文布南村。」'
                 '這是另一條路線，不能代替客人選線或啟動整套介紹。')
    return hint + ('單純問有沒有行程，先不索取聯絡方式，最多問一個尚未知的偏好，例如是想走318本身還是喜歡沿途看景。'
                   '若已要求顧問或符合訂製交接，照既有流程。已留資或拒聯不再邀。')


def patch(files):
    name = 'reception_v3/consultation.py'
    source = files[name]
    anchor = '    hints = []\n    if (prior and understanding.get(\'has_question\') is False'
    if source.count(anchor) != 1:
        raise ValueError('Unexpected reply_focus anchor')
    source = source.replace(anchor, """    scenic = _scenic_advice(context)
    hints = [scenic] if scenic else []
    if (prior and understanding.get('has_question') is False""")
    files[name] = source.rstrip() + '\n\n\n' + inspect.getsource(_scenic_advice)
