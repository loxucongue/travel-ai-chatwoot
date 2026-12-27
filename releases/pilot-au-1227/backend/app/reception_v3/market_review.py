"""Customer-bound release of supplier price work for the inbound market catalogue.

The advisor interprets what is being asked. A service condition is independent of
chat language or passport. The worker can verify a source, date and product, not
create a booking. Missing authority cannot silently transfer the whole thread.
"""
from datetime import date, datetime
import re
from zoneinfo import ZoneInfo

from app.reception_v3 import markets, traveler_refs
from app.reception_v3.requested_handoff import (
    _CONDITION, _DECLINE, _QUOTED, _RETRACT, _text, evidence as request_evidence,
)
from app.reception_v3.consultation import source, product_title_only
from app.reception_v3.contact_policy import fresh_questions

_ACTIONS = {
    'au_guest': {'service_quote': '客户明确询问外宾独立行程的整团或每人团费'},
    'au': {'guide_terms': '仅比较中文与其他导游条件，解释后继续',
           'guide_quote': '客户委托核实非中文导游的费用或档期',
           'short_notice': '已知参团日且确用外国护照，填traveler、passport_use、tour_start'},
}
_RECEIPT = '_service_review'
_BASE = {'kind', 'route', 'message_id'}
_NOTICE = {'document_message_id', 'traveler', 'passport_use', 'tour_start'}

_CHECK = {
    'zh-Hans': '这项安排还需要单独核实，暂时不能确认。其他行程问题可以继续在这里聊。',
    'zh-Hant': '這項安排還需要單獨核實，暫時不能確認。其他行程問題可以繼續在這裡聊。',
    'en': 'That detail still needs checking. We can continue going over the rest of your trip here.',
}


def policy(bundle):
    if (bundle.get('market') or {}).get('id') not in ('au_page', 'au_zh', 'au_intl'):
        return {}
    return {r: info['family'] for r, info in bundle['routes'].items() if info.get('family') in _ACTIONS}


def attach(fields, bundle):
    choices = policy(bundle)
    if not choices:
        return
    actions = {k: v for f in dict.fromkeys(choices.values()) for k, v in _ACTIONS[f].items()}
    properties = {'kind': {'enum': list(actions)}, 'route': {'type': 'string', 'enum': list(choices)},
                  'message_id': {'type': 'string', 'description': '本轮客户消息 ID'}}
    if 'short_notice' in actions:
        properties.update({
            'commission': {'type': 'string', 'maxLength': 120,
                           'description': '仅guide_quote，引用本轮委托查询双语/外语导游费用或档期的原话，比较条件不用'},
            'document_message_id': {'type': 'string', 'description': '证件事实不在当条时给其原消息ID'},
            'traveler': {'type': 'string', 'pattern': traveler_refs.SLOT},
            'passport_use': {'type': 'string', 'maxLength': 80,
                             'description': '仅short_notice，引用此人本次用外国护照的原话短语，不含号码'},
            'tour_start': {'type': 'string', 'description': '仅short_notice，本轮明确进藏参团日YYYY-MM-DD，不是航班日'},
        })
    fields['service_review'] = {
        'type': 'object', 'properties': properties, 'required': ['kind', 'route', 'message_id'],
        'additionalProperties': False,
        'description': ('只在以下业务条件有依据时提交，route 引用本入口产品。'
                        '需人工核价或临近出发才交接，action=handoff、handoff_type=knowledge。'
                        '未确定服务或只比较时 reply。' + '；'.join(f'{k}={v}' for k, v in actions.items())),
    }


# A citation can omit a negation or an adjacent correction. Only check an
# already proposed commission; none of these checks creates one.
_ORDER = re.compile(
    r'(?:请(?!问)|麻[烦煩]|帮(?:我|忙)|[能可]否).{0,12}(?:[核查报]|确认|问一?下)|'
    r'^(?:[核查](?:一?下|[档檔]期|[实对询詢])|报个?价)|'
    r'^(?:(?:please|can you|could you|would you)\s+)*(?:check|quote|confirm)\b|'
    r'^(?:please|(?:can|could|would) you)\s+(?:\w+\s+){0,4}an?\s+(?:\w+\s+){0,2}(?:quote|quotation)\b')
