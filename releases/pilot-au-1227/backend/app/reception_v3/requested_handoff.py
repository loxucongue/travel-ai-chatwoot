"""Verify authority for a proposed requested takeover, never infer a new action.

Only run on action=handoff, handoff_type=requested. The customer supplies the
mandate, not a model reason, an advertisement or the last advisor's own words.
"""
import re
from unicodedata import normalize

from app.reception_v3 import consultation, context_gap


_HAN = str.maketrans('轉顧問員專請幫讓換給煩聯繫務對話與還這裡麼嗎應該來謝幾價錢費團報實檢查經過時後當會們暫無為討論預處理確個條別認說誰詢談須願約據協',
                     '转顾问员专请帮让换给烦联系务对话与还这里么吗应该来谢几价钱费团报实检查经过时后当会们暂无为讨论预处理确个条别认说谁询谈须愿约据协')
_QUOTED = re.compile(r'「[^」]*」|『[^』]*』|“[^”]*”|"[^"]*"|(?<!\w)‘[^’]*’')
# An addressee and a request have to go together. A mention of a human, a
# service-hours question, or a guide included in a tour is not a mandate.
_ROLE = re.compile(
    r'(?:真人|人工)(?:客服|顾问|服务|专员)?|客服|顾问|专员|'
    r'(?<![a-z])(?:(?:live|real|human)\s+)?(?:(?:customer\s+service|travel)\s+)?'
    r'(?:agent|human|person|representative|advis[oe]r|consultant|operator|staff|support|someone)(?![a-z])')
_CONNECT = re.compile(
    r'(?:请问)?(?:你|您|我们?)?(?:可以|能否|能不能|可不可以|能)?(?:请|麻烦)?(?:你|您)?(?:直接|现在|先)?'
    r'(?:我(?:们)?)?(?:想要?|要|需要|希望)?(?:请|麻烦)?'
    # Manner or beneficiary between a request and its verb, within one clause.
    r'(?:(?:按|依|照|根据|为|替|用)[\u3400-\u9fff]{1,14})?'
    r'(?:帮(?:忙|我|我们)?|为我|给我)?(?:直接|现在)?'
    r'(?:转(?:接|到|给)?|换|找|呼叫|联系|安排|交给?|接通|接洽|让|与|跟|和)(?:一下|一个|个|一位|位|到|给|我|我给|我到)?\s*|'
    r'(?:please\s+)?(?:(?:can|could|would|may|will)\s+(?:you|i|we)\s+)?(?:please\s+)?'
    r'(?:(?:i|we)(?:\s+(?:want|need|would like|prefer)|[’\']d like)\s+(?:to\s+)?)?'
    # A coordinated instruction may first ask for automation to stop. Still
    # require a transfer verb and an addressee in the same customer clause.
    r'(?:(?:stop|end)\s+(?:the\s+)?(?:(?:automated|automatic|bot|ai)\s+(?:responses|replies|messages)|bot|chatbot)'
    r'\s+and\s+(?:please\s+)?)?'
    r'(?:(?:put|get)\s+(?:me|us)\s+in\s+(?:touch|contact)\s+with|'
    r'connect|transfer|switch|put|speak|talk|chat|reach|get|have|ask|let|hand)\s+'
    r'(?:(?:me|us|through|over|to|with|please|a|an|your|the|one of|speak|talk|chat)\s+)*')
_ADDRESS = re.compile(
    r'(?:请问)?(?:能否|可以|能不能)?(?:我(?:们)?)?(?:想|要|需要|希望)?(?:麻烦)?(?:请)?(?:由)?(?:一位|一个|个)?\s*|'
    r'(?:please\s+)?(?:(?:i|we)(?:\s+(?:need|want|prefer|would like)|[’\']d like)\s+|'
    r'(?:can|could|would|may)\s+)?(?:a\s+|an\s+|your\s+)?')
_RESPONSE = re.compile(r'(?:本人)?(?:来|帮我|给我|跟我|和我|为我)?'
                       r'(?:(?P<contact>接[手待管]|回[覆复电]|联系|协助|沟通|服务)|确认|核[对实]|回答|处理|聊|说|解答)|'
                       r'(?:please\s+)?(?:to\s+)?(?:call|contact|reply|respond|check|help|take over|answer|get back|follow up)\b')
_POLITE = re.compile(r'(?:服务)?(?:一下|吧|好吗|可以吗|行吗|吗|谢谢|please|pls|thanks)*')
_CONDITION = re.compile(r'如果|假如|要是|假设|除非|若|(?:等|到).{0,20}再转|才转(?:接)?(?:人工|真人)|'
                        r'\b(?:if|unless|when(?!\s+(?:do|does|did|is|are|will|can)\b)|only once|in case)\b')
