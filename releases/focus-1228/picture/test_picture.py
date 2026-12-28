"""Offline policy tests for the assembled worker. No network and no database writes."""
from types import SimpleNamespace
import pytest

from app.reception_v3 import picture_preference as policy, service as s


def incoming(text, **fields):
    return dict(direction='incoming', content=text, content_type='text', **fields)


@pytest.mark.parametrize('msg', [
    '從上海轉機，想看西藏全覽10天的行程，不要圖片。', '不要再給我發照片', '不用傳圖了',
    '不用照片，我想問價格', '不要配圖', '别再发图', '不需要圖文', '不想看照片', '不要給我看圖',
    '可不可以不要傳圖？', '不要再發圖片給我', '不必附行程圖', '圖片先不用了', '行程圖就不用發了',
    '只要文字', '請用文字說明', '文字就好', '文字回覆即可', '先不用傳圖片，只要文字。', '麻煩用文字',
    '只发文字，我要问团费。', '不用给我发照片', '不要 行程圖', '文字 版 即可', '不用再傳行程總覽圖',
    '只要給我文字', '請不要再給圖片了', '不傳圖好嗎？', '我不需要你傳圖片', '不能再傳圖了', '先不要一直傳照片',
    '我不想再看到照片', 'please stop sending pictures', 'No pictures please', "Please don't send me any photos", 'Text only.', 'no more images',
    '發圖吧，不過我現在改主意了，只要文字。'])
def test_refuse(msg):
    assert policy.text_only([incoming(msg)])


@pytest.mark.parametrize('msg', [
    '不拍照', '我的照片沒了', '不要住宿舍', '我沒有圖片', '我不想拍照片', '不用发图吗？', '不是不要圖片',
    '不要這張圖，想看別的', '不要買圖書', '不要複製圖中文字', '照片不用改', '照片拍得很好', '請不要發票',
    '6~9月「阿里轉山+北中線15日」', 'https://example.invalid/不要圖片', '他說「只要文字」', '只要文字和圖片',
    '照片不用加錢嗎？', '照片不用付費嗎？', '我不用傳照片給你嗎？', '不是只要文字', '請問照片不用買嗎？',
    '不要轉山', '我要看照片', '沒看見行程圖', '手上沒有照片', '圖中這段路難走嗎？', '九月還有團嗎？', 'No shopping'])
def test_other_topics_do_not_disable(msg):
    assert not policy.text_only([incoming(msg)])


@pytest.mark.parametrize('msg', [
    '請給我圖片', '可以給我圖片嗎？', '我想要圖片', 'Can you send me a photo?', '我還是想看照片', '現在可以傳行程圖嗎？', '可以發圖', '發張圖片', '我想看完整圖文介紹', '圖片可以傳了',
    '麻煩再傳一張路線圖', '還是傳圖給我', 'please send me photos', 'send me the images', '不要圖片，還是傳圖吧'])
def test_explicit_revision(msg):
    before = [incoming('不要圖片'), incoming('兩人'), incoming('那阿里呢？'), incoming('現在圖片很多'), incoming('看價格就好')]
    assert policy.text_only(before)
    assert not policy.text_only(before + [incoming(msg)])


def test_neither_outgoing_nor_recalled_or_private_counts():
    def invalid(msg):
        return [incoming(msg, private=True), incoming(msg, status='withdrawn'),
                dict(direction='outgoing', content=msg), dict(direction='withdrawn', content=msg)]
    assert not policy.text_only(invalid('不要圖片'))
    assert policy.text_only([incoming('不要圖片')] + invalid('請傳行程圖') + [incoming('五月')])
    assert not policy.text_only([incoming('不要圖片'), incoming('請傳行程圖'), incoming('只要文字',status='deleted')])


def setup_row():
    return SimpleNamespace(messages=[], controls={'v3':{'opening_started':True,'buffered_questions':[]}},
        memory={}, generation=1, virtual_now='2026-12-28T05:00:00+00:00')


def test_preference_during_delivery_preserves_fare_receipts_and_pending_answer():
    row = setup_row()
    value = s.state(row)
    s.append_plan(row, value, [dict(content='', content_type='image', media_id=11),
        dict(content='',content_type='image', media_id=12),
        dict(content='9月團費為人民幣 26,800 元。',content_type='text')], 'reply', 2)
    s.save(row,value)
    s.complete_delivery(row, row.messages[0]['id'], 'submitted')
    s.add_message(None,row,'先不要照片','q1')
    assert [m.get('status') for m in row.messages[:3]] == ['submitted','cancelled','draft']
    assert row.messages[2]['content'] == '9月團費為人民幣 26,800 元。'
    assert s.state(row)['pending_event']=='customer_message' and s.state(row)['delivery_due_at']
    assert not s.state(row).get('opt_out')
    s.add_message(None,row,'現在可以傳圖片了','q2')
    assert row.messages[1]['status']=='cancelled'
    assert not policy.text_only(row.messages)


def test_previous_worker_media_not_sent_or_marked_delivered(monkeypatch):
    from app import conversation_labels, outgoing_identity, pilot_market
    from app.reception_v3 import live
    row = setup_row()
    value = s.state(row)
    s.append_plan(row, value, [dict(content='',content_type='image',media_id=42)], 'reply', 2)
    s.save(row,value)
    row.messages.append(incoming('不要圖片'))
    row.environment, row.engine_version, row.conversation_state_id = 'live', 'v3', -1
    row.controls['simulation']={'status':'running'}
    con=SimpleNamespace(id=-1, last_customer_message_at=live.utcnow())
    commits=[]
    db=SimpleNamespace(get=lambda *a: con, commit=lambda:commits.append(True))
    monkeypatch.setattr(pilot_market,'stop_incumbent',lambda *a:False)
    monkeypatch.setattr(live,'reconcile_ig_recalls',lambda *a:False)
    monkeypatch.setattr(outgoing_identity,'pending',lambda *a:False)
    monkeypatch.setattr(conversation_labels,'sync_ready',lambda *a:True)
    monkeypatch.setattr(live,'permitted',lambda *a,**kw:True)
    monkeypatch.setattr(live,'client_for',lambda *a:pytest.fail('unexpected external send'))
    live.deliver_one(db,row)
    assert commits==[True] and row.messages[0]['status']=='cancelled'
    assert not row.messages[0].get('confirmed_at') and s.state(row)['delivery_due_at'] is None
    assert not policy.cancel_drafts(row,s.state(row))


def test_new_plan_and_opening_with_text_only():
    row=setup_row()
    row.messages=[incoming('先不用傳圖')]
    value=s.state(row)
    parts=[dict(content='行程介紹',content_type='text'),dict(content='',content_type='image')]
    s.append_plan(row,value,parts,'introduction',2)
    assert [p['content'] for p in row.messages[1:]]==['行程介紹']
    assert s.first_look(None,row,{},'tibet_overview_10d')==[]
    assert s.opening_parts(None,row,dict(reply=dict(opening_items=parts)))[0]['content']=='行程介紹'


@pytest.mark.parametrize('msg', ['我不是想看圖片，我要價格','我沒有想看圖片','不能再傳圖了','我現在不需要再看照片','不可以再發照片'])
def test_negated_request_never_reenables(msg):
    assert policy.text_only([incoming('只要文字'),incoming(msg)])
