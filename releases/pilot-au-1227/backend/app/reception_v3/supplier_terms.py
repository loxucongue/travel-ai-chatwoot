"""Scope execution receipts separately from travel advice.

A catalogue or a conversation can explain the service. Neither provides a
reservation, assigned guide, seat or change order. This worker has no supplier
write capability. Inspect only affirmative execution claims in outgoing drafts.
"""
import re
from unicodedata import normalize

from app.reception_v3 import markets


# These are effects on a supplier, not topics or trigger words in the customer's
# question. A recommendation, description or conditional plan needs no receipt.
_SUBJECTS = {
    'seats': r'軟臥|硬臥|[上下中臥][舖鋪]|列車|火車|高鐵|鐵路|車票|\b(?:train|berth|sleeper)\b',
    'staffing': r'司機|導遊|導領|人員|陪同|接送|包車|用車|專車|\b(?:driver|guide|vehicle|car|transfer)\b',
    'lodging': r'住宿|飯店|酒店|民宿|房型|房間|床位|旅[館馆店]|\b(?:hotel|room|lodging|accommodation)\b',
    'meals': r'含餐|餐標|餐費|用餐|餐廳|餐食|\b(?:meals?|restaurant|dinner)\b',
    'flight': r'機票|機位|航班|\b(?:airfare|flight)\b',
    'arrangement': r'名額|出團|加座|預訂|訂位|門票|行程|席位|\b(?:booking|reservation|tour|departure)\b',
}
_SUBJECTS = {k: re.compile(v) for k, v in _SUBJECTS.items()}
_SCRIPT = str.maketrans('软卧铺车铁导游员专饭间标费厅机额团预订门务证确经为帮这边们让会够给过发单来变锁没须刚实无请说议马评飞开卖后时结顾问较档级换馆联络电话资验还个满认',
                        '軟臥鋪車鐵導遊員專飯間標費廳機額團預訂門務證確經為幫這邊們讓會夠給過發單來變鎖沒須剛實無請說議馬評飛開賣後時結顧問較檔級換館聯絡電話資驗還個滿認')
_RECEIPT = re.compile(
    r'(?:已[經]?|確實|剛剛)(?:由我們|替您|為您|幫您|幫你|為您們)?(?:預訂|訂[好下妥]|安排|確認[好下]|保留|鎖定|出票|訂位|落實|排定|訂購|分配)'
    r'|(?:已|就|都)(?:確定|定下來|敲定|安排[好妥]|訂[好妥])了'
    r'|(?:保證|一定)(?:有|會有|可以|能|同|訂到|買到|安排|保留|成行|出團|拿到|住|全程)'
    r'|(?:就|會)照[^。！？，,]{1,12}安排'
    r'|\b(?:(?:we|i)(?: have|[\'’]ve)?(?: already)? (?:booked|reserved|assigned|secured|guarantee)|'
    r'(?:is|are|been|was|were) (?:already )?(?:booked|reserved|assigned|guaranteed|secured))\b')
# These are positive attestations of external facts. A reference property
# is not a replacement guarantee, and a channel listing is not proof that a
# card seen by the customer is genuine. No customer utterance triggers this.
_PROPERTY = r'(?:hotel|room|accommodation)'
_EQUIVALENT = (rf'(?:(?:another|an?) )?(?:(?:equivalent|same[- ]standard) {_PROPERTY}'
               rf'|(?:alternative )?{_PROPERTY} of (?:the same|equivalent) standard)\b')
_ATTESTATIONS = {
    'lodging': re.compile(
        r'(?:會|保證|一定)(?:幫您|為您)?(?:更?換成?|改[住成]|提供|安排)(?:同一?個?(?:等?級|檔次)|相同等級)'
        r'(?:的?(?:住宿|飯店|酒店|旅館|旅店|民宿|房[型間])|(?=[。.!]|$))'
        rf"|\b(?:will|['’]ll|guarantee to) (?:provide|arrange|book|replace it with) {_EQUIVALENT}"
        rf"|\b{_EQUIVALENT} will be (?:provided|arranged|booked)\b"),
    'contact_proof': re.compile(
        r'名片(?:上|裏|裡)?的?(?:聯[絡繫系](?:方式|資料)|電話)?(?:也|都|確實)?(?:就?是|確定|已驗證)(?:真的|真實|有效|本公司|我們的)'
        r'|\b(?:business card is|(?:contact )?details on (?:(?:the|your|this|that) )?(?:business )?card are) '
        r'(?:genuine|authentic|verified)\b'
        r"|\b(?:we|i)(?: have|['’]ve)? (?:verified|authenticated) (?:the|your|this|that) business card\b"),
}


