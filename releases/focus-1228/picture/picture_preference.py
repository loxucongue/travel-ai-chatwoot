"""Customer-requested image suppression, independent of advertising and opt-out."""
import re
import unicodedata


# Only direct requests about delivery. A button, a quoted reply, an attachment,
# a compliment about the scenery or a form of "I don't take photos" is not consent.
_HAN = str.maketrans('圖傳發張給單純說請還幫覽體謝裡這來嗎沒過總線們續繼風報帶貼丟無別並煩幾現願僅與費錢', '图传发张给单纯说请还帮览体谢里这来吗没过总线们续继风报带贴丢无别并烦几现愿仅与费钱')
_PIC = r'(?:行程(?:总览|表)?|路线|风景|海报)?(?:图片|图文|照片|相片|相簿|图(?!片|书|書|案|表|标|標|文|中|上|里|解))'
_SEND = r'(?:你们|你|您|再|一直|继续|给我们|给我|给|帮我|任何|看到?|收到|收|提供|附上?|配|带上?|传送?|发送?|贴|丢|送|寄|放|上|分享|一下|一张|张|些|的|这些|太多){0,6}'
_STOP = re.compile(
    r'(?<!不是)(?<!没有)(?<!并非)(?:(?<!要)不要|不用|无需|无须|不必|不想|不需要|别|勿|禁止|不希望|不方便收|不能|不可以|不(?=传|发|附|配))' +
    _SEND + _PIC + r'(?!吗|呢[?？]|还?是|来说明|给你|给您|给顾问|给顧問|给导游|给導遊|到群)|' +
    _PIC + r'(?:就|先)?(?:不用|不需要|不要|不必)(?:再|发|传|给我|看|了|提供|附上){0,5}(?=$|[\s,.!。~、]|谢谢|麻烦|就好|好[吗么]|喔|啦)|'
    r'(?<!不)(?<!不是)(?:只(?:要|用|想看|需|需要|发|传|给我|看)|请用|请以|仅用|麻烦用)(?:给我|发|传|用|看){0,2}(?:纯)?文字(?!吗|和|与|跟|及)|'
    r'(?<!不)(?:纯)?文字(?:版|说明|回复|回覆)?(?:就好|即可|就行|就可以|就够了|就夠了)|'
    r'\b(?:text[- ]only|only text|no (?:more )?(?:pictures?|photos?|images?|pics?)|'
    r'(?:(?:do not|don[’\x27]t) send|stop sending) (?:me )?(?:any )?(?:pictures?|photos?|images?|pics?))\b')
_RESUME = re.compile(
    r'(?:我想看|我要看|想看|我想要|请给我|可以给我|能给我|改成|改用|(?:请|可以|能否|能不能|可不可以|麻烦|现在|还是|重新|再|愿意)\s*(?:再|帮我|给我|可以){0,3}(?:来|看|要|传|发|用|提供|分享|附上))'
    r'(?:给我|一张|张|几张|一下|完整|的|些){0,6}' +
    _PIC + r'|(?:^|[，,。!！])(?:发|传)(?:给我|一张|张|一下){0,2}' + _PIC +
    r'|' + _PIC + r'(?:也)?(?:可以传|可以发|发给我|传给我)|'
    r'\b(?:please send|can you send|send me|i want to see) (?:me )?(?:a |an |some |the )?(?:pictures?|photos?|images?|pics?)\b')
# A request to turn pictures back on must be affirmative. An incidental
# '再傳圖' inside '不能再傳圖' must never overturn the earlier preference.
_NEGATED = re.compile(r'(?:不|别|勿|没|无|拒绝|拒絕|don[’\x27]t|not |never )[^\s,.!?。;、]{0,8}$')
_REQUEST = re.compile('(?P<stop>' + _STOP.pattern + ')|(?:' + _RESUME.pattern + ')')


def text_only(messages):
    for m in reversed(messages or []):
        if (m.get('direction') != 'incoming' or m.get('private')
                or m.get('status') in ('withdrawn', 'deleted', 'recalled', 'cancelled')):
            continue
        raw = m.get('content')
        if not isinstance(raw, str):
            continue
        line = unicodedata.normalize('NFKC', raw).translate(_HAN).lower()
        line = re.sub(r'https?://\S+|「[^」]*」|“[^”]*”|(?m:^\s*>[^\n]*)', '', line)
        line = re.sub(r'(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])', '', line)
        found = None
        for match in _REQUEST.finditer(line):
            if match.group('stop') is not None:
                found = True
            elif not _NEGATED.search(line[max(0, match.start()-20):match.start()]):
                found = False
        if found is not None:
            return found
    return False


def blocked(part):
    return (part.get('content_type') == 'image' or part.get('kora_series')
            or part.get('content_type') in ('photo', 'picture'))


def cancel_drafts(row, value):
    """Cancel unsent images only. Do not pretend a delivery/receipt occurred."""
    if not any(m.get('status') == 'draft' and blocked(m) for m in row.messages):
        return False
    if not text_only(row.messages):
        return False
    row.messages = [
        {**m, 'status': 'cancelled', 'cancel_reason': 'customer_text_only'}
        if m.get('status') == 'draft' and blocked(m) else m for m in row.messages]
    if not any(m.get('status') == 'draft' and m.get('plan_id') == value.get('delivery_plan_id')
               for m in row.messages):
        value.update(delivery_kind=None, delivery_due_at=None)
    return True
