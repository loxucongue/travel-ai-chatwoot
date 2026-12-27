"""Reviewed Ali facts and optional, scoped consultation notes from 2026-12-22."""
from hashlib import sha256
import json
import re

# 2026-12-22 Ali supplement. Search keys retrieve short reference notes.
# They never select a product, decide intent, set a profile or trigger a send.
# Origins: consultation team's 2026-12-22 阿里轉山線補充知識庫, with
# https://china2go.com/kailash-kora-2-days/ and
# https://china2go.com/namtso-sheep-year-kora-2027/. Current route terms
# override article season summaries. No article text in the global prompt.
_ALI = 'tibet_ali_15d'

_ALI_TOPICS = (
    (r'羊年|[馬马猴]年|本命年|功德|[轉转][湖經经]|朝[聖圣]|祈福|[傳传][說说]',
     '藏族信眾相信馬年轉岡仁波齊、羊年轉納木措特別殊勝，不量化功德。藏曆馬年到2027年2月初藏曆新年結束，'
     '當年5～10月已是羊年，仍可轉山。猴年有轉日沃齊森林習俗。相傳羊年諸佛菩薩聚於納木措，念青唐古拉山與納木措是神仙眷侶。'
     '轉湖沿湖順時針繞一圈誦經祈福，繞大昭寺八廓街、布達拉宮也是轉經。傳說用「相傳」，不推斷客人信仰。'),
    (r'羊年|[轉转環环繞绕]湖|[納纳]木[措错錯]|扎西半[島岛]|三大[聖圣]湖|走[一整]圈|薩普|萨普',
     '扎西半島一圈約1～2小時，是湖邊步道，不算轉完整個納木措。納木措環湖200多公里，通常徒步10天以上、住帳篷，補給少。'
     '阿里15天走訪羊卓雍措、瑪旁雍措、納木措三大聖湖湖邊，沒有徒步環湖。只問地名可先澄清，意向未知問想完整繞湖還是到湖邊感受。'
     '比較別團可說明兩種走法，建議核對路線、天數與住宿，不替別家下結論。完整繞湖走訂製。'),
    (r'磕[長长]頭|磕[長长]头|大[禮礼]拜',
     '磕長頭繞納木措一圈可能要一個多月。'),
    (r'[納纳]木[措错錯]|扎西半[島岛]|[瑪玛]旁|[馬马]旁|三大[聖圣]湖|[轉转環环繞绕]湖|薩普|萨普',
     '納木措又稱天湖，在當雄，海拔約4,718米，拉薩往北車程約4～5小時，非羊年也值得去，適合沿途停留。'
     '瑪旁雍措一圈約92公里，徒步至少3天。薩普神山＋納木措8天需顧問核實，不套其他8天產品或自行報價。'),
    (r'[禮礼][儀仪節节貌]|注意|禁忌|[瑪玛]尼|[經经]幡|拍[攝摄人照]|[聖圣]湖.*可以',
     '隨當地朝聖者順時針走，尊重經幡、不移瑪尼石、不走進湖裡。拍朝聖者要先徵得本人同意。'),
    (r'精[華华]|[轉转]山|第[七八78][天日]|[dD][78](?!\d)|接[駁驳]|[頭头]尾|路段|[埡垭]口|山口|最[難难]|最高海拔|不[動动]地|塔[欽钦]',
     '傳統徒步一圈約52公里、通常3天。精華轉山保留北壁與山口，頭尾兩段接駁已含團費。'
     '轉山第一天（全程第7天）塔欽接駁到經幡廣場約15分鐘，緩坡走到止熱寺，約13～14公里、4～5小時。'
     '轉山第二天（全程第8天）翻越約5,648米的卓瑪拉山口，碎石陡坡最吃力，至不動地釘約8～11公里、約5小時。'
     '再接駁約40～50分鐘回塔欽，省最後約10公里平路。徒步導遊全程陪走，不是兩天徒步走完52公里。'),
    (r'止[熱热]寺|房|住宿|住哪|住在|供氧|[製制]氧|氧氣|氧气|北壁|日出|日照金山|睡',
     '第7晚住止熱寺多人間，設施簡單、沒有供氧，當地可詢租小型電動製氧機。天晴清晨有機會看北壁日照金山，不保證。'
     '第8晚回塔欽住供氧酒店。'),
    (r'[騎骑]|[馬马](?!年|來|来|上|路)|[犛牦]牛|背[伕夫]|挑[伕夫]|行李|[馱驮][運运]|[負负]重|[會会]很累|走不[動动]',
     '馬匹需另請一位馬伕，犛牛可幾人合請，背夫適合輕行李。導遊可協助溝通，當地另議另付，我們不抽成，不能保證全程可騎。'),
    (r'走不|走[沒没]完|不舒服|不[適适]|救援|救[護护]|急救|[撑撐]不|[撤退]回|下山',
     '途中不適請即時告知導遊，不勉強趕路。可依現場狀況協助安排救援車（費用自付），'
     '山下工作人員接手照顧，必要時協助就醫。不保證救援時效。'),
    (r'高反|高[山原][症反]|[適适][應应]|[長长][輩辈]|老人|[歲岁]|孩子|[兒儿]童|小朋友|小孩|年[齡龄]|[體体]能|身[體体]',
     '先在拉薩住2晚，經日喀則、珠峰、薩嘎到塔欽，第7天才開始轉山。車上供氧，止熱寺一晚無供氧。'
     '不能預測個人高反或保證安全。兒童須先經醫師評估，65～75歲建議先諮詢醫師，75歲以上不建議轉山，可了解不轉山選擇。'),
    (r'季[節节]|[幾几]月|[時时]候|月份|冬天|天[氣气]|下雪|封山|雨季|出[發发]好|[節节]日|[薩萨]嘎[達达]瓦',
     '通常5～10月可考慮轉山，冬天易封山。5～6月偏冷、薩嘎達瓦節朝聖者多，7～8月多雨，9月通常較晴，10月可能提前封山。'
     '季節不等於可售團期，依核價工具和既有5/10、10/10條件。'),
    (r'[幾几][個个]?[人位]|多少[人位]|[團团].{0,3}[大小]|人[數数]|[導导][遊游]|陪走|外包|[報报]名前|[購购]物',
     '阿里15天拼團4人成團、最多6位，一車一位導遊，轉山前後照應每位團員。自家導遊與司機，不外包。'
     '報名前可核對湖邊走訪或徒步環湖、交通、適應時間、供氧、團體人數和購物約定，按問題挑重點。'),
    (r'徒步|健行|爬山|[連连][續续]|尼泊[爾尔]|[訂订定客][製制做]|自由行|不[跟想].{0,3}[團团]|[轉转環环繞绕]湖|走[一整]圈|不[轉转]山',
     '想多走幾天、全程徒步或指定天數，先了解想怎麼走。標準團以兩天轉山為主，其他景點也可能步行。'
     '完整轉湖或另行規劃請顧問核實人數、天數、補給和住宿，別保證接團或套拼團價。'
     '不足4位仍可了解，已知天數人數依訂製規則交接。'),
)