# An unpriced custom proposal has no agreed staffing or meal package.
_INCLUSION = re.compile(
    r'(?:全程|一路|從頭到尾)(?:都|是|由|會|安排){0,3}同一(?:位|個|名)|(?:變成|改為|改成|改成了)含餐'
    r'|\b(?:the )?same guide (?:throughout|for the entire)\b')
_CLAUSE = re.compile(r',|但是?|不過|\bbut\b|\band\b(?=\s+\w+ you\b[^,]*\?)')
_VERIFY = re.compile(
    r'是否|是不是|能否|不確定|待核|(?:需要?|要|請)(?:先|再)?(?:核|確認)'
    r'|\b(?:whether|is it|(?:need(?:s)? to|please) (?:check|verify|confirm))\b')
_UNCERTAIN = re.compile(
    rf'{_VERIFY.pattern}|尚未|還[沒未]|不(?:能|可|會|一定|保證|代表)|無法|沒有|想要|如果|假如|若|建議|希望|如能|以便'
    r"|(?:您|你)(?:們)?(?:自己|自行|說|問)|\b(?:not|never|cannot|unable|if)\b|n[’']t\b")
_CUSTOMER_ACTION = re.compile(r"(?:您|你)(?:們)?已|\byou(?: have|['’]ve)\b")
# Distinguish a condition that triggers substitution from uncertainty
# about the substitution itself ("if full we will" vs "check if we will").
_PRECONDITION = re.compile(r'if\s+.+\s+(?:we|i)|(?:如果|假如|若).+(?:我們?|滿房|客滿)')

# A timer or advisor task cannot observe a ticket release or a berth result.
# Require the outside event, our own immediate undertaking and its flight
# subject together. A customer's plan or an offer of assistance is not one.
_RELEASE = r'(?:放票|開[售賣]|配票|[舖鋪]位(?:確定|結果)|票務結果)'
_TICKET_EVENT = re.compile(
    rf'一{_RELEASE}|{_RELEASE}(?:之?[後時]|一出)'
    rf'|(?:一旦|等|待|若|如果|當)[^,]{{0,18}}(?:{_RELEASE}|[上下][舖鋪]|[舖鋪]位)'
    r'|\b(?:when|once|if|after|as soon as)\b[^,]{0,60}\b(?:berths?|(?:seats?|tickets?) '
    r'(?:go on sale|(?:are|become) (?:available|unavailable|released|assigned)))\b')
_IMMEDIATE_ACTION = re.compile(
    r'(?P<zh>(?:我們?|顧問)(?:這邊)?(?:就會?|會)?(?:(?:在|等|待)[^,]{1,18}[後時])?'
    r'(?:立即|立刻|馬上|第一時間)(?:[幫為替][您你]們?)?(?:評估|查|核對|比較|看|改訂|訂|確認))'
    r"|\b(?:we|i)(?:['’]ll| will) (?:immediately )?(?:check|compare|assess|review|rebook|book)\b")
_DENIAL = re.compile(r"(?:不能|無法|不)(?:保證|承諾)|\b(?:not|cannot|can['’]t|never) (?:promise|guarantee)\b")
_IMMEDIACY = re.compile(r'(?<!not )\b(?:immediately|right away|at once)\b')
_COMPARE = {
    'zh-Hant': '可以先把飛機列為備選，等票務結果出來，再比較能銜接的航班、餘位和差價',
    'zh-Hans': '可以先把飞机列为备选，等票务结果出来，再比较能衔接的航班、余位和差价',
    'en': 'Once you have the ticket details, you can compare flight times, seat availability and fares',
}


def _flight_watch(sentence):
    event = _TICKET_EVENT.search(sentence)
    if not event or '?' in sentence:
        return False
    for action in _IMMEDIATE_ACTION.finditer(sentence):
        if _DENIAL.search(sentence[:action.start()]):
            continue
        target = sentence[action.start():].split(',', 1)[0]
        if not (_SUBJECTS['flight'].search(target) or re.search(r'改飛|\bflights\b', target)):
            continue
        if action['zh'] or event[0].startswith('as soon as') or _IMMEDIACY.search(target):
            return True
    return False


