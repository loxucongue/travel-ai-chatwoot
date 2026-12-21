
def kora_service(route):
    # Change the initial caption and its matching fact together. Leave group
    # assets, safety, schedule, quoted exclusions and operator overrides intact.
    key = 'tibet_ali_15d.trekkers'
    group = route['groups'].get('trekkers')
    fact = next((f for f in route['facts'] if f['id'] == key), None)
    if not group or not fact or group['text'] != fact['text']:
        return
    care, sep, optional = fact['text'].partition('需要背夫或馬匹')
    if not sep or not care.startswith('導遊會照顧團員的行進狀況'):
        return
    caption = ('我們採用兩天精華轉山，拼團最多6位，導遊會全程陪走，前後照應每位團員的步調。'
               '途中若覺得不舒服，請馬上告訴導遊，我們會依現場狀況協助急救，必要時協助安排就醫。')
    group['text'] = fact['text'] = caption
    origin = fact.get('source_ref', '')
    fact['source_ref'] = '2026-12-20 業務確認：精華轉山與導遊陪走'
    route['facts'].append({'id':'tibet_ali_15d.optional_assistance',
        'text':'僅在詢問騎馬、背夫或相關費用時說明：' + sep + optional, 'source_ref':origin})
    route['guidance'] += ('\n轉山介紹以兩天精華路段和導遊陪走為主，不保證兩天走完全程或一定安全。'
                          '背夫、騎馬僅按需說明，正式報價保留另計項目。體能年齡依介紹完成流程了解，沉默輕互動先聊興趣。')

