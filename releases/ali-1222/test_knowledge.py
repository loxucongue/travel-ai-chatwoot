"""Portable tests using tracked Ali package and the exact worker patch inputs."""
from copy import deepcopy
import json
from pathlib import Path
import runpy
from types import ModuleType

import pytest

from check_knowledge import ALI, QUESTIONS, question_context, verify_topics
from knowledge import guide, patch_consultation, patch_skills


HERE = Path(__file__).resolve().parent
PINNED = HERE.parent / 'kora-1220'
SOURCE = runpy.run_path(str(PINNED / 'build.py'))['source']
PRODUCT = (HERE.parents[1] / 'data/knowledge/china2go/route-releases/20261106-group-contact'
           / ALI / 'route-package.json')


@pytest.fixture(scope='module')
def consultation():
    module = ModuleType('ali_consultation')
    exec(patch_consultation(SOURCE('consultation').decode()), module.__dict__)
    return module


def compile_ali(product):
    route = dict(facts=product['knowledge_facts'], scripts=product['fixed_answers'],
                 groups={k: dict(text=g['approved_text'], assets=g['asset_keys'])
                         for k, g in product['content_groups'].items()},
                 guidance=product['ai_guidance'], routing_guidance=product['routing_guidance'],
                 intake=product['intake'], followup_policy=product['followup_policy'],
                 large_party=product['large_party'])
    route = deepcopy(route)
    skills = patch_skills(SOURCE('skills').decode())
    compile(skills, 'skills.py', 'exec')
    module = ModuleType('ali_skills')
    exec(skills[skills.index('def kora_service('):], module.__dict__)
    module.kora_service(route)
    module.enrich_ali(route, 'testing')
    return dict(routes={ALI: route})


@pytest.fixture(scope='module')
def bundle():
    return compile_ali(json.loads(PRODUCT.read_text(encoding='utf8')))


def test_ali_guide_and_release_anchors():
    old = (PINNED / 'ali-stage.md').read_text(encoding='utf8')
    text = guide(old)
    assert '5,630' not in text
    for expected in ('10/10', '5/10', 'quote_wait', 'ali_intro_paused',
                     'answer_before_introduction=true', 'start_introduction=false', '薩普神山'):
        assert expected in text
    with pytest.raises(ValueError):
        guide(text)
    with pytest.raises(ValueError):
        patch_skills('unexpected source')
    with pytest.raises(ValueError):
        patch_consultation('unexpected source')


def test_compiled_ali(bundle, consultation):
    verify_topics(bundle, consultation)
    product = json.loads(PRODUCT.read_text(encoding='utf8'))
    route = bundle['routes'][ALI]
    assert route['scripts'] == product['fixed_answers']
    assert route['large_party'] == product['large_party']
    assert route['intake'] == product['intake']
    assert '不能保證全段' in str(route['facts'])
    assert not any(s in str(route) for s in ('5,630米', '不動地丁', '約24公里', '徒步約11公里'))
    for key, group in product['content_groups'].items():
        assert route['groups'][key]['assets'] == group['asset_keys']
        if key not in ('itinerary_overview', 'holy_lakes', 'kora', 'trekkers'):
            assert route['groups'][key]['text'] == group['approved_text']


@pytest.mark.parametrize('question, expected', QUESTIONS + (
    ('转山会很累吗？可以叫人背行李嗎？', ('不抽成', '馬伕', '約5,648米')),
    ('萨普神山加纳木措八天多少钱？', ('需顧問核實', '不套其他8天產品')),
    ('馬年轉山是什麼時候？', ('當年5～10月已是羊年', '不量化功德')),
    ('走不下去怎麼辦？', ('救援車', '費用自付', '山下工作人員')),
    ('转山住宿能租制氧机吗？', ('沒有供氧', '電動製氧機')),
))
def test_retrieval(bundle, consultation, question, expected):
    x = question_context(bundle, question)
    saved = deepcopy(x)
    advice = consultation.ali_advice(x)
    assert advice and all(term in advice for term in expected)
    assert len(advice) < 900
    assert x == saved


@pytest.mark.parametrize('event', ['interaction_due', 'silence_due', 'introduction_completed'])
def test_does_not_steer_followups(bundle, consultation, event):
    x = question_context(bundle, '轉湖是什麼？')
    x.update(event=event, buffered_questions=[])
    assert not consultation.ali_advice(x)


