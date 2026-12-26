"""The formatting pass is optional, whitespace-only and idempotent."""
from types import SimpleNamespace
import pytest
from app.reception_v3 import service as s


@pytest.mark.parametrize('text,expected', [
    ('方便提供您 LINE、微信或 WhatsApp 其中一個的 QR Code 或 ID 嗎？我安排專業顧問給您～',
     '方便提供您 LINE、微信或 WhatsApp 其中一個的 QR Code 或 ID 嗎？\n\n我安排專業顧問給您～'),
    ('團費為每人人民幣¥24,800，兩人一房。團費包含住宿、早餐，不含機票。請問你們幾月出發呢？',
     '團費為每人人民幣¥24,800，兩人一房。\n\n團費包含住宿、早餐，不含機票。\n\n請問你們幾月出發呢？'),
    ('這條路線沿途可以看到聖湖，還會在文布南村住一晚～您想先了解住宿嗎?\n還是喜歡攝影呢？',
     '這條路線沿途可以看到聖湖，還會在文布南村住一晚～\n\n您想先了解住宿嗎?\n\n還是喜歡攝影呢？'),
    ('每人¥24,800起（6～9月每月10日）\n包含：住宿和早餐\n不含：機票、小費',
     '每人¥24,800起（6～9月每月10日）\n\n包含：住宿和早餐\n不含：機票、小費')
])
def test_paragraphs(text,expected):
    part = dict(content=text, content_type='text', post_quote_minutes=5)
    got = s._paragraph_part(part)
    assert got == dict(part, content=expected) and part['content']==text
    assert ''.join(text.split())==''.join(expected.split())
    assert s._paragraph_part(got) is got


ASK = '想確認您這次的同行人數。請問這次有幾位同行呢？我可以幫您對照適合的交通方式～'


@pytest.mark.parametrize('extra', [dict(content_type='image'),dict(content_type='input_select'),
    dict(interaction_touch=True),dict(private=True),dict(month_highlight={'month':5}),dict(proactive=True),
    dict(content='有嗎？有喔！'),dict(content='「'+ASK+'」'),dict(content='https://example.com/a?q=1 '+ASK),
    dict(content='西藏有淡旺季，我先按出發時間幫您核對價格。請問您預計哪一年、幾月出發呢？'),
    dict(content='- '+ASK),dict(content='這是2027年6～9月的行程，費用依實際日期及報名人數核對，不限當天決定。')])
def test_exclusions(extra):
    part = {**dict(content=ASK),**extra}
    assert s._paragraph_part(part) is part


@pytest.mark.parametrize('kind,enable',[('introduction',True),('opening',True),('reply',False),('reply',True)])
def test_one_plan_one_bubble(kind,enable):
    row=SimpleNamespace(messages=[],virtual_now='2026-12-26T01:30:00+00:00')
    state={}
    s.append_plan(row,state,[dict(content=ASK,content_type='text')],kind,2,42,paragraphs=enable)
    msg,=row.messages
    assert msg['run_id']==42 and msg['plan_id']==state['delivery_plan_id']
    assert msg['status']=='draft' and state['delivery_due_at']==row.virtual_now and state['delivery_interval']==2
    assert ('\n\n' in msg['content']) == (enable and kind=='reply')