_TRANSIT = re.compile(r'[飞飛]|航班|[机機]票|火[车車]|\b(?:flights?|fly(?:ing)?|train)\b')


_CHECK_SUBJECT = re.compile(r'(?:[双雙]语|[双雙]語|英[文语語]|外[文语語])(?:[导導][游遊]|[讲講]解)|'
                            r'\b(?:english(?:[- ]speaking)?|bilingual) (?:tour )?guid(?:e|es|ing)\b')
_TOUR_FEE = re.compile(r'团费|费用|价格|价钱|多少(?:钱|澳[元币幣]|人民[币幣])|报(?:个|一?下)?价|'
                       r'\b(?:prices?|pricing|costs?|quote|quotation|how much|tour fare)\b')
_SINGLE_ITEM = re.compile(r'房差|[单單]房|小费|加价|[门門]票|[签簽][证證]|'
                          r'\b(?:room|tip|tipping|visa|supplement|admission|ticket)\b')


# H3:505–528 concerns a price for an itinerary. H4:219–236 also
# describes private tours. Neither a private group nor the language of a
# guide alone identifies the contract on a shared page.
_GUEST_PRODUCT = re.compile(
    r'(?:外[宾賓]|英[文语語]|[双雙][语語])(?:[一二三四五六七八九十\d]+[日天])?'
    r'(?:[独獨]立|私人)?[包整]?(?:团|[线線]|行程|安排|方案)|'
    r'\b(?:english(?:[- ](?:speaking|guided))?|bilingual|international)(?: (?:private|independent))?(?: group)? '
    r'(?:tours?(?! guid)|trips?|itinerary|package)\b')
_TOUR_SUBJECT = re.compile(
    r'团费|包团|(?:[独獨]立|私人)(?:团|行程|安排)|\b(?:tours?(?! guid)|trips?|itinerary|package)\b')
_FARE_REQUEST = re.compile(
    r'多少|报(?:个|一?下)?价|(?:团费|费用|价格|价钱)(?:呢)?\s*$|'
    r'\b(?:how much|quote|quotation|(?:prices?|cost|fare) (?:for|of))\b|'
    r'(?:^\s*|\bwhat\b.*\b|\b(?:tour|trip|package) )(?:prices?|pricing|costs?|fare)'
    r'(?: per person)?(?: in (?:aud|cny|rmb))?(?: please)?\s*$')


def _service_fee(context, current, key, active):
    """Corroborate a proposed private-tour handover, never initiate one."""
    status, pending = request_evidence(context, current.values(), key)
    if status not in ('unsubstantiated', 'confirmed'):
        return False
    text = _QUOTED.sub(' ', _text(current[key]['content']))
    # Count all approved products, including those without a handover
    # action. A Harbin question cannot authorize a Tibet quote.
    unbound = not active and any(s.get('family') != 'au_guest' for s in context['skills']['routes'].values())
    guide = _CHECK_SUBJECT.search(text)
    if guide:
        # "How much for an English guide on the tour?" prices the guide.
        # "How much for a tour with an English guide?" prices the tour.
        before = text[:guide.start()]
        target = before if guide[0].isascii() and _TOUR_FEE.search(before) else text
        if not _TOUR_SUBJECT.search(target):
            return False
    if unbound and not (guide or _GUEST_PRODUCT.search(text)):
        return False
    condition, comma, _ = text.partition(',')
    if comma and _CONDITION.search(condition) and ('价' in condition or _TOUR_FEE.search(condition)):
        return False
    start = next(i for i, m in enumerate(pending) if m['id'] == key)
    authority = False
    for msg in pending[start:]:
        clean = _QUOTED.sub(' ', _text(msg['content']))
        for part in re.split(r'[,。.!?;\n]', clean):
            if _RETRACT.fullmatch(part.strip()) or (_TOUR_FEE.search(part) and _DECLINE.search(part)):
                authority = False
            elif (msg['id'] == key and _TOUR_FEE.search(part) and _FARE_REQUEST.search(part)
                  and (re.search(r'团费|\btour (?:price|fare|cost)\b', part)
                       or not (_TRANSIT.search(part) or _SINGLE_ITEM.search(part)))):
                authority = True
    return authority


