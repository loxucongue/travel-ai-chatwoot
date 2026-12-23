from copy import deepcopy
import pytest
from app.reception_v3 import consultation as c
from app.reception_v3.runtime import Decision


def turn(text='單人旅遊'):
    q = dict(id='a', content='您是跟家人還是朋友一起來呢？', question_topic='companions',
             direction='outgoing', status='submitted')
    m = dict(id='b', content=text, direction='incoming', content_type='text')
    return dict(event='customer_message', route_variant='peach_11d_2027', messages=[q,m],
                buffered_questions=[m.copy()], profile={}, skills={'routes':{}})


def reply(text='一位可以了解拼團的安排～', topic='', **fields):
    return Decision(messages=[dict(text=text, question_topic=topic)], **fields).model_dump()


@pytest.mark.parametrize('quote',['單人旅遊','单人旅游','我自己一個人去','一個人','一人旅行','我獨自旅行','我一个人去','單人','１人出發！'])
def test_evidence_and_no_more_companion_or_count(quote):
    ctx = turn(quote)
    before = deepcopy(ctx)
    task = c.task(ctx)
    assert not {'party','companions'}.intersection(task['missing_topics'])
    assert task['asked']['companions'] == 'a'
    good = reply(need_evidence=[dict(topic='companions',status='undecided',message_id='b',quote=quote)])
    assert not c.validation_error(good,ctx)
    assert good['profile']['party_size'] == 1
    assert good['party_evidence'] == dict(kind='actual',message_id='b',quote=quote)
    assert {n['topic']:n['status'] for n in good['need_evidence']} == {'party':'known','companions':'known'}
    assert ctx == before
    for question, topic in [('想問問這次跟家人還是朋友呢？',''),('同行的是哪位？','companions'),('想確認總人數','party')]:
        assert c.validation_error(reply(question,topic),ctx)


@pytest.mark.parametrize('quote',['單人房差多少','如果單人旅遊','單人旅遊？','我們兩人分住單人房','一人多少錢',
    '我一人帶兩個小孩','我一個人去，朋友遲一日到','4-6人小團','我一個人去可以嗎','單人旅遊還是包團','還不確定','自己報名'])
def test_no_inference(quote):
    ctx = turn(quote)
    d = reply()
    assert c._short_answer(ctx)[0] is None
    assert not c.validation_error(d,ctx)
    assert 'party_size' not in d['profile']


@pytest.mark.parametrize('case',['private','outgoing','image','prior_message','mismatch','batch','not_pending'])
def test_no_wrong_source(case):
    ctx = turn()
    m = ctx['messages'][-1]
    if case == 'private': m['private'] = True
    if case == 'outgoing': m['direction'] = 'outgoing'
    if case == 'image': m['content_type'] = 'image'
    if case == 'prior_message': ctx['messages'].append(dict(id='new',direction='incoming',content='改三人'))
    if case == 'mismatch': ctx['buffered_questions'][0]['content'] = '兩人'
    if case == 'batch': ctx['buffered_questions'].append(m)
    if case == 'not_pending': ctx['event'] = 'silence_due'
    assert c._short_answer(ctx) == (None,None)


def test_acknowledge_and_resend():
    old = '兩人一間的房間有安排早餐。午晚餐需要大家各自自費。您是跟家人還是朋友一起來呢？'
    ctx = turn('瞭解')
    ctx['messages'][0]['content'] = old
    assert c.validation_error(reply('好的～'+old),ctx)
    assert c.validation_error(reply('兩人一間的房間有安排早餐。午晚餐需要大家各自自費。'),ctx)
    assert not c.validation_error(reply('好呀，您有比較想去的月份嗎？','departure'),ctx)
    ask = turn('剛才的訊息不見了，麻煩再發一次')
    ask['messages'][0]['content'] = old
    assert not c.validation_error(reply(old),ask)
    for key in ['draft','failed','cancelled']:
        ctx['messages'][0]['status'] = key
        assert not c.validation_error(reply(old),ctx)


def test_later_interaction_and_explicit_change():
    ctx = turn()
    d = reply()
    assert not c.validation_error(d,ctx)
    profile = dict(**d['profile'],**c.memory_updates(d,ctx['messages'],d['profile']))
    ctx.update(profile=profile,event='interaction_due',buffered_questions=[])
    assert c.validation_error(reply('你和誰同行呢？','companions'),ctx)
    assert not c.validation_error(reply('您這次想在哪個月份去呢？','departure'),ctx)
    change = turn('我們改兩位')
    change['profile'] = profile
    d = reply('兩位是跟家人還是朋友同行？','companions',profile={'party_size':2},
              party_evidence={'kind':'actual','message_id':'b','quote':'我們改兩位'})
    assert not c.validation_error(d,change)


def test_no_collision_with_other_replies():
    ctx = turn('我想再確認一下單人房差，是多少？')
    ctx['profile']={'party_size':1,'_party_evidence':{'kind':'actual'}}
    assert not c.validation_error(reply('確認需要一人一間時才另核房差。'),ctx)
    assert not c.validation_error(Decision(action='handoff').model_dump(),turn())
    assert not c.validation_error(Decision(action='wait').model_dump(),turn())