def test_consultation_scope(bundle, consultation):
    x = question_context(bundle, '扎西半岛算转湖吗？')
    x.update(route_variant='')
    assert '1～2小時' in consultation.ali_advice(x)
    x['profile']['discussion_route'] = ALI
    x['route_understanding'] = dict(selected_route='tibet_overview_10d', discussed_routes=[ALI])
    assert not consultation.ali_advice(x)
    x.pop('route_understanding')
    x['skills'] = dict(routes={})
    assert not consultation.ali_advice(x)
    x = question_context(bundle, '謝謝，先看看')
    assert not consultation.ali_advice(x)


def test_ali_intake_recognizes_delivered_prompts_only(bundle, consultation):
    def detection(**updates):
        message = dict(id='p', direction='outgoing', content_type='text', v3_kind='intake',
                       status='simulated_delivered', content='歡迎喔，想了解這次幾位呢？',
                       question_topic='party')
        message.update(updates)
        return consultation.ali_intake(dict(skills=bundle, messages=[message]))
    assert detection() == 'p'
    assert detection(status='cancelled') is None
    assert detection(status='failed') is None
    assert detection(private=True) is None
    assert detection(direction='incoming') is None
    assert detection(v3_kind='reply') is None
    assert detection(route='tibet_overview_10d') is None
    assert detection(question_topic='departure') is None
    assert detection(v3_kind='', question_topic='', content_type='input_select',
                     content=bundle['routes'][ALI]['intake']['question']) == 'p'


def test_pending_and_private_questions(bundle, consultation):
    x = question_context(bundle, '那費用呢？')
    x['messages'][:0] = [dict(direction='incoming', content='可以請背夫嗎？'),
                         dict(direction='outgoing', content='走不動請救援車'),
                         dict(direction='incoming', content='扎西半島', private=True)]
    advice = consultation.ali_advice(x)
    assert '另議另付' in advice and '救援車' not in advice and '扎西半島' not in advice
    x.update(event='introduction_completed', buffered_questions=[dict(content='背夫'), dict(content='止熱寺')])
    advice = consultation.ali_advice(x)
    assert '另議另付' in advice and '沒有供氧' in advice


def test_2359_comparison(bundle, consultation):
    x = question_context(bundle, '目前只有一位，想先確定行程再找人，在想要去西藏還是去尼泊爾徒步')
    x['state']['completed_introductions'] = [ALI]
    instruction = consultation.task(x)['instruction']
    assert '阿里15天完整介紹已發' in instruction and '境外徒步產品' in instruction
    assert '已問過的天數、人數別換句重問' in instruction
    decision = dict(action='reply', messages=[dict(text='若您傾向尼泊爾，我們也可以協助轉介合作夥伴或提供基礎資訊。')])
    assert '尼泊爾' in consultation.validation_error(decision, x)
    for text in ('您會想連續走幾天，還是想在看景點時穿插健行？', '我們沒有提供尼泊爾徒步轉介服務。'):
        assert not consultation.validation_error(dict(action='reply', messages=[dict(text=text)]), x)
    x['state']['completed_introductions'] = []
    assert '阿里15天完整介紹已發' not in consultation.task(x)['instruction']
    x['route_variant'] = 'tibet_overview_10d'
    assert not consultation.validation_error(decision, x)


@pytest.mark.parametrize('text, unsupported', [
    ('我們可以幫您轉介', True),
    ('我可以幫您轉介尼泊爾合作旅行社', True),
    ('我們在尼泊爾有合作夥伴', True),
    ('我們可推薦尼泊爾合作旅行社', True),
    ('我们没有尼泊尔合作伙伴，也不能转介。', False),
    ('您想知道我們在尼泊爾有合作夥伴嗎？', False),
    ('我們可以比較尼泊爾與阿里徒步的差別。', False),
    ('我們可以幫您轉介本社顧問。', False),
    ('我們可以協助轉介給西藏顧問。', False),
])
def test_2359_unsupported_referral(bundle, consultation, text, unsupported):
    x = question_context(bundle, '尼泊爾徒步跟阿里轉山怎麼選？')
    decision = dict(action='reply', messages=[dict(text=text)])
    assert bool(consultation.validation_error(decision, x)) is unsupported


def test_trip_days_are_distinct_from_kora_days(bundle, consultation):
    for question in ('第一天從哪裡出發？', '第二天去布達拉宮嗎？', '第13天去哪？', '第2天的行程'):
        assert '卓瑪拉山口' not in consultation.ali_advice(question_context(bundle, question))
    for question in ('轉山第一天走哪段？', '转山第二天呢？', '全程第七天', '第8天走多久？', 'D7行程'):
        advice = consultation.ali_advice(question_context(bundle, question))
        assert '轉山第一天（全程第7天）' in advice and '轉山第二天（全程第8天）' in advice