def _guide_order(context, current, key, quote):
    body = current[key]['content']
    if not isinstance(quote, str) or not 2 <= len(quote.strip()) <= 120 or quote not in body:
        return False
    status, pending = request_evidence(context, current.values(), key)
    if status not in ('confirmed', 'unsubstantiated'):
        return False
    clean = _QUOTED.sub(' ', _text(body))
    before, phrase, after = clean.partition(_text(quote))
    if not phrase or phrase in after:
        return False
    lead, _, left = re.split(r'[。.!?;\n]', before)[-1].rpartition(',')
    right = re.split(r'[,。.!?;\n]', after, maxsplit=1)[0]
    request, _, tail = (left + phrase + right).strip().rstrip('。.!?;').partition(',')
    order = _ORDER.search(request)
    if not _CHECK_SUBJECT.search(request):
        # A prior preference may resolve "check their availability", but
        # cannot change a new request about the Mandarin service.
        if (not traveler_refs.needs_other_guide(context.get('profile'))
                or re.search(r'中文[导導][游遊]|\b(?:chinese|mandarin)(?:[- ]speaking)? guide\b', request)):
            return False
    # H4:219–236. Verify the work being commissioned in the same clause.
    # Confirming what a guide does or comparing inclusions isn't a new quote.
    work = re.search(r'[档檔]期|费用|价格|报价|\b(?:availab(?:le|ility)|free on|quotes?|quotation|prices?|costs?|fees?)\b',
                     request)
    compare = re.search(r'同(?:一[个個]?)?价|一[样樣]|相同|\bsame (?:price|fee|cost|rate)\b|'
                        r'\b(?:is|costs?) (?:the )?same\b', request)
    if not work or compare or _SINGLE_ITEM.search(request):
        return False
    if (not order or _TRANSIT.search(request) or _DECLINE.search(request)
            or _CONDITION.search(lead + request[:order.start()]) or re.search(r'[。.!?;\n]', request)):
        return False
    # Include later customer turns in this same batch, not a channel refusal.
    index = next(i for i, m in enumerate(pending) if m['id'] == key)
    rest = [tail, after, *(_QUOTED.sub(' ', _text(m['content'])) for m in pending[index + 1:])]
    return not any(_RETRACT.fullmatch(part.strip()) or
                   (_DECLINE.search(part) and re.search(r'[核查报]|确认|\b(?:check|quote|confirm)\b', part))
                   for text in rest for part in re.split(r'[,。.!?;\n]', text))


def _later_messages(current, key):
    """A historical citation comes before the entire fresh inbound batch."""
    keys = list(current)
    return keys[keys.index(key) + 1:] if key in current else keys