_DECLINE = re.compile(r'(?:不(?:想|用|要|必|需要|想要|希望|转)|别|勿|无需|取消|撤回|先不|暂不|还没|并没)'
                      r'|\b(?:no|not|never|cancel|without)\b|n[’\']t\b')
_TRANSFER_TARGET = re.compile(r'转(?:[接交]|(?=了?[啦吧]?$))|交接|\b(?:transfer|connect|handoff|hand over)\b')
_CHARGE = re.compile(r'[收付免]费|加钱|\bfor\s+(?:(?:a|an|no|extra)\s+)*(?:free|charge|fee|cost)\b')
_RETRACT = re.compile(r'(?:那|还是|现在|等等|等一下|请)?(?:我想)?(?:先|暂时)?(?:不用(?:麻烦)?|不要|不必|不需要|'
                      r'取消(?:[刚剛]才的(?:要求|请求))?|算了|[没沒]事了|改主意|等等|等一下|暂缓|撤回)(?:了)?(?:啦|吧)?'
                      r'|(?:先|就|还是)?在这里(?:聊|说|回答|继续).*'
                      r'|(?:please )?(?:no(?: thanks)?|not now|never mind|nevermind|cancel(?: that| it)?|i changed my mind)')
_PROMPT = re.compile(r'(?:需要|要不要|是否要|是否需要|想不想|要我|需要我).*?(?:转接?|联系|安排)|'
                     r'\b(?:would you like|shall i|do you want|should i)\b.*?\b(?:transfer|connect|talk|speak|chat)\b')


def _text(value):
    return normalize('NFKC', value).casefold().translate(_HAN).strip()


def _offer(previous):
    """A bare acceptance needs the immediately preceding, delivered offer."""
    if (previous.get('direction') != 'outgoing' or previous.get('status') not in consultation.DELIVERED
            or previous.get('private')):
        return False
    text = _text(previous.get('content') or '')
    return bool(_PROMPT.search(text) and _ROLE.search(text) and text.endswith(('?', '吗', '呢'))
                and not re.search(r'[?？].+|还是|或者|\bor\b', text))


def _response(right):
    """Check the action and its complement, whether or not 本人 modifies the role."""
    action = _RESPONSE.match(right)
    if not action:
        return False
    tail = right[action.end():].strip()
    if _POLITE.fullmatch(tail):
        return True
    if tail.startswith(('过', '了', '的', '后', '(')):
        return False
    # A question about the contact itself is not an instruction to make it.
    # A substantive task (e.g. 核对费用 or 确认是否收费) can still have a question as its object.
    if not action['contact'] or re.match(r'(?:一下)?(?:我|这|那|关于|有关)', tail):
        return True
    if _CHARGE.match(tail) or re.match(r'(?:一下)?(?:要|会|需|得|多久|是否|有无|怎么|是不是)', tail):
        return False
    return action['contact'] in ('回覆', '回复') or not (_QUESTION.search(tail) or _CHARGE.search(tail))


def _request(left, role, right):
    # A request to connect can include a topic. A bare reference to someone
    # responding, by contrast, might only be a report of an earlier reply.
    # A change of mind may preface an explicit request. "or" by itself,
    # e.g. a choice between self-service and staff, never supplies consent.
    if left.startswith(('还是请', '还是麻烦', '还是想', '还是要')):
        left = left[2:]
    elif left.startswith('也请'):
        left = left[1:]
    if _CONNECT.fullmatch(left):
        if _CHARGE.match(right):
            return False
        return (_POLITE.fullmatch(right) or _response(right)
                or re.fullmatch(r'(?:right\s+)?now(?:\s+please)?', right)
                or re.match(r'(?:咨询|讨论|聊聊|谈谈|了解|询问|问|看看|说明|about\b|regarding\b|for\b|to\b)', right))
    if not _ADDRESS.fullmatch(left):
        return False
    if left.strip() and left.strip() not in ('请问', 'a', 'an', 'your'):
        return _response(right) or _POLITE.fullmatch(right)
    return (right in ('please', 'pls') or _RESPONSE.fullmatch(right)
            or not right and role.startswith(('真人', '人工', 'human', 'live', 'real')))


def _withdrawn(part, role):
    """Bind a refusal to the transfer or to a complete standalone retraction."""
    target = role or _TRANSFER_TARGET.search(part)
    if target and _DECLINE.search(part[:target.end()]):
        return True
    if role and _DECLINE.match(part[role.end():].strip()):
        return True
    if (target or _CHARGE.search(part)) and _CONDITION.search(part) and '就' in part:
        part = part.rsplit('就', 1)[1].strip()
    return bool(_RETRACT.fullmatch(part))


