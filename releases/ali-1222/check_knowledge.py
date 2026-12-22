"""Read-only 1.0 Ali checks. No send path or model client is invoked."""
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import patch


ALI = 'tibet_ali_15d'
QUESTIONS = (
    ('轉湖是什麼意思？', ('順時針', '誦經祈福')),
    ('到聖湖、神山要注意什麼？', ('不移瑪尼石', '本人同意')),
    ('報名前要問什麼？', ('交通', '供氧', '購物約定')),
    ('不是羊年，納木措還值得去嗎？', ('非羊年', '約4～5小時')),
    ('轉山只走兩天夠嗎？', ('52公里', '頭尾兩段接駁已含團費')),
    ('轉山哪一段最難？', ('約5,648米', '碎石陡坡', '導遊全程陪走')),
    ('轉山那晚住哪？有供氧嗎？', ('止熱寺多人間', '沒有供氧', '電動製氧機')),
    ('可以請馬或背夫嗎？', ('馬伕', '另議另付', '不抽成')),
    ('幾歲可以轉山？', ('兒童須先經醫師評估', '65～75歲', '75歲以上不建議轉山')),
    ('什麼季節轉山最好？', ('多雨', '封山', '10/10')),
    ('轉山會有高反嗎？', ('拉薩住2晚', '第7天', '不能預測個人高反')),
    ('羊年轉湖是什麼？', ('特別殊勝', '馬年', '不量化功德')),
    ('扎西半島走一圈算轉湖嗎？', ('1～2小時', '不算轉完整個納木措')),
    ('別家有羊年轉湖行程，你們有嗎？', ('比較別團分兩則', '不替別家下結論')),
    ('三大聖湖可以一次去嗎？', ('羊卓雍措、瑪旁雍措、納木措', '沒有徒步環湖')),
    ('瑪旁雍措可以轉湖嗎？', ('92公里', '至少3天')),
    ('納木措轉湖要多久？', ('200多公里', '徒步10天以上', '住帳篷')),
    ('什麼時候去最好？', ('5～10月', '季節不等於可售團期')),
    ('我想轉湖／轉山，但不想跟團？', ('請顧問核實人數', '別保證接團或套拼團價')),
    ('一團幾個人？', ('4人成團', '最多6位', '一車一位導遊')),
)


def question_context(bundle, question):
    customer = dict(direction='incoming', id='member-1', content=question)
    return dict(event='customer_message', route_variant=ALI, profile={}, state={}, skills=bundle,
                messages=[customer], buffered_questions=[customer])


def verify_topics(bundle, consultation):
    route = bundle['routes'][ALI]
    assert route['ali_supplement']['revision'] == '20261222-1'
    facts = {entry['id'].split('.')[-1]: entry['text'] for entry in route['facts']}
    for name in ('itinerary_overview', 'holy_lakes', 'kora'):
        assert facts[name] == route['groups'][name]['text'], name
    for name in ('daily_itinerary', 'fitness', 'kora'):
        assert all(detail in facts[name] for detail in ('13～14公里', '8～11公里', '約5,648米')), name
    assert '不動地釘' in facts['daily_itinerary']
    assert '沒有安排徒步繞湖' in facts['holy_lakes'] and '繞三大聖湖' not in facts['itinerary_overview']
    assert '10/10' in facts['seasons'] and '確認是否仍選這天再報價' in facts['seasons']
    assert '一車一位導遊' in facts['party_intake']
    assert '5,630' not in str(route) and '不動地丁' not in str(route)
    for question, details in QUESTIONS:
        task = consultation.task(question_context(bundle, question))
        assert all(w in task['instruction'] for w in details), question
    other = question_context(bundle, '海拔多高，怎麼安排住宿？')
    other['route_variant'] = 'tibet_overview_10d'
    assert not consultation.ali_advice(other)
    print('Ali: 20/20 FAQ retrieval, route overview, day facts, dates and non-Ali isolation passed', flush=True)


def verify_knowledge(bundle, consultation, runtime, snapshot, decision):
    """Replay automation run 18937 with its original reply, then a simulated repair."""
    verify_topics(bundle, consultation)
    x, original = deepcopy(snapshot), deepcopy(decision)
    x['skills'] = bundle
    assert x['event'] == 'customer_message'
    assert ALI in x['state']['completed_introductions']
    assert '尼泊爾' in (consultation.validation_error(deepcopy(original), x) or '')
    clean = deepcopy(original)
    clean['messages'] = [dict(question_topic='concern', text=(
        '想先挑好路線再找旅伴呀～您比較喜歡連著幾天在山裡走，還是一路看風景、穿插幾段健行呢？'))]
    assert not consultation.validation_error(deepcopy(clean), x)
    calls = []

    def respond(payload, *args, **kwargs):
        calls.append(str(payload['messages']))
        answer = (original, clean)[len(calls)-1]
        data = {'choices': [{'message': {'content': json.dumps(answer, ensure_ascii=False)}}], 'usage': {}}
        return SimpleNamespace(json=lambda: data, raise_for_status=lambda: None, extensions={})

    with patch.object(runtime, 'interpret', return_value=(None, [], None)), patch.object(
            runtime, '_post_with_deadline', respond):
        result, logs, _ = runtime.run_agent(deepcopy(x))
    assert len(calls) == 2 and any(l.get('status') == 'invalid_json' for l in logs)
    assert '阿里15天完整介紹已發' in calls[0] and '境外徒步產品' in calls[0]
    assert [m['text'] for m in result['messages']] == [clean['messages'][0]['text']]
    assert not result['start_introduction'] and result['profile'].get('party_size') == 1
    print('2359: delivered history, unsupported referral blocked, simulated repair and party size passed', flush=True)
