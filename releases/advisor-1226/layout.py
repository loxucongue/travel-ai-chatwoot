def _paragraph_part(part):
    """Add whitespace only, inside one completed reply bubble."""
    import re
    text = part.get('content')
    if (part.get('content_type', 'text') != 'text' or not isinstance(text, str)
            or len(text) < 30 or any(part.get(k) for k in (
                'asset_key', 'media_id', 'attachments', 'private', 'month_highlight',
                'interaction_touch', 'proactive', 'introduction_content', 'content_attributes'))
            or re.search(r'://|www\.|\x60|[「『“"][^」』”"\n]*[?？]|(?:^|\n)\s*(?:[-*•>]|\d+[.)、])', text)):
        return part
    cuts = set()
    # A compact two-sentence prompt fits without an extra line. Already
    # structured exact-price rows have separate terms and no closing CTA.
    if len(text) <= 42 and text.count('。') == 1 and text.endswith(('？','?')) and '\n' not in text:
        return part
    if ('\n包含：' in text and '\n不含：' in text and '起' not in text
            and not re.search(r'[？?]', text)):
        return part
    if re.search(r'人民幣|人民币|CNY|[¥￥]|團費|团费|費用已含|费用已含', text):
        # Separate a price from its terms. Keep exclusions attached to the terms.
        for m in re.finditer(r'(?:^|[。\n！!])(?=(?:團費|团费|費用|费用|價格|价格)?(?:已含|包含|包括|含[：:]))', text):
            cuts.add(m.end())
    # Keep the condition of a question with the question itself.
    for m in re.finditer(r'[？?]+', text):
        left = text[:m.start()]
        if not re.search(r'[\u3400-\u9fff]', left[-10:]):
            continue
        tail = text[m.end():]
        if re.match(r'[\u3400-\u9fff]', tail.lstrip()):
            cuts.add(m.end())
        start = max(left.rfind(ch) for ch in '。！!？?\n') + 1
        for sep in re.finditer(r'[～~](?=(?:請問|请问|想請問|想请问|想問|想问|您|你|方便|可以請|可以请))', left[start:]):
            start += sep.end()
            break
        if start and re.match(r'[\u3400-\u9fff]', left[start:].lstrip()):
            cuts.add(start)
    result = text
    for pos in sorted({len(text[:i].rstrip()) for i in cuts}, reverse=True):
        if not text[:pos].strip() or not text[pos:].strip():
            continue
        spaces = text[len(text[:pos].rstrip()):len(text)-len(text[pos:].lstrip())]
        result = result[:pos] + '\n' * max(0, 2 - spaces.count('\n')) + result[pos:]
    return {**part, 'content':result} if result != text else part
