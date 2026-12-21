from types import ModuleType
from copy import deepcopy
from pathlib import Path
import runpy, sys, pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from build import source, BASE
from kora import kora_service


def load(name):
    mod = ModuleType(name)
    exec(source(name), mod.__dict__)
    return mod


c, i = load('consultation'), load('interaction_followup')
old = runpy.run_path(str(HERE.parent/'consultation-20261206/test_interaction.py'))
old['InteractionTests'].setUp.__globals__['i'] = i
TestClock = old['InteractionTests']
ALI = 'tibet_ali_15d'
OTHER = 'tibet_overview_10d'


def burst(value='兩位'):
    incoming = [dict(id=str(n), content=t, direction='incoming')
                for n,t in enumerate(('岡仁波齊有嗎', '啊啊對', value))]
    last = dict(id='a', content='想先了解一下，您們這次預計幾位一起去呢？', direction='outgoing',
                question_topic='party', status='submitted')
    return dict(event='customer_message', profile={'discussion_route':ALI}, route_variant=OTHER,
                messages=[last]+incoming, buffered_questions=incoming, skills={'routes':{ALI:{},OTHER:{}}})


def decision(text):
    return dict(action='reply', profile={}, messages=[{'text': text}])


@pytest.mark.parametrize('value,n',[('兩位',2),('两人',2),('1人',1),('４ 位！',4),('六位',6),('10位',10)])
def test_exact_reply(value,n):
    x = burst(value)
    before = deepcopy(x)
    assert 'party' not in c.task(x)['missing_topics']
    d = decision('您想了解哪個月份呢？')
    assert not c.validation_error(d,x)
    assert d['profile']['party_size'] == n
    assert c.memory_updates(d,x['messages'],{})['_consultation_needs']['party']['quote'] == value
    assert d['party_evidence']['message_id']=='2'
    assert x == before


@pytest.mark.parametrize('value',['4-6人小團','6人小團','2-3人','2人左右','如果六位','兩位？','65歲','還沒定','0位','2大1小','只有兩位長輩','200人'])
def test_do_not_force_estimate_ad_or_subgroup(value):
    x = burst(value)
    assert c.answered_party(x) is None
    assert 'party' in c.task(x)['missing_topics']


@pytest.mark.parametrize('change',[{'private':True},{'status':'draft'}, {'status':'failed'},
    {'content':'請問同行長輩幾位？'}, {'question_topic':'companions'}])
def test_no_prior_question(change):
    x = burst()
    x['messages'][0].update(change)
    assert not c.answered_party(x)


def test_ambiguity_and_pending_identity():
    x = burst()
    x['messages'][1]['content']='如果是'
    assert not c.answered_party(x)
    x = burst()
    x['messages'][1]['content']='兩位'
    assert not c.answered_party(x)
    x = burst()
    x['buffered_questions'] = x['buffered_questions'][:-1]
    assert not c.answered_party(x)
    x = burst()
    x['messages'][0].update(question_topic=None,content_type='input_select')
    assert c.answered_party(x)[0] == 2
    x['event']='interaction_due'
    assert not c.answered_party(x)


def test_change_and_reask():
    x = burst()
    x['profile']['party_size'] = 4
    d=decision('您們這次預計幾位一起去呢？')
    assert c.validation_error(d,x)
    d=decision('兩位一起出發，想什麼時候去呢？')
    assert not c.validation_error(d,x)
    assert d['profile']['party_size']==2
    d=decision('好的')
    d['profile']['party_size']=4
    assert c.validation_error(d,x)
    assert not c.validation_error(decision('同行有幾位長輩呢？'),x)


def test_evidence_preserved():
    x = burst()
    d=decision('好的')
    d['need_evidence']=[dict(topic='departure',status='known',quote='秋天',message_id='unknown')]
    assert c.validation_error(d,x)


def test_timing_and_route_scope():
    x = burst()
    assert i.task(x) is None
    q=decision('想請問平常有爬山或健走的習慣嗎？')
    assert not i.validation_error(q,x)
    x.update(event='interaction_due',buffered_questions=[])
    assert '導遊全程陪走' in i.task(x)['instruction']
    assert i.validation_error(q,x)
    assert not i.validation_error(decision('兩天精華轉山都有導遊陪走，您是想朝聖，還是想近距離看看神山呢？'),x)
    assert not i.validation_error(decision('您提到想朝聖，最期待沿途哪一段呢？'),x)
    assert not i.validation_error({'action':'wait','messages':[]},x)
    x['profile']={}
    assert '轉山' not in i.task(x)['instruction']
    assert not i.validation_error(q,x)
    x['route_variant']=ALI
    assert i.validation_error(q,x)
    x['profile']['discussion_route']=OTHER
    assert not i.validation_error(q,x)
    x['profile']={}
    del x['skills']['routes'][ALI]
    assert not i.validation_error(q,x)


@pytest.mark.parametrize('q',['那兩天會走約24公里，平常爬山嗎？','最高5,630公尺，您喜歡徒步嗎？',
    '平常有健走嗎？','您習慣爬山健走嗎？同行有65歲的長輩嗎？'])
def test_old_hook(q):
    x=burst()
    x['event']='interaction_due'
    assert i.validation_error(decision(q),x)


