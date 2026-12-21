
def kora_interest(context):
    profile = context.get('profile') or {}
    route = profile.get('discussion_route') or context.get('route_variant')
    return route == 'tibet_ali_15d' and route in context.get('skills', {}).get('routes', {})


def conversation_focus(context):
    focus = ('根據剛才的話題，先用一個具體亮點承接，再問客人喜歡什麼或想有怎樣的體驗。'
             '已表達的動機不用再問，不堆規格、不做資格審查。')
    if kora_interest(context):
        focus += ('本輪談岡仁波齊，用兩天精華轉山、拼團最多6位或導遊全程陪走擇一延伸。'
                  '動機未知可問「您想轉山，是為了朝聖，還是想近距離看看岡仁波齊呢？」'
                  '已知就順著興趣換個輕鬆問題。不要推斷信仰或記錄宗教身份。'
                  '本輪不是介紹完成事件，勿列里程、海拔、詢問爬山健走習慣或年齡。')
    return focus


def interaction_contract(decision, context):
    import re
    if not kora_interest(context) or decision.get('action') != 'reply':
        return
    for part in decision.get('messages', []):
        if re.search(r'[0-9０-９]\s*(?:公里|公尺|米|km)|(?:體能|体能|健走|爬山|運動|运动|登山).{0,10}(?:習慣|习惯)|(?:平常|平時|平时).{0,8}(?:健走|運動|运动|爬山|登山)|(?:幾歲|几岁|年齡|年龄|65歲|65岁)', part.get('text') or '', re.I):
            return '現在是沉默後的輕互動，請接續轉山體驗，改問一個尚未聊過的興趣問題，無合適話題可wait。'

