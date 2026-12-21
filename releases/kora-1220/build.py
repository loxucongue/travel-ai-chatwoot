"""Build worker-only modules from pinned 1.0 inputs. No changes to shared source."""
from pathlib import Path
import hashlib

HERE = Path(__file__).resolve().parent
BASE = {
    'interaction_followup': '3b8100e6c233da049c92891a09ba1bbbf991387a21f967b50c081191e4bc272d',
    'consultation': '1970d2631c3af2a065f58811098bf0eb47593181ce27ad9e7f0c7e2f558a5c18',
    'skills': '3774988d69d1f05ce2e4a502e71f031e5a087f95f460c92d664e552715c8f3af',
}
SERVICE = 'a5f49d02858335c83ed6ff6536b13ee753a50e9cb7a38c95cee95a16d832c90c'
PACKAGE = 'bd7ce9d1678f55c9e494d3aec724d85533faa391b0fe9ff1a4a64680263b96b8'


def edit(code, old, new):
    assert code.count(old) == 1, old
    return code.replace(old, new)


def source(name, folder=None):
    if folder is None:
        version = 'date-evidence-20261126' if name == 'consultation' else 'consultation-20261206'
        folder = HERE.parent / version / 'payload/backend/app/reception_v3'
    code = (folder / (name+'.py')).read_text(encoding='utf8')
    assert hashlib.sha256(code.encode()).hexdigest() == BASE[name], name
    if name == 'interaction_followup':
        code = edit(code, "不再發15分鐘互動。'}", "不再發15分鐘互動。' + conversation_focus(context)}")
        assert code.rstrip().endswith('    return None')
        code = code.rstrip()[:-len('None')] + 'interaction_contract(decision, context)\n'
        extension = 'interaction_ext.py'
    elif name == 'consultation':
        code = edit(code, "    evidence = decision.get('party_evidence')", """    ali_intro_contract(decision, context)
    error = party_contract(decision, context)
    if error:
        return error
    evidence = decision.get('party_evidence')""")
        code = edit(code, "    known = set(k for k,v in needs.items()", """    wrap_up = ali_intro(context)
    if wrap_up:
        selector = ali_intake(context)
        if selector:
            asked.setdefault('party', selector)
    answer = answered_party(context)
    if answer:
        needs['party'] = dict(topic='party', status='known', **answer[1])
    known = set(k for k,v in needs.items()""")
        code = edit(code, "'instruction': INSTRUCTION}", """'instruction': INSTRUCTION + (
            f'\\n本輪已答{answer[0]}位，依needs.party引用原話、更新實際人數，不重問同行總人數。' if answer else '')}""")
        code = edit(code, "'instruction': INSTRUCTION + (", """'instruction': (INSTRUCTION.replace(
                '阿里保留适用的体能年龄了解', '阿里普通拼團先聊體驗，深入諮詢或報名準備再按需了解體能年齡')
                if context.get('route_variant') == 'tibet_ali_15d' else INSTRUCTION) + (
                '本輪是阿里普通拼團介紹收尾。優先回應實際需求。沒有待答事項，先用一個轉山亮點引出動機，'
                '動機已知就接喜好或尚未問過的月份、人數，只問一件事。asked 中已問過的不要再問。'
                '一般興趣或出行意向用month_wait，不啟動體能追問；沒有合適話題可以wait。' if wrap_up else '') + (""")
        extension = 'consultation_ext.py'
    else:
        anchor = '        from app.reception_v3.seasonal_quotes import apply_group_price_scripts'
        code = edit(code, anchor, "        if key == 'tibet_ali_15d':\n            kora_service(routes[key])\n"+anchor)
        extension = 'kora.py'
    code += '\n' + (HERE / extension).read_text(encoding='utf8')
    compile(code, name, 'exec')
    return code.encode()


def build(folder):
    for name in BASE:
        code = source(name, folder)
        assert code == source(name)
        (HERE / (name+'.new')).write_bytes(code)

OLD_ROOT = Path('/opt/china2go-ai/releases/kora-840b8e82/releases/kora-1220')
OLD = {
    'interaction_followup':'6feda68a0c0f4cc4f67147542a7ad0e3ed1977c5e96186b4ab26314a9507399a',
    'consultation':'ef66b932f28424211adb7d9e9df325375bc9be8277da4b6bcf67c5cff014412d',
    'skills':'3abc1ffc72dc16f3bb155428bd6516bc71d81f5bcee6b0dcce7e052008f9c359',
    'guide':'8cc9db65783759d3d7690a148f6bab8af2a8932a03951171c2c00404965f2fc6',
}
GUIDE = 'skills/tibet-ali-15d/SKILL.md'