def test_service_knowledge():
    original = '導遊會照顧團員的行進狀況；需要背夫或馬匹可由顧問協助了解，費用另計，也不能保證全段可騎馬。'
    r = {'groups': {'trekkers': {'text':original,'assets':['old']}},
         'facts':[{'id':ALI+'.trekkers','text':original}], 'guidance':''}
    kora_service(r)
    group = r['groups']['trekkers']
    assert group['text']==r['facts'][0]['text']
    assert '馬匹' not in group['text'] and '全程陪走' in group['text'] and '急救' in group['text']
    assert '費用另計' in r['facts'][-1]['text'] and '不能保證' in r['facts'][-1]['text']
    assert group['assets']==['old']
    before = deepcopy(r)
    kora_service(r)
    assert before==r


def test_build():
    assert all(source(n) for n in BASE)


sys.path.insert(0, str(HERE.parents[1] / 'backend'))
from app.reception_v3.route_understanding import DecisionContractError
from app.reception_v3 import route_followup


def complete():
    q = '此行幾位同行呢？'
    return dict(event='introduction_completed',route_variant=ALI,profile={},state={'introduction_route':ALI},
                buffered_questions=[],messages=[dict(content=q, content_type='input_select',id='card1',
                direction='outgoing',status='read')], skills={'routes':{ALI:{
                    'intake':{'field':'party_size','question':q}, 'large_party':{'enabled':True,'minimum':6},
                    'followup_policy':{'enabled':True,'checkpoints':{'fitness_wait':5,'month_wait':1440,
                    'fitness_read_check':30,'quote_wait':180,'contact_wait':720}}}}})


def wrap(text='想靠近神山看看，還是想體驗朝聖呢？', key='month_wait'):
    return dict(decision(text),followup_checkpoint=key)


@pytest.mark.parametrize('count',[None,1,2,3,4,5])
def test_ordinary_completion(count):
    x=complete()
    x['profile']['party_size']=count
    before=deepcopy(x)
    task=c.task(x)
    assert '本輪是阿里普通拼團介紹收尾' in task['instruction']
    assert task['asked']['party']=='card1'
    assert x==before
    for txt in ['導遊會全程陪走，這次想來朝聖還是看神山呢？','您喜歡爬山沿途的風景嗎？','您想看神山，打算幾月出發呢？']:
        d=wrap(txt)
        assert not c.validation_error(d,x)
        assert route_followup.apply({},d,x['skills'],ALI,x['profile'])==1440
    assert not c.validation_error({'action':'wait','messages':[]},x)


@pytest.mark.parametrize('case',[
    wrap('請問平常會爬山健走嗎？'), wrap('同行有沒有65歲以上的長輩？'),
    wrap('您有運動習慣嗎？'),wrap('想先了解一下，這次預計幾位一起去呢？'),
    wrap('您最想看哪座湖？','fitness_wait'),wrap('您最想看哪座湖？','fitness_read_check')])
def test_old_survey_and_mismatched_timer(case):
    with pytest.raises(DecisionContractError):
        c.validation_error(case,complete())


@pytest.mark.parametrize('change',[{'status':'draft'},{'status':'failed'},{'status':'cancelled'},
    {'private':True},{'content':'要住幾晚？'},{'direction':'incoming'}])
def test_selector_receipt(change):
    x=complete()
    x['messages'][0].update(change)
    assert 'party' not in c.task(x)['asked']
    assert not c.validation_error(wrap('這次預計幾位一起去呢？'),x)


@pytest.mark.parametrize('change',[{'profile':{'party_size':6}},{'profile':{'party_size_min':8}},
    {'profile':{'group_type':'private','party_size':4}},{'profile':{'guest_segment':'custom'}},
    {'profile':{'fitness_review':'needed'}},{'profile':{'contact_value':'captured'}},
    {'state':{'opt_out':True}},{'state':{'handoff':True}},{'state':{'post_quote_pending':{'id':3}}},
    {'state':{'route_checkpoint':'quote_wait'}},{'state':{'lead_assist':True}},
    {'state':{'introduction_route':OTHER}},{'state':{'appointment_pending':True}},
    {'event':'customer_message'},{'event':'interaction_due'},{'event':'silence_due'},
    {'route_variant':OTHER},{'buffered_questions':[{'content':'難度高嗎？'}]}])
def test_no_override(change):
    x=dict(complete(),**change)
    assert not c.ali_intro(x)
    assert '本輪是阿里普通拼團介紹收尾' not in c.task(x)['instruction']
    assert not c.validation_error(wrap('平常有在健走嗎？','fitness_wait'),x)


@pytest.mark.parametrize('flag',['stop_followup','notify_contact','opt_out'])
def test_protect_contact_and_stop(flag):
    d=wrap('請問幾位同行？')
    d[flag]=True
    assert not c.validation_error(d,complete())


def test_preserve_followup_intervals_and_explicit_questions():
    x=complete()
    x['buffered_questions']=[dict(direction='incoming',content='徒步有多難？我適合去嗎？')]
    for key,delay in [('fitness_wait',5),('fitness_read_check',30),('quote_wait',180),('contact_wait',720)]:
        d=wrap('兩天約24公里，最高5,630米，您平時有健走習慣嗎？',key)
        assert not c.validation_error(d,x)
        assert route_followup.apply({},d,x['skills'],ALI,{})==delay
        for flag in ('opt_out','lead_assist','handoff'):
            assert route_followup.apply({flag:True},d,x['skills'],ALI,{}) is None

