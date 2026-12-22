
def enrich_ali(route, digest):
    """Edit a compiled copy. The package, price scripts and assets stay intact."""
    facts = {f['id']: f for f in route['facts']}
    if 'tibet_ali_15d.kora' not in facts:
        # Some isolated tests use a minimal route with no published facts.
        return
    mountain = 'https://china2go.com/kailash-kora-2-days/'
    lake = 'https://china2go.com/namtso-sheep-year-kora-2027/'
    route['ali_supplement'] = {
        'revision': '20261222-1', 'digest': digest,
        'sources': ['阿里轉山線・補充知識庫（2026-12-22）', mountain, lake],
    }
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
           '4～5位不自動當包團。6位（含）以上或明確包團走獨立團流程，日期與路線由顧問核對。'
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
    route['routing_guidance'] += (
        '羊年轉湖、繞湖先分清完整徒步或到湖邊，單問文化不代表選線。'
        '走完整圈、想多日徒步或指定天數請顧問規劃；薩普神山＋納木措8天不套現有8天線。')