def _command_body(text):
    """Read a standalone command with a trailing UI note as one clause.

    Retain each part of an aside for cancellation checks. A conditional
    annotation never grants authority. This is not evidence of a click.
    """
    def command(m):
        stem, aside = m.group(1).strip(), m.group(2)
        role = _ROLE.search(stem)
        if (not role or role[0] == stem
                or not _request(stem[:role.start()], role[0], stem[role.end():].strip())):
            return m.group(0)
        for part in re.split(r'[。!?;,.\n]', aside):
            part = part.strip()
            if _withdrawn(part, _ROLE.search(part)):
                return part
        # Only a message, wait instruction or delivery preference is incidental.
        # Do not let punctuation inside a note create a separate mandate.
        if (_CONDITION.search(aside) or _ROLE.search(aside) or _TRANSFER_TARGET.search(aside) or _CHARGE.match(aside)
                or re.search(r'[?吗呢]', aside)
                or not re.search(r'留个?言|等[候待]|[电電]话|文字|\b(?:wait|hold|messages?|calls?|text)\b', aside)):
            return stem + '(' + re.sub(r'[。!?;,.\n]', ' ', aside) + ')'
        return stem

    return re.sub(r'(?:^|(?<=[\n,;。!?.]))([^()\n,;。!?.]{1,64})\(([^()\n]{1,120})\)[ \t]*(?=$|[。!,;?.\n])',
                  command, text)


def _act(text, offered, conditional=False):
    """Resolve a citation over the full statement, including later reversals."""
    clean = _command_body(_QUOTED.sub(' ', _text(text)))
    result = None
    if '?' in re.split(r'[,。!;\n.]', clean, maxsplit=1)[0]:
        offered = False
    for sentence in re.split(r'[。!?;\n.]+', clean):
        conditional = conditional or _CONDITION.search(sentence)
        for fragment in sentence.split(','):
            part = fragment.strip(' \t~、')
            if not part:
                continue
            role = _ROLE.search(part)
            if _withdrawn(part, role):
                result = 'withdrawn'
            elif conditional:
                if role:
                    result = 'conditional'
            elif role:
                left, right = part[:role.start()], part[role.end():].strip()
                if _request(left, role[0], right):
                    result = 'confirmed'
            elif offered and (context_gap._affirmation(part) or part in {'yes please', 'please do', '转吧', '转接吧'}):
                result = 'confirmed'
            offered = False
        conditional = False
    return result


def evidence(context, pending, source_id):
    """Authenticate against history, use its order and ignore untrusted sources."""
    history = context.get('messages') or []
    excluded = (context.get('state') or {}).get('operator_resume_history_ids', [])
    titles = context.get('product_title_message_ids', [])
    routes = (context.get('skills') or {}).get('routes', {})
    indexed = {m['id']: m for m in pending if isinstance(m.get('id'), str)}
    current = []
    mandates, status = set(), 'unsubstantiated'
    previous = {}
    for message in history:
        key = message.get('id')
        if isinstance(key, str) and key in indexed and key not in excluded and key not in titles:
            text = message.get('content')
            if (isinstance(text, str) and text.strip() and indexed[key].get('content') == text
                    and consultation.source(history, key, 'incoming') is message
                    and not consultation.product_title_only(text, routes)):
                current.append(message)
                continuation = (len(current) > 1 and previous is current[-2]
                                and _CONDITION.search(_text(previous['content']))
                                and not _ROLE.search(_text(previous['content'])))
                act = _act(text, _offer(previous), continuation)
                if act:
                    status = act
                    if act == 'confirmed':
                        mandates.add(key)
                    else:
                        mandates.clear()
        if (not message.get('private') and message.get('status') not in consultation.UNSENT):
            previous = message
    if source_id not in (None, '') and not any(m['id'] == source_id for m in current):
        status = 'stale_source'
    elif not current:
        status = 'no_customer_source'
    elif mandates and source_id not in (None, '') and source_id not in mandates:
        status = 'wrong_source'
    return status, current


# Only a complete bare tour-price question can reuse the existing direct action.
# Do not infer a request to quote from a loaded offer, dates or a transfer reason.
_FARE = re.compile(r'(?:请问|想问)?(?:这[个条]团(?:的)?)?(?:团费|价[格錢钱]|费用|报价|多少[錢钱])'
                   r'(?:是?多少[錢钱]?|呢|吗)?|how much(?: is (?:it|the tour))?|(?:tour )?(?:price|fare|cost)\??')