def _ali_scope(context):
    """Retrieve supporting material only. No customer history is rewritten."""
    bundle = context.get('skills') or {}
    if bundle.get('market') or not bundle.get('routes', {}).get(_ALI, {}).get('ali_supplement'):
        return ''
    event = context.get('event')
    pending = context.get('buffered_questions') or []
    if event not in ('customer_message', 'introduction_completed') or (
            event == 'introduction_completed' and not pending):
        return ''
    latest = [m for m in pending if isinstance(m, dict) and not m.get('private')
              and m.get('direction', 'incoming') == 'incoming']
    if not pending:
        latest = [m for m in context.get('messages', []) if m.get('direction') == 'incoming'
                  and not m.get('private')][-1:]
    question = '\n'.join((m.get('content') or '') for m in latest
                         if not m.get('private') and m.get('direction','incoming') == 'incoming')
    understanding = context.get('route_understanding') or {}
    routes = understanding.get('discussed_routes') or []
    selected = understanding.get('selected_route')
    if selected and selected != _ALI:
        return ''
    primary = (selected or context.get('inquiry_route') or
               (context.get('profile') or {}).get('discussion_route') or context.get('route_variant'))
    if primary == _ALI or _ALI in routes:
        return question
    if not primary and re.search(
            r'羊年|[轉转環环繞绕]湖|扎西半[島岛]|[納纳]木[措错錯]|[岡冈]仁波[齊齐]|[薩萨]普神山|[轉转]山', question):
        return question
    return ''


