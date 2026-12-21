import os, sys, runpy
from pathlib import Path
from types import ModuleType
from copy import deepcopy
import pytest

here=Path(__file__).resolve().parent
sys.path[:0]=[str(here),str(here.parents[1]/'backend')]
os.environ.update(APP_PROFILE='evaluation', DATABASE_URL='sqlite://', OUTBOUND_MODE='disabled',
    LIVE_SOP_ENABLED='false',CHATWOOT_WRITE_ENABLED='false', RELAY_BASE_URL='',RELAY_API_TOKEN='')
from app.reception_v3 import service
from check_flow import verify

build=runpy.run_path(str(here/'build.py'))
candidate=ModuleType('candidate_service')
exec(build['update'](Path(service.__file__).read_text(encoding='utf8')),candidate.__dict__)


def test_scheduled_build():
    compile(build['update'](build['previous_service']()), 'candidate', 'exec')


def sample(text='對'):
    msg=dict(id='cw-101', direction='incoming', content=text, content_type='text')
    return dict(event='customer_message', messages=[msg], buffered_questions=[msg],
                channel_context={'type':'Channel::FacebookPage'}, state={'opening_started':False})


@pytest.mark.parametrize('text',['對','對喔','是的','沒錯','好啊，麻煩您了','好，我有興趣','就是那個','ＯＫ','對呀～','对的👍','可以，謝謝'])
def test_initial(text):
    assert candidate._gap_candidate(sample(text))


@pytest.mark.parametrize('text',['對，我想了解阿里15天','兩位，想去西藏','您好','你好','想了解','有興趣',
    '好，多少錢','有幾天？','對嗎','請問行程','對？','是的4月','3','2個','謝謝你我按錯了','不用','誤觸不好意思',
    '我抓四月初','要什麼團可以進去布達拉宮','麻煩了','好的 我不要','11日','1、2','好啊我有興趣西藏','4月有嗎？'])
def test_not_a_reply(text):
    assert not candidate._gap_candidate(sample(text))


@pytest.mark.parametrize('change',[dict(event='interaction_due'),dict(event='silence_due'),dict(event='introduction_completed'),
    dict(state={'opt_out':True}),dict(state={'handoff':True}),dict(state={'opening_started':True}),
    dict(profile={'party_size':2}),dict(route_variant='tibet_ali_15d'),dict(channel_context={'type':'Channel::Instagram'}),
    dict(channel_context={'type':'Channel::FacebookPage','manual_activation':True}),dict(buffered_questions=[])])
def test_out_of_scope(change):
    assert not candidate._gap_candidate({**sample(),**change})


@pytest.mark.parametrize('change',[dict(attachments=[{}]),dict(content_type='image'),dict(direction='outgoing'),
                                   dict(private=True),dict(id='manual')])
def test_metadata(change):
    x=sample()
    x['messages'][0].update(change)
    assert not candidate._gap_candidate(x)


@pytest.mark.parametrize('case',['missing','restored','burst','manual','takeover','racing','disabled','timeout','newer'])
def test_live_path(case):
    verify(candidate,case)


@pytest.mark.parametrize('seconds',[60,90,120])
@pytest.mark.parametrize('text',['4～6位','先介紹吧','在哪裡集合？'])
def test_intake_explicit_start_preserves_question(seconds,text):
    verify(candidate,'intake',intake=(seconds,text))