_PENDING = {
    'zh-Hant': '這個細節還需要核實，目前無法確認。',
    'zh-Hans': '这个细节还需要核实，目前无法确认。',
    'en': 'I still need to check that detail before I can confirm it.',
}


_TRANSFER = re.compile(r'(?:已(?:经)?|会|马上|将|正在|这就)(?:为您|帮您)?(?:转[给接交达]|转(?:人工|真人)|通知|接管)'
                       r'|\b(?:transfer(?:ring|red)?|connect(?:ing|ed)?|forward(?:ing|ed)?|notify|hand over)\b')
_QUESTION = re.compile(r'(?:\?|吗|多少|几[位人天]|有无|能否|请(?:先)?(?:回答|介绍)|\b(?:what|how|which|when)\b)')


def _independent(context, decision):
    """Keep whole standalone answers. Never turn a transfer promise into a reply."""
    from app.reception_v3.lead_assist import _TRANSFER_CLAIM, direct_answer

    messages = []
    for message in decision.get('messages') or []:
        text = message.get('text') or ''
        if (message.get('purpose', 'reply') == 'reply' and not _TRANSFER_CLAIM.search(text)
                and not (_ROLE.search(_text(text)) and _TRANSFER.search(_text(text)))):
            messages.append(message)
    answer = dict(decision, action='reply', messages=messages, handoff_type='other', handoff_reason='',
                  notify_contact=False, start_introduction=False, reference_introduction_route='',
                  answer_before_introduction=False, company_inquiry='', followup_checkpoint='',
                  next_check_minutes=None, await_customer='', reason='requested_independent_answer')
    answer.pop('handoff_message_id', None)
    return answer if direct_answer(context, answer) else None


def _separate_question(current):
    """Do not generate an unsolicited reply to a standalone cancellation or hold."""
    for message in current:
        for part in re.split(r'[,。!;\n]|(?<=\?)', _text(message['content'])):
            if not _ROLE.search(part) and not _CONDITION.search(part) and _QUESTION.search(part):
                return True
    return False


def recover(context, decision, current, status, *, replay):
    """A missing or stale mandate never authorizes a new owner or a new outreach."""
    from app.reception_v3 import markets, party_quotes
    from app.reception_v3.decision_recovery import customer_state, price_notice
    from app.reception_v3.runtime import Decision

    safe = customer_state(decision)
    state = context.get('state') or {}
    base = dict(**safe, stop_followup=True, interrupt=True, substantive_reply=False)
    if (not context.get('messages') and not context.get('buffered_questions')
            and context.get('event') in (None, 'customer_message') and replay):
        # Imported decisions from before turn inputs were recorded cannot be
        # replayed as consent or as permission to resume automated replies.
        return Decision(**base, action='handoff', handoff_type='other', reason='requested_history_review',
                        handoff_reason='缺少原始客户轮次，请人工核对后决定是否恢复。').model_dump()
    quiet = Decision(**base, action='wait', reason='requested_review_pending').model_dump()
    if (not current or safe['opt_out'] or state.get('opt_out') or state.get('handoff')
            or state.get('human_followup') or any(m.get('attachments') for m in current)):
        return quiet

    role = any(_ROLE.search(_text(m['content'])) for m in current)
    if status == 'wrong_source' or (status == 'stale_source' and role):
        return quiet
    if answer := _independent(context, decision):
        return answer

    bundle = context.get('skills') or {}
    locale = markets.reply_locale(bundle, context.get('profile'), decision['profile'])
    if locale not in _PENDING:
        return quiet
    base['profile']['reply_locale'] = locale
    text = _text(current[0]['content']).strip('。!? .') if len(current) == 1 else ''
    if _FARE.fullmatch(text):
        route = context.get('route_variant')
        profile = context.get('profile') or {}
        if (not replay and route and route in bundle.get('routes', {}) and not bundle.get('market')
                and route in bundle.get('routing', {}).get('enabled_route_variants', [route])
                and context.get('now') and profile.get('discussion_route') in (None, '', route)
                and not context.get('route_understanding') and not context.get('open_checks')
                and locale == markets.reply_locale(bundle, profile)):
            fare = party_quotes.starting_fare(context, route) or {}
            if fare.get('script_id') and party_quotes.direct_action(fare['script_id'], route):
                # Leave expansion, price checks and delivery to the normal validators.
                return Decision(**base, messages=[dict(script_id=fare['script_id'], route=route,
                                is_trip_quote=True, include_itinerary=False)], reason='requested_fare').model_dump()
        notice = price_notice(locale)
    elif not _separate_question(current):
        return quiet
    else:
        notice = _PENDING[locale]
    return Decision(**base, messages=[dict(text=notice, include_itinerary=False)],
                    reason='requested_pending_check').model_dump()