def advice(context):
    question = _ali_scope(context)
    if not question:
        return ''
    complete = _ALI in ((context.get('state') or {}).get('completed_introductions') or [])
    advice = []
    if complete:
        advice.append('阿里15天完整介紹已發。承接最新需求，不再以「目前只開放這條」或重報里程開場。'
                      '已問過的天數、人數別換句重問。比較玩法時從客人想看的風景或偏好的體驗談起。')
    if re.search('尼泊[爾尔]|Nepal|境外|國外|国外|[轉转]介', question, re.I):
        advice.append('目前沒有境外徒步產品或合作轉介的依據。比較目的地時可以先聊想要的徒步節奏，不替境外行程承諾服務。')
    # A short follow-up like "那費用呢" can concern the previous topic.
    # Never infer intent from a prior AI message or from private notes.
    if len(question) < 15 and re.search(r'那|這|这|[它他]們|[費费]用呢|多少[錢钱]呢', question):
        earlier = [m for m in context.get('messages', []) if m.get('direction') == 'incoming'
                   and not m.get('private') and m.get('content') and m['content'] not in question]
        if earlier:
            question += '\n' + earlier[-1]['content'][-120:]
    notes = [text for search, text in _ALI_TOPICS if re.search(search, question)]
    if notes:
        advice.append('阿里補充資料（依本輪需要選用，不視為已選線，僅答所問）：' + '\n'.join(notes))
    return '\n' + '\n'.join(advice) if advice else ''


def claim_error(decision, context):
    # Use the existing single repair step for an unsupported referral, not
    # for tone, phrasing, a customer's question or a refusal to refer.
    if decision.get('action') != 'reply':
        return None
    text = '\n'.join((m.get('text') or '') for m in decision.get('messages', []))
    if not re.search(r'[轉转]介|合作[夥伙]伴|合作旅行社', text):
        return None
    question = _ali_scope(context)
    if not question or not re.search('尼泊[爾尔]|Nepal', question + text, re.I):
        return None
    # Require a positive first-person offer. Named internal advisers are
    # outside this boundary, even in a comparison with Nepal.
    if re.search(r'(?:我[們们]?|本公司)(?:在尼泊[爾尔])?(?:也|都)?(?:可(?:以)?|能|[會会]|[願愿]意|有)'
                 r'(?:[為为幫帮替]您|[協协]助|安排|提供|聯繫|联系|介[紹绍]|推[薦荐]|在?尼泊[爾尔]|[當当]地|的|[給给]您)*'
                 r'(?:合作(?:[夥伙]伴|旅行社)(?![嗎吗])|[轉转]介(?=[給给到]?(?:尼泊[爾尔]|合作|[當当]地)|[喔哦呀～ ]*(?:$|[，。！；,\n])))', text):
        return '未提供尼泊爾合作轉介服務依據。請保留對客人實際需求的回答，從希望的徒步安排了解需求，不承諾轉介。'


# Pin only the reviewed originals. New business copy takes precedence over this
# supplement, even if the package version did not change after an operator edit.
_ORIGINAL = {
    'itinerary_overview': '5e1b4b077b87859f0171c528af3a3d66f18a5ecec733cbae70ba3ff8cbe13247',
    'holy_lakes': '8f3d56636f1de9cbac776a7480219a1352ff8ca087ea11b957560efde198296d',
    'kora': '8447d7938dfb00512197a35546e82e6c689bf198ad545bdb86e87dfa8d2290fb',
    'daily_itinerary': '3ae3dff68ed3639205679fad388947a0bb71a8a898eb48634a717b22ee090a68',
    'fitness': '365bb53ed1299cf9f5a58fa069bab027f1374dfa62e71458892e309f2fbfcf6d',
    'party_intake': '912083719a596a74a937edafe6dde7d1595c133fdf3d3bb72a4d6f8ee1a9124b',
}
_DIGEST = sha256(json.dumps(_ALI_TOPICS, ensure_ascii=False).encode()).hexdigest()