def _tour_day(context, current, key, day):
    """Corroborate one tour start in the cited turn without saving a date."""
    from app.reception_v3 import fare_date_source
    from app.reception_v3.seasonal_quotes import explicit_date_window

    travel = (context.get('route_understanding') or {}).get('travel_time') or {}
    if (travel.get('date_scope') == 'whole_trip'
            or travel.get('task') in ('clarify_scope', 'check_actual_connections', 'explain_connections')
            or any(travel.get(k) and travel[k] != day.isoformat() for k in ('start', 'end'))):
        return False
    # A second date, incomplete year or ambiguous DD/MM cannot substantiate
    # the proposed day, even if one interpretation matches the proposal.
    dates = fare_date_source.current(context) or {}
    expected = [[day.year, day.month, day.day]]
    if dates.get('sources') != [key] or dates.get('parts') != expected:
        return False
    clean = _QUOTED.sub(' ', _text(current[key]['content']))
    clean = re.sub(r'(?<=\d),(?=\s*20\d{2}\b)', ' ', clean)
    # Keep the periods in a local-format date or an abbreviated month.
    sentences = re.split(r'[。!?;\n]|\.(?!\d|\s*20\d{2}\b)', clean)
    for index, sentence in enumerate(sentences):
        for part in sentence.split(','):
            if ((explicit_date_window(part) or {}).get('start') != day.isoformat()
                    and fare_date_source.international_parts(part) != expected):
                continue
            if (_CONDITION.search(sentence) or _TRANSIT.search(part) or _DECLINE.search(part)
                    or re.search(r'不是|原[本定]|未定|\b(?:or later|cancell?ed)\b', part)):
                return False
            # A subsequent withdrawal may not include a replacement date.
            later = [sentence.partition(part)[2], *sentences[index + 1:]]
            later.extend(_text(current[k].get('content') or '') for k in _later_messages(current, key))
            if any(_RETRACT.fullmatch(s.strip()) or re.fullmatch(
                    r'(?:已[经經]?)?改期了?|(?:actually )?not sure yet|postponed', s.strip(' ,。.!?'))
                    for s in later):
                return False
            return bool(re.search(
                r'[参參跟入开開]团|团期|(?:出[发發]|起程)(?:日|\s*$)|[进進]藏|[开開]始(?:当地|當地)?行程|'
                r'桃花(?:9|11|九|十一)[天日]|'
                r'\b(?:join(?:ing)?|start(?:ing)?)\b.{0,24}\b(?:tour|group|trip)\b|'
                r'\b(?:tour|trip|group)\s+(?:start|begin|depart|date\b)', part))
    return False


_DOCUMENT = re.compile(r'[護护]照|(?:回[乡鄉]|台胞|身份)[证證]|\b(?:passports?|home return permits?)\b')
_DOCUMENT_USE = re.compile(r'用|持(?!有)|拿|[带帶]着?|\b(?:uses?|using|travell?ing on)\b')


def _passport_source(message, quote, person, owners):
    """Check one quoted declaration. Never derive citizenship from a country list.

    A model's short-notice proposal identifies the intended use. Corroborate
    the cited statement in the actual visible text, not in other turns,
    an example, a question about documents or a different person's record.
    """
    if (not message or message.get('status') == 'withdrawn' or not message.get('content')
            or not isinstance(quote, str) or not 3 <= len(quote) <= 80 or re.search(r'\d', quote)):
        return False
    text = _QUOTED.sub('', _text(message['content']))
    phrase = _text(quote)
    if not phrase or text.count(phrase) != 1:
        return False
    match = re.search(r'[護护]照|\bpassports?\b', phrase)
    if not match:
        return False
    # The customer must qualify the passport. Neither a verb nor a
    # possessive ("use our passports") supplies the issuing jurisdiction.
    qualifier = _DOCUMENT_USE.split(phrase[:match.start()])[-1].strip()
    if not qualifier or re.fullmatch(r'[我自己本人们的是]+|(?:an?|the|my|our|his|her|their)(?: own)?', qualifier):
        return False
    start = text.index(phrase)
    prefix = text[:start + match.start()]
    clause = re.split(r'[,。.!?;\n]', prefix)[-1]
    before = _DOCUMENT.split(clause)[-1]
    after = text[start + match.end():]
    # A pointer is to a message, not to every person quoted within it.
    # Mixed declarations need an explicit owner and an unambiguous clause.
    if len(owners) < 2 and (_DOCUMENT.search(after) or not owners and _DOCUMENT.search(prefix)):
        return False
    if len(owners) > 1:
        first_person = re.search(r'我(?:本人|这次|会)?(?=使?用|持|拿|[带帶])|\bi (?:will |am )?(?:use|using)\b', before)
        if (person not in owners or bool(first_person) != (person == 'self')
                or not first_person and len(owners - {'self'}) != 1):
            return False
    if re.match(r'\s*[,。]?\s*(?:但是?)?(?:这[次回]|本次)?(?:我们?)?'
                r'(?:不(?:会再?)?(?:使?用|[带帶])了?(?=[,。.!?;\n]|$)|改用|[换換]用)', after):
        return False
    # H4:185–192 concerns the document actually used for entry. Owning
    # a second passport does not establish which document will be used.
    if (_CONDITION.search(before) or _DECLINE.search(before)
            or re.search(r'中国|中國|大[陆陸]|中[华華]人民共和[国國]|\b(?:chinese|prc|china)\b', before)
            or re.search(r'不(?:使用|持|是|拿|带|帶)|没|沒有|是否|什么|甚麼|哪[种種本]|'
                         r'\b(?:which|what|need)\b', before)):
        return False
    return bool(_DOCUMENT_USE.search(before)
                or re.match(r'\s*(?:入境|[进進]藏|for entry\b)', after))


