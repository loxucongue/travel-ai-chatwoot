"""Break long customer text at sentence boundaries, never at a character offset."""
import re


SOFT_LIMIT = 140
PROTECTED = re.compile(r'```[\s\S]*?```|`[^`\n]+`|https?://[^\s<>「」“”。，！？【】（）)]+')
PAIRS = {'「': '」', '『': '』', '“': '”', '（': '）', '(': ')', '【': '】'}
ENDS = '。！？!?'


def _sentences(text, *, invitation=False):
    protected = {i for match in PROTECTED.finditer(text) for i in range(*match.span())}
    stack, units = [], []
    start = 0
    ended = False
    for i, char in enumerate(text):
        if i in protected:
            ended = False
            continue
        if char in PAIRS:
            stack.append(PAIRS[char])
        elif stack and char == stack[-1]:
            stack.pop()
        elif char not in ENDS:
            ended = False
        if char in ENDS or invitation and (char == '\n' or char == '.' and text[i + 1:i + 2].isspace()):
            ended = True
        # Keep closing quotes/brackets and repeated punctuation with the sentence.
        if ended and not stack and (i + 1 == len(text) or text[i + 1] not in ENDS + '」』”）)】'):
            units.append(text[start:i + 1])
            start = i + 1
            ended = False
    if start < len(text):
        units.append(text[start:])
    return units


def text_chunks(text):
    if len(text) <= SOFT_LIMIT:
        return [text]
    chunks, current = [], ''
    for unit in _sentences(text):
        if current and len(current + unit) > SOFT_LIMIT and unit.strip():
            chunks.append(current.strip())
            current = ''
        current += unit
    if current.strip():
        chunks.append(current.strip())
    return chunks or [text]


def delivered_in_chunks(text, delivered):
    """Match a complete, ordered split in one delivered plan, never just its prefix."""
    chunks = text_chunks(text)
    if len(chunks) < 2:
        return False
    for index, first in enumerate(delivered):
        if not first.get('plan_id') or (first.get('content') or '').strip() != chunks[0]:
            continue
        sequence = delivered[index:index + len(chunks)]
        if len(sequence) == len(chunks) and all(
                item.get('plan_id') == first.get('plan_id') and
                (item.get('content') or '').strip() == chunk
                for item, chunk in zip(sequence, chunks)):
            return True
    return False


def _invitation_paragraph(text):
    """Add whitespace before a channel request in an already tagged invitation."""
    from app.reception_v3.contact_policy import mentions_channel

    units = _sentences(text, invitation=True)
    for i, sentence in enumerate(units):
        if mentions_channel(sentence):
            if body := ''.join(units[:i]).rstrip():
                return body + '\n\n' + ''.join(units[i:]).lstrip()
            break
    return text


def _bound_fare(part):
    if part.get('quote_template') or part.get('fare_with_preface') or 'room_source' in part:
        return True
    if any(part.get(key) for key in ('party_quote', 'reference_fare', 'seasonal_quotes', 'air_budget')):
        # A checked, model-authored fare can also be longer than the soft
        # limit. A plain explanation carrying a marker still splits normally.
        from app.reception_v3.party_quotes import repair_amount
        return repair_amount(part['content'])
    return False


def split_parts(parts):
    result = []
    for part in parts:
        # Invitation eligibility is recorded per delivered message. Keep its
        # preface and actual request atomic, so an interruption cannot mark an
        # invitation as sent before the customer has received the question.
        if part.get('content_type', 'text') != 'text' or not part.get('content') or _bound_fare(part):
            result.append(part)
            continue
        if part.get('contact_invitation'):
            result.append({**part, 'content': _invitation_paragraph(part['content'])})
            continue
        chunks = text_chunks(part['content'])
        for index, content in enumerate(chunks):
            item = {**part, 'content': content}
            if index < len(chunks) - 1:
                item.pop('interval_seconds_after', None)
            result.append(item)
    return result