def enrich(route):
    """Edit a compiled copy. The package, price scripts and assets stay intact."""
    facts = {f['id']: f for f in route['facts']}
    for key, digest in _ORIGINAL.items():
        text = facts.get(f'{_ALI}.{key}', {}).get('text', '')
        group = route.get('groups', {}).get(key)
        if sha256(text.encode()).hexdigest() != digest or (group and group.get('text') != text):
            return
    mountain = 'https://china2go.com/kailash-kora-2-days/'
    lake = 'https://china2go.com/namtso-sheep-year-kora-2027/'
    route['ali_supplement'] = {
        'revision': '20261222-1', 'digest': _DIGEST,
        'sources': ['阿里轉山線・補充知識庫（2026-12-22）', mountain, lake],
    }
    # Entry titles in releases/ali-1222/test_intro.py and
    # releases/recovery-1223/test_parity.py. The ad season belongs to the
    # offer, never to the customer's calendar. Keep operator aliases intact.
    route['advertising_titles'] = list(dict.fromkeys([
        *route.get('advertising_titles', []), '6～9月阿里大環線轉山15日', '6~9月「阿里轉山+北中線15日」',
        '6～9月阿里大环线转山15日', '6~9月「阿里转山+北中线15日」',
    ]))
    first, second, height = '13～14公里', '8～11公里', '約5,648米'

    def revise(key, text, origin=mountain):
        item = facts['tibet_ali_15d.' + key]
        group = route['groups'].get(key)
        if group and group.get('text') == item['text']:
            group['text'] = text
        item['text'] = text
        item['source_ref'] = (item.get('source_ref', '') + ' / 2026-12-22 補充 ' + origin).strip()

    opening = facts['tibet_ali_15d.itinerary_overview']['text']
    revise('itinerary_overview', opening.replace('繞三大聖湖', '走訪三大聖湖'), lake)
    revise('holy_lakes', '2027年藏曆羊年，當地信眾特別重視轉湖祈福～'
           '這趟會到羊卓雍措、瑪旁雍措和納木措三大聖湖湖邊看風景，沒有安排徒步繞湖一整圈。', lake)
    revise('kora', f'精華轉山安排在行程第7、8天。轉山第一天約{first}到止熱寺，第二天約{second}，'
           f'會翻越海拔{height}的卓瑪拉山口。頭尾兩段接駁都含在團費裡，山口那段仍需要體力準備喔～')
    revise('party_intake', '問團體規模時說明拼團4人成團、每團最多6人，一車一位導遊，轉山時前後照應大家。'
           '6位仍在拼團上限內，超過6位須另核安排及費用。人數達顧問核對門檻不代表已選包團。'
           '訂製客不足4位也可了解需求。', '阿里轉山線補充知識庫「一團幾個人」')
    itinerary = facts['tibet_ali_15d.daily_itinerary']['text']
    revise('daily_itinerary', itinerary.replace('徒步約13公里', f'徒步約{first}（約4～5小時）')
           .replace('神山北壁日出', '天晴有機會看神山北壁日出')
           .replace('卓瑪拉山口5,630米', '卓瑪拉山口' + height)
           .replace('不動地丁', '不動地釘')
           .replace('徒步約11公里', f'徒步約{second}（約5小時）'))
    revise('fitness', facts['tibet_ali_15d.fitness']['text'].replace(
        '兩天徒步共約24公里、最高5,630米。', f'兩天分別約{first}、{second}，最高{height}。'
        '兒童須先由醫師評估，65～75歲建議先諮詢醫師，75歲以上不建議轉山。'))
    route['routing_guidance'] = route.get('routing_guidance', '') + (
        '羊年轉湖、繞湖先分清完整徒步或到湖邊，單問文化不代表選線。'
        '走完整圈、想多日徒步或指定天數請顧問規劃；薩普神山＋納木措8天不套現有8天線。')