def _short_notice(context, review, spec, current):
    """Recompute from a definite tour date rather than an example or Australian flight."""
    days = spec.get('passport_notice_days')
    if type(days) is not int or days < 1 or not context.get('now'):
        return False
    key = review.get('document_message_id') or review['message_id']
    person = review.get('traveler')
    if (not isinstance(key, str) or not isinstance(person, str) or not re.fullmatch(traveler_refs.SLOT, person)
            or ('document_message_id' in review and review['document_message_id'] != key)):
        return False
    profile = context.get('profile') or {}
    documents = [x for x in profile.get(traveler_refs.KEY) or []
                 if isinstance(x, dict) and x.get('topic') == 'document' and isinstance(x.get('traveler'), str)]
    latest = next((x for x in reversed(documents) if x.get('traveler') == person), None)
    owners = {x.get('traveler') for x in documents if x.get('message_id') == key and not x.get('withdrawn')}
    if latest:
        if latest.get('message_id') != key or latest.get('withdrawn'):
            return False
    elif (key not in current or len(current) != 1 or any(x.get('message_id') == key for x in documents)
          or person not in ('self', 'guest_1')):
        # A past or merged turn needs a per-traveller pointer. A pointer
        # already attributed to someone else cannot be borrowed either.
        return False
    doc = source(context.get('messages', []), key, 'incoming')
    if not _passport_source(doc, review.get('passport_use'), person, owners):
        return False
    # Do not carry a prior passport past an unassigned new document.
    # A new pointer for another person can coexist with the prior one.
    for mid in _later_messages(current, key):
        if _DOCUMENT.search(_text(current[mid].get('content') or '')) and not any(
                x.get('message_id') == mid and not x.get('withdrawn') for x in documents):
            return False
    try:
        zone = ZoneInfo(context['skills']['market']['timezone'])
        today = datetime.fromisoformat(context['now'].replace('Z', '+00:00')).astimezone(zone).date()
        day = date.fromisoformat(review['tour_start'])
    except (KeyError, TypeError, ValueError):
        return False
    return (review['tour_start'] == day.isoformat() and 0 <= (day - today).days < days
            and _tour_day(context, current, review['message_id'], day))