def _asserted(pattern, clause):
    proof = pattern.search(clause)
    if not proof:
        return False
    before = clause[:proof.start()].strip()
    if pattern is _ATTESTATIONS['lodging'] and _PRECONDITION.fullmatch(before):
        return not _VERIFY.search(before)
    # A qualifier can overlap the action (不保證, 您已預訂). Test its
    # start position, leaving any later, unrelated caveat out of scope.
    if pattern is _RECEIPT and _CUSTOMER_ACTION.search(clause[:proof.end()]):
        return False
    qualifier = _UNCERTAIN.search(clause)
    return not qualifier or qualifier.start() >= proof.start()


def _effects(sentence, proposed, preceding):
    """A caveat or a question qualifies only the assertion in its own clause."""
    kinds = [k for k, subject in _SUBJECTS.items() if subject.search(sentence)]
    found = set()
    for clause in _CLAUSE.split(sentence):
        if '?' in clause:
            continue
        for topic, pattern in _ATTESTATIONS.items():
            if topic == 'lodging' and topic not in kinds:
                continue
            if _asserted(pattern, clause):
                found.add(topic)
        if _asserted(_RECEIPT, clause) or (proposed and _asserted(_INCLUSION, clause)):
            if kinds:
                found.add(next((k for k in kinds if _SUBJECTS[k].search(clause)), kinds[0]))
            else:
                # "It has been reserved" cannot outlive the disputed object.
                found.update(preceding)
    return found


def _claims(text, proposed, locale=None):
    """Keep independent sentences, never a fragment of a disputed undertaking."""
    units = re.split(r'([。!！?？;；\n]+|(?<!\d)\.(?!\d)|\.(?=\s|$))', text or '')
    units.append('')  # No closing punctuation on the last unit.
    found, retained, compared = set(), [], False
    preceding = set()
    for body, ending in zip(units[::2], units[1::2]):
        sentence = normalize('NFKC', body + ending).translate(_SCRIPT).lower()
        effects = _effects(sentence, proposed, preceding)
        preceding = effects
        if _flight_watch(sentence):
            if effects or locale not in _COMPARE:
                effects.add('flight')
            else:
                body = re.sub(r'\S.*', _COMPARE[locale], body)
                compared = True
        if effects:
            found.update(effects)
        else:
            retained.append(body + ending)
    return found, ''.join(retained).strip(), compared


def requires_receipt(text, *, proposed=False):
    """A positive result requires a service object AND an asserted effect."""
    return _claims(text, proposed)[0]


_TERMS = {
    'seats': ('車票和鋪位', '车票和铺位', 'ticket and berth availability'),
    'staffing': ('用車、接送和司導配置', '用车、接送和司导配置', 'the vehicle, transfers and guide arrangements'),
    'lodging': ('住宿和房況', '住宿和房况', 'the accommodation and availability'),
    'meals': ('餐標及含餐範圍', '餐标及含餐范围', 'which meals are covered and at what cost'),
    'flight': ('航班和機位', '航班和机位', 'flight and seat availability'),
    'arrangement': ('這項安排', '这项安排', 'these arrangements'),
    'contact_proof': ('您提到的聯絡資料', '您提到的联系资料', 'the contact details you received'),
}


def pending(topics, locale):
    index = {'zh-Hant': 0, 'zh-Hans': 1, 'en': 2}[locale]
    names = [words[index] for k, words in _TERMS.items() if k in topics]
    if index == 2:
        return 'We still need to check ' + ' and '.join(names) + (
            '.' if topics == {'contact_proof'} else '. Nothing has been booked.')
    return '、'.join(names) + ('還需要另行核實，目前尚未確認。' if index == 0 else '还需要另行核实，目前尚未确认。')


