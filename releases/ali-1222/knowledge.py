"""Build only the Ali-specific amendments to the pinned 1.0 worker modules."""
from pathlib import Path
from hashlib import sha256

HERE = Path(__file__).resolve().parent


def edit(source, old, new):
    if source.count(old) != 1:
        raise ValueError('unexpected source for Ali amend: ' + old[:50])
    return source.replace(old, new)


def patch_skills(source: str) -> str:
    # Do not store the FAQ body in every conversation snapshot. Include its
    # revision in the compiled bundle digest so the change is traceable.
    dialogue = (HERE / 'ali_dialogue.py').read_text(encoding='utf8')
    digest = sha256(dialogue.encode()).hexdigest()
    old = '            kora_service(routes[key])'
    source = edit(source, old, old + f"\n            enrich_ali(routes[key], '{digest}')")
    return source + '\n' + (HERE / 'ali_facts.py').read_text(encoding='utf8')


def patch_consultation(source: str) -> str:
    source = edit(source, '    error = party_contract(decision, context)',
                  '    error = party_contract(decision, context) or ali_claim_error(decision, context)')
    old = "if context.get('route_variant') == 'tibet_ali_15d' else INSTRUCTION)"
    source = edit(source, old, old + ' + ali_advice(context)')
    # A one-off free-text intake promoted by this release is equivalent to
    # the delivered selector, but a planned/cancelled question is not.
    old = """        and not m.get('private') and m.get('content_type') == 'input_select'
        and m.get('id') and m.get('content') == spec['question']), None)"""
    source = edit(source, old, """        and not m.get('private') and m.get('id') and m.get('content')
        and ((m.get('content_type') == 'input_select' and m['content'] == spec['question'])
             or (m.get('v3_kind') == 'intake' and m.get('question_topic') == 'party'
                 and (not m.get('route') or m['route'] == 'tibet_ali_15d')))), None)""")
    return source + '\n' + (HERE / 'ali_dialogue.py').read_text(encoding='utf8')


def guide(source: str) -> str:
    source = edit(source, '阿里或轉山時讀取。', '阿里、轉山、羊年轉湖或扎西半島時讀取。')
    source = edit(source, '兩天轉山約13+11公里，最高5,630米，',
                  '兩天精華徒步的里程、海拔依本次線路事實 kora 及每日行程，')
    source = edit(source, '介紹前先問未知人數，30秒無回仍可介紹。',
                  '明確選定本線而無待答問題時，start_introduction=true、messages=[]，由系統問未知人數、30秒無回續發介紹。'
                  '不要自擬第二次人數問題，單發路線圖不算完成介紹。')
    source = edit(source, '停止舊的景點介紹草稿，', '暫停舊的景點介紹草稿，')
    return source.rstrip() + """

普通阿里15天拼團中途插問先答，interrupt=true、action=reply、start_introduction=false。只有客人同輪仍明確要看完整行程時，另設 answer_before_introduction=true，由系統接續未發部分。state.ali_intro_paused 時客人要求繼續且無待答問題，設 start_introduction=true。只問價或單項、時間衝突、訂製、轉線、拒聯時不補發，answer_before_introduction=false。獨立團與留聯沿用原規則。

介紹後問不同玩法、希望多走幾天或比較目的地，先了解客人的取捨，依實際已發內容接話。只問一個有用且尚未知的問題，不重述賣點或把目錄當成所有可行玩法。只確認有資料的服務。完整徒步轉湖、全程徒步轉山、另訂天數按訂製了解天數與人數，已知就交顧問。薩普神山＋納木措8天需顧問核實，不套其他8天產品。團期與價格以核價資料為準。
"""