def _verified(context, options, decision, value):
    if not isinstance(value, dict) or value.keys() - (_BASE | _NOTICE | {'commission'}) or not all(
            isinstance(value.get(k), str) and value[k] for k in ('route', 'message_id', 'kind')):
        return None
    route, key, kind = value['route'], value['message_id'], value['kind']
    if kind not in _ACTIONS.get(options.get(route), {}):
        return None
    active = context.get('route_variant') or (context.get('profile') or {}).get('discussion_route')
    if active and options.get(active) != options[route]:
        # A question about terms cannot switch families. Use the existing
        # customer-bound selection proof, never a new model recommendation.
        from app.reception_v3.route_choice import selection_source
        if decision.get('route_variant') != route or selection_source(decision, context, None) != key:
            return None
    records = context.get('messages', [])
    current = {m['id']: m for m in fresh_questions(context) if m.get('id') and not m.get('attachments')}
    msg = source(records, key, 'incoming') or {}
    body = msg.get('content')
    if (key not in current or key in context.get('product_title_message_ids', [])
            or not body or msg.get('status') == 'withdrawn' or current[key].get('content') != body
            or product_title_only(body, context['skills']['routes'])):
        return None
    from app.reception_v3.route_choice import selection_scope

    # A comparison cannot give a different trip ownership of a new selection.
    selected, _ = selection_scope(decision, context, context.get('route_understanding'))
    if selected and selected != route:
        return None
    if kind == 'service_quote' and not _service_fee(context, current, key, active):
        return None
    if kind == 'guide_quote':
        # Commissioning a separate check needs a customer request. Omitted
        # or misattributed evidence leaves a normal comparison answerable.
        if not _guide_order(context, current, key, value.get('commission')):
            return 'guide_terms'
    if kind == 'short_notice' and not _short_notice(context, value, context['skills']['routes'][route], current):
        return None
    return kind


def resolve(context, decision, raw, log, *, replay=False):
    """No second model pass. Only a qualifying proposal can give up ownership."""
    from app.reception_v3.decision_recovery import customer_state
    from app.reception_v3.runtime import Decision

    options = policy(context['skills'])
    if not options or context.get('event') != 'customer_message' or context.get('state', {}).get('handoff'):
        return decision
    proposed = decision['action'] == 'handoff' and decision['handoff_type'] in ('knowledge', 'custom', 'other')
    if (not proposed and (not raw or decision['action'] != 'reply')
            or decision.get('company_inquiry') or decision['notify_contact'] or decision['opt_out']):
        return decision
    if replay and proposed:
        raw = decision.get(_RECEIPT)
    kind = _verified(context, options, decision, raw)
    if kind in ('service_quote', 'guide_quote', 'short_notice'):
        log['service_review'] = kind
        keep = _BASE | (_NOTICE if kind == 'short_notice' else {'commission'} if kind == 'guide_quote' else set())
        review = {k: v for k, v in raw.items() if k in keep}
        reason = _ACTIONS[options[raw['route']]][kind]
        from app.reception_v3.route_choice import selection_source
        chosen = decision.get('route_variant') == raw['route'] and selection_source(decision, context, None)
        return dict(decision, action='handoff', handoff_type='knowledge', messages=[], interrupt=True,
                    start_introduction=False, reference_introduction_route='', answer_before_introduction=False,
                    route_choice='selected' if chosen else 'unchanged', route_variant=raw['route'] if chosen else '',
                    handoff_reason=reason,
                    next_check_minutes=None, await_customer='', **{_RECEIPT: review})
    if not proposed and (kind != 'guide_terms' or decision['messages']):
        return decision
    route = context.get('route_variant') or (context.get('profile') or {}).get('discussion_route')
    if not kind and route and route not in options and not raw:
        return decision
    safe = customer_state(dict(decision, party_evidence=None))
    if replay or not fresh_questions(context):
        # Never generate a new reply on replay, or resurrect withdrawn work.
        log['service_review'] = 'stale'
        return Decision(**safe, action='wait', stop_followup=True, interrupt=True,
                        reason='requested_review_pending').model_dump()
    from app.reception_v3.requested_handoff import _independent
    if proposed and (independent := _independent(context, decision)):
        log['service_review'] = 'independent_reply'
        return independent
    locale = markets.reply_locale(context['skills'], context.get('profile'), decision['profile'])
    if locale not in _CHECK:
        return Decision(**safe, action='wait', stop_followup=True, interrupt=True,
                        reason='requested_review_pending').model_dump()
    terms = context['skills']['market'].get('guide_terms', {})
    guide = kind == 'guide_terms' and locale in terms
    log['service_review'] = 'guide_terms' if guide else 'scope_required'
    safe['profile']['reply_locale'] = locale
    return Decision(**safe, messages=[dict(text=(terms if guide else _CHECK)[locale])],
                    stop_followup=True, interrupt=True, reason='market_service_condition').model_dump()
