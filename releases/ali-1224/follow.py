"""Add Ali-only outreach evidence and guidance to the 1.0 worker overlay."""
import inspect


def _ali_button_touch(context, incoming):
    """All visible public inputs must be Ali buttons; never suppress a reply to a customer."""
    state = context.get('state') or {}
    return (context.get('event') in ('silence_due', 'interaction_due')
            and context.get('route_variant') == _ALI
            and ((context.get('profile') or {}).get('discussion_route') or _ALI) == _ALI
            and not any(state.get(k) for k in ('human_followup', 'post_quote_pending', 'lead_assist'))
            and not context.get('buffered_questions') and incoming
            and all(_ali_ad_title(m.get('content'), context['skills']['routes']) for m in incoming))


def _ali_button_error(decision, context):
    if not context.get('ali_button_touch') or decision.get('action') != 'reply':
        return
    import unicodedata
    for m in decision.get('messages', []):
        text = re.sub(r'\s+', '', unicodedata.normalize('NFKC', m.get('text') or ''))
        if (m.get('is_trip_quote') or m.get('quote_options') or (m.get('script_id') or '').startswith('price')
                or re.search(r'(?:\d|[一二三四五六七八九十])月|\d/\d|每[個个]?月(?:的)?(?:10|十)[日號号]', text)):
            return ('客人只點過阿里行程按鈕，月份是廣告標題。不要帶出月份、日期或價格。'
                    '可分享一個行程亮點，或只問尚未問過的新問題，沒有合適內容可wait。')


def _ali_quote_this_turn(context):
    """Delivery evidence survives the intervening five-minute invitation."""
    if (context.get('event') != 'interaction_due' or context.get('route_variant') != 'tibet_ali_15d'
            or not kora_interest(context)):
        return False
    import re
    for m in reversed(context.get('messages', [])):
        if m.get('private'):
            continue
        if m.get('direction') == 'incoming':
            break
        if (m.get('direction') != 'outgoing' or m.get('status') not in DELIVERED
                or m.get('contact_invitation') or not m.get('post_quote_minutes')):
            continue
        if m.get('route_variant') and m['route_variant'] != context['route_variant']:
            return False
        text = re.sub(r'[\s,，]', '', m.get('content') or '')
        return bool(re.search(r'(?:人民[幣币]|[¥￥]|RMB|CNY)\d{4,}|\d{4,}(?:元|/人|／人)', text, re.I))
    return False


def _ali_quote_focus():
    return ('本輪剛報過阿里團費。讓客人知道費用花在哪，挑一個具體服務講好處，例如最多6人讓導遊能照顧每位，'
            '或文布南村的藏式莊園有供氧，或團費已含兩段轉山接駁可省體力。'
            '只說有依據的住宿安排，不保證全程供氧或衛浴條件。'
            '最後只問一個新問題，例如是否第一次去西藏。問過或已知就換話題。勿再列日期、金額或索取聯絡方式。')


def _ali_value_error(decision):
    import re
    text = ''.join(m.get('text') or '' for m in decision.get('messages', []))
    if (len(re.findall(r'[？?]+', text)) != 1
            or re.search(r'蹲[廁厕]|(?:全程|每[一晚家間间]|全部|保[證证]).{0,7}供氧|'
                         r'(?:酒店|住宿|飯店|饭店)(?:也|更)?都.{0,3}供氧|\d\s*/\s*\d|[¥￥]\s*\d', text)):
        return ('阿里剛報價，選一個已核實的服務優點，再問一個未問過的小問題。'
                '不重列團期或團費，不保證供氧、衛浴條件，無合適新問題可wait。')


def patch(files: dict[str, str]):
    def edit(src, before, after):
        if src.count(before) != 1:
            raise ValueError('Unexpected Ali follow-up base: ' + before)
        return src.replace(before, after)

    def extend(src, *helpers):
        return src.rstrip() + '\n\n\n' + '\n\n'.join(inspect.getsource(helper) for helper in helpers)

    key = 'reception_v3/consultation.py'
    src = edit(files[key], "    return result\n\n\ndef explicit_size(quote):", """    if _ali_button_touch(context, incoming):
        result['ali_button_touch'] = True
        result['date_source_instruction'] += (
            '客人只點過阿里廣告按鈕。這次主動跟進不說客人選了月份，不列團期或價格。'
            '可以分享還沒談過的阿里亮點，若月份尚未問過，只需問想幾月出發。')
    return result


def explicit_size(quote):""")
    src = edit(src, '    ali_intro_contract(decision, context)\n', """    ali_intro_contract(decision, context)
    error = _ali_button_error(decision, context)
    if error:
        return error
""")
    files[key] = extend(src, _ali_button_touch, _ali_button_error)
    key = 'reception_v3/interaction_followup.py'
    src = edit(files[key], 'def conversation_focus(context):\n', """def conversation_focus(context):
    if _ali_quote_this_turn(context):
        return _ali_quote_focus()
""")
    src = edit(src, '    return interaction_contract(decision, context)', """    error = interaction_contract(decision, context)
    if not error and decision.get('action') == 'reply' and _ali_quote_this_turn(context):
        return _ali_value_error(decision)
    return error""")
    files[key] = extend(src, _ali_quote_this_turn, _ali_quote_focus, _ali_value_error)
