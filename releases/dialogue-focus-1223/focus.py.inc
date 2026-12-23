def _ali_ad_title(text, routes):
    """Recognize the two published 15-day ad headings, not free-form dates."""
    if _ALI not in routes:
        return False
    import unicodedata
    compact = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text or ''))
    return bool(re.fullmatch(
        r'(?:20\d{2}年)?(?:0?[1-9]|1[0-2])月?[~–—至到-](?:0?[1-9]|1[0-2])月'
        r'(?:【阿里大[環环][線线]\+[轉转]山15[日天]】|「阿里[轉转]山\+北中[線线]15[日天]」)', compact))


def reply_focus(context):
    """Optional guidance; never suppress a tool, force a reply or change state."""
    if context.get('event') != 'customer_message':
        return ''
    understanding = context.get('route_understanding') or {}
    travel = understanding.get('travel_time') or {}
    prior = next((m for m in reversed(context.get('messages', []))
                  if m.get('direction') == 'outgoing' and not m.get('private')
                  and m.get('status') in DELIVERED and m.get('content')), {})
    hints = []
    if (prior and understanding.get('has_question') is False
            and not understanding.get('answer_topics') and travel.get('task') == 'none'
            and not travel.get('quote_party_sizes') and not travel.get('available_days')
            and understanding.get('intent') in ('other', 'inquire', 'acknowledge')):
        if ((travel.get('start') or prior.get('question_topic') == 'departure')
                and travel.get('date_scope') in ('departure_window', 'unspecified')):
            hints.append('若只是回答何時想去，且屬尚未涵蓋的未來一季，優先按提早規劃接待，'
                         '不套用未開放團期流程。肯定提早安排，按季節推薦一條參考行程和一兩個亮點即可。'
                         '不查價、不承諾，不論是否留資都別提舊日期、尚未公布或費用。'
                         '若適合邀聯可方便後續一起規劃，已邀、已留或拒絕就不再邀。')
        elif not travel.get('start') and prior.get('question_topic') in (None, '', 'concern') and (
                prior.get('question_topic') == 'concern' or '?' in prior['content'] or '？' in prior['content']):
            hints.append('若客人只是在回答上句的動機或偏好，先順著新興趣聊一個體驗，最多追問一件相關的事。'
                         '不回頭查團期、列日期或重問人數。')
    if _ali_scope(context):
        hints.append('若在談想去阿里的動機，聊湖泊或村落，可問是否也想轉山，不預設參加或拒絕。'
                     '只玩阿里或有人不轉山時，先承接想看什麼，例如文布南村旁的當惹雍措，'
                     '再說可請顧問核實玩法。從風景切入，不從公佈版本、標準團或限制說起。'
                     '依訂製規則缺資料只補問一項，天數和總人數均已確認則靜默交接。'
                     '不把部分團員加上自己推算為總人數，產品天數也不是客人已定天數。'
                     '景點僅介紹原線亮點，沒有獲准的不轉山替代日程，不能替不走的人安排去處或接送。'
                     '未問不提團期和費用，不承諾分開活動、特殊拼團或套用標準團價。')
    if not hints:
        return ''
    return ('本輪或前文仍待回答的問題優先，補齊條件後照常核對並回答團期或報價。'
            + ''.join(hints))


def _unlisted_split_error(decision, context):
    """Reuse the existing one-repair contract for explicit, unpublished split plans."""
    if context.get('event') != 'customer_message' or decision.get('action') != 'reply':
        return
    question = _ali_scope(context)
    if not re.search(r'不(?:想|用|要|去|打算|方便|參加|参加)?[轉转]山|不想走[那這这]?[兩两2]天', question):
        return
    for part in decision.get('messages', []):
        for sentence in re.findall(r'[^。！？!?\n]+[。！？!?]?', part.get('text') or ''):
            if sentence.endswith(('?', '？')):
                continue
            for clause in re.split(r'[，,；;]', sentence):
                if re.search(r'能否|可否|是否|能不能|可不可以|不(?:能|可|會|会|安排|保[證证])|無法|无法|不確定|不确定', clause):
                    continue
                if re.search(r'(?:可以|可|會|会|安排)(?:先|另外|直接|自行|讓大家|让大家)?'
                             r'(?:留在塔[欽钦]|在塔[欽钦]等|分[開开]行[動动]|分[開开]走|'
                             r'(?:由|請|请|讓|让)?司[機机](?:另外|單獨|单独)?[帶带載载])', clause):
                    return ('不轉山的替代活動與接送未核准。不要指定留在何處、分開走或司機帶遊。'
                            '可介紹原線湖景，分組需求交顧問核實。')