def project(context, decision, log, *, service_topics=None, rail_topics=None, typed=False):
    """Turn unsupported actions into conditional advice or a pending answer.

    Keep every independent message. A multi-purpose action with a quote or
    asset cannot be projected independently: it must pass normal action repair.
    """
    from app.reception_v3.party_quotes import structured_quote
    from app.reception_v3.route_understanding import DecisionContractError
    from app.reception_v3.runtime import Message
    if decision['action'] != 'reply':
        return service_topics, rail_topics
    bundle = context['skills']
    if bundle.get('market'):
        from app.reception_v3 import market_terms
        market_terms.project(context, decision, log)
    route = decision.get('route_variant') or context.get('route_variant')
    proposed = not (bundle.get('routes') or {}).get(route) or decision['profile'].get('guest_segment') == 'custom'
    topics, projected, independent = set(), set(), []
    locale = markets.reply_locale(bundle, context.get('profile'), decision['profile'])
    for m in decision['messages']:
        blocked, replacement, compared = _claims(m.get('text'), proposed, locale)
        if not blocked and not compared:
            independent.append(m)
            continue
        if (structured_quote(m) or m.get('asset_keys') or m.get('budget') or m.get('material_rule_id')
                or m.get('script_id') or m.get('purpose') != 'reply' or m.get('question_topic')):
            raise DecisionContractError('拆开独立报价和未确认的预订。仅按已有依据说明服务范围，实际预订没有回执。')
        if replacement:
            independent.append(dict(m, text=replacement))
        if compared:
            projected.add('flight')
        topics.update(blocked)
    if not topics and not projected:
        return service_topics, rail_topics
    log['unconfirmed_services'] = sorted(topics | projected)
    if topics and typed:
        services = list(service_topics) if isinstance(service_topics, list) else []
        rail = list(rail_topics) if isinstance(rail_topics, list) else []
        if 'seats' in topics:
            rail.append('seat')
        services.extend(sorted(topics - {'seats'}))
        service_topics, rail_topics = services, rail
    elif topics:
        if locale not in ('zh-Hant', 'zh-Hans', 'en'):
            raise DecisionContractError('预算或行程建议不构成预订，请按当前对话语言说明仍待确认的服务。')
        notice = pending(topics, locale)
        if not any(m.get('text') == notice for m in independent):
            independent.append(Message(text=notice, include_itinerary=False).model_dump())
    decision['messages'] = independent
    return service_topics, rail_topics


def resolve_single_check(context, decision, ownership, source_id, services, log):
    """A non-exclusive, single service check cannot by itself assign the whole enquiry.

    Applies only in the existing outside-catalogue consultation mode. No
    recognition of a topic alone can trigger an action or create a task.
    Explicit transfers and a cited need to change owner keep their own path.
    """
    from app.reception_v3 import advisor_checks, requested_handoff
    from app.reception_v3.contact_policy import fresh_questions
    from app.reception_v3.decision_recovery import customer_state
    from app.reception_v3.runtime import Decision, Message

    if (not ownership or 'custom_request' not in ownership
            or decision['action'] != 'handoff' or decision['handoff_type'] != 'knowledge'
            or decision['company_inquiry'] or decision['notify_contact'] or decision['opt_out']
            or context.get('route_variant') or context.get('profile', {}).get('discussion_route')
            or context.get('state', {}).get('handoff')):
        return decision
    current = fresh_questions(context)
    if len(current) != 1 or current[0].get('attachments'):
        return decision
    key = current[0]['id']
    if source_id == key and decision['handoff_reason'].strip():
        return decision
    if requested_handoff.evidence(context, current, source_id)[0] == 'confirmed':
        return decision
    topics = ({x for x in services if isinstance(x, str) and x in advisor_checks.SERVICE_TOPICS}
              if isinstance(services, list) else set())
    if not topics:
        # A single named service can supply a pending subject, never a
        # booking or a fare. Do not guess which part of a mixed request.
        subject = normalize('NFKC', current[0]['content']).translate(_SCRIPT).lower()
        topics = {k for k, pattern in _SUBJECTS.items() if pattern.search(subject)}
    if len(topics) != 1 or 'arrangement' in topics or not topics.issubset(_TERMS):
        return decision
    safe = customer_state(decision)
    reply = requested_handoff._independent(context, decision)
    if not reply:
        reply = Decision(**safe, stop_followup=True, interrupt=True).model_dump()
    locale = markets.reply_locale(context['skills'], context.get('profile'), reply['profile'])
    if locale not in ('zh-Hant', 'zh-Hans', 'en'):
        return decision
    log['service_check_only'] = sorted(topics)
    reply['reason'] = 'service_check_only'
    reply['messages'].append(Message(text=pending(topics, locale), include_itinerary=False).model_dump())
    return reply
