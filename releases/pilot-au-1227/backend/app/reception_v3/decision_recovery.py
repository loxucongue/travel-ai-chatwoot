"""Keep the first correction in the current transcript and identify repeated conflicts."""
from pydantic import ValidationError

from app.reception_v3 import markets
from app.reception_v3.route_understanding import DecisionContractError


class RepeatedDecisionConflict(DecisionContractError):
    """The same validation already failed after an in-turn correction."""


class RestrictedContactReply(DecisionContractError):
    """A contact action conflicts with a restriction recorded in this turn."""

    def __init__(self):
        super().__init__('restricted_contact_reply')


class ContactRecovery:
    """Only negative permissions survive a new candidate for the same inbound turn."""

    def __init__(self, context, source_locale):
        from app.reception_v3.contact_policy import contact_repair_scope
        self.enabled = contact_repair_scope(context)
        self.source_locale = source_locale if source_locale in markets.LOCALES else None
        self.locales = set()
        self.customer = None

    def observe(self, raw):
        if not self.enabled or raw.get('action', 'reply') != 'reply':
            return
        profile = raw.get('profile')
        # No party evidence, sales facts, route, contact details or copy from a rejected candidate.
        limited = customer_state(dict(profile=profile if isinstance(profile, dict) else {},
                                      opt_out=raw.get('opt_out') is True), self.customer)
        if limited['opt_out'] or limited['profile']:
            self.customer = dict(profile=limited['profile'], opt_out=limited['opt_out'])

    def apply(self, decision):
        if self.customer:
            decision['profile'].update(self.customer['profile'])
            if self.customer['opt_out']:
                decision['opt_out'] = True

    def validate(self, context, decision):
        from app.reception_v3.contact_policy import restricted_contact_reply
        if not self.enabled or not restricted_contact_reply(context, decision):
            return
        self.observe(decision)
        locale = decision['profile'].get('reply_locale')
        self.locales.add(locale if isinstance(locale, str) and locale in markets.LOCALES else None)
        raise RestrictedContactReply()

    def attach(self, error):
        if (self.customer and isinstance(error, RepeatedDecisionConflict)
                and str(error) == 'restricted_contact_reply'):
            error.contact_customer_state = self.customer
            error.contact_locale = self.source_locale or (next(iter(self.locales)) if len(self.locales) == 1 else None)


PRICE_ALTERNATIVE = (
    '本次修正若仍尝试报价，可附 pending_price_reply={"script_id":""}。'
    '仅当价格无法核准时告知费用待核。另有独立问题时可选当前线路已启用的非销售答复编号，不填自由文字。'
)


def validated_decision(model, raw, context, log):
    """Discard an optional observation carrying fields from the other union branch.

    Never convert a traveler-specific note into a party-wide fact. The original
    contract still owns every other field, including the evidence list limit.
    """
    try:
        return model.model_validate(raw).model_dump()
    except ValidationError as exc:
        from app.reception_v3.consultation import NeedEvidence, TravelScopeEvidence
        from app.reception_v3.party_quotes import service_amount

        if context.get('event') != 'customer_message':
            raise
        scope = TravelScopeEvidence.model_fields
        extras = {k for k in scope.keys() - NeedEvidence.model_fields.keys() if not scope[k].is_required()}
        discard = set()
        for issue in exc.errors(include_input=False, include_url=False, include_context=False):
            path = issue['loc']
            if len(path) != 4 or path[0] != 'need_evidence' or type(path[1]) is not int:
                raise
            if path[2:] == (TravelScopeEvidence.__name__, 'topic') and issue['type'] == 'literal_error':
                continue
            if path[2] != NeedEvidence.__name__ or issue['type'] != 'extra_forbidden' or path[3] not in extras:
                raise
            # A non-default time constraint might itself be a correction.
            if path[3] != 'traveler' and raw['need_evidence'][path[1]][path[3]] != scope[path[3]].default:
                raise
            discard.add(path[1])
        if not discard:
            raise

        notes = raw['need_evidence']
        known = (context.get('profile') or {}).get('_consultation_needs') or {}
        topics = [n['topic'] for n in notes]
        for index in discard:
            topic = topics[index]
            if (topic not in ('companions', 'concern') or notes[index]['status'] != 'known'
                    or topic in known or topics.count(topic) != 1):
                raise

        # Validate the original number of entries before omitting whole notes.
        projected = [{k: v for k, v in n.items() if k not in extras} if i in discard else n
                     for i, n in enumerate(notes)]
        candidate = model.model_validate(dict(raw, need_evidence=projected))
        changes = candidate.model_dump(exclude_defaults=True)
        ordinary = {'messages', 'profile', 'need_evidence', 'asked_evidence', 'reason', 'substantive_reply', 'interrupt'}
        if changes.keys() - ordinary or candidate.profile.keys() - {'reply_locale'}:
            raise
        # Plain, independent text replies only. A script, quote, invitation or
        # attachment must go through the normal repair of the original draft.
        if not changes.get('messages') or any(
                m.keys() - {'text', 'question_topic', 'include_itinerary'}
                or not m.get('text', '').strip() or service_amount(m['text']) for m in changes['messages']):
            raise
        decision = candidate.model_dump(exclude={'need_evidence': discard})
        log['discarded_observations'] = len(discard)
        return decision


def independent_contact_reply(decision, context, log):
    """Only detach a separate action that cannot introduce a contact channel.

    Do not split prose, remove a question, or silently turn an invitation into
    a successful empty answer. All surviving actions still go through validation.
    """
    from app.reception_v3.contact_policy import (
        INVITATION_SCRIPTS, channel_facts, is_invitation, mentions_channel, phone_invitation,
        preview_invitation_error, requested_channel, undeclared_chat_channel,
    )
    from app.reception_v3.lead_priority import invitation_error
    from app.reception_v3.party_quotes import repair_amount, structured_quote

    if (context.get('event') != 'customer_message' or decision['action'] != 'reply'
            or decision['notify_contact'] or decision['company_inquiry']):
        return decision
    # A separate, unmarked chat-channel request can fail the entry policy
    # even if the selected price card is valid. Apply the same permission
    # decision here and at final validation, without splitting a message.
    unapproved = [m for m in decision['messages'] if undeclared_chat_channel(context, decision, m)]
    if any(m.get('purpose') != 'reply' or m.get('budget') or m.get('content_group') for m in unapproved):
        return decision
    invites = [m for m in decision['messages'] if is_invitation(m) or m in unapproved]
    if not invites:
        return decision
    answers = [m for m in decision['messages'] if m not in invites]
    if not answers or not any(m['text'].strip() or m['script_id'] or m['quote_options'] for m in answers):
        return decision
    # A channel mention in the rest of the reply may be part of the same
    # invitation. Ask for a new decision instead of treating it as independent.
    # The only exception is an exact, approved fact selected by the model
    # for a channel the customer brought up. Never turn an invitation into text.
    facts = channel_facts(context, decision['profile'])
    if any(mentions_channel(m['text']) and m['text'] not in facts for m in answers):
        return decision
    if any(structured_quote(m) or m['asset_keys'] or m['material_rule_id'] or m['question_topic']
           or m['alternative_offer_route'] or m['alternative_source_message_id']
           or (m['script_id'] and m['script_id'] not in INVITATION_SCRIPTS)
           or repair_amount(m['text']) for m in invites):
        return decision
    preferred = requested_channel(context, decision)
    if preferred:
        return decision
    denied = bool(unapproved) or invitation_error(decision, context)
    if not denied and context.get('profile', {}).get('calls_declined'):
        denied = any(phone_invitation(m) for m in invites)
    if not denied and context['skills'].get('market'):
        channel = context.get('profile', {}).get('contact_preference')
        from app.reception_v3.route_choice import reply_route
        item = reply_route(decision, context.get('profile'), context.get('route_variant'))
        route = item or context.get('profile', {}).get('discussion_route')
        denied = any(preview_invitation_error(context['skills'], m, channel, route=route) for m in invites)
    if not denied:
        return decision
    log['blocked_invitation_count'] = len(invites)
    return dict(decision, messages=answers)


def separate_questions(decision, context, log):
    """A pacing failure is not a failure of the answer or of customer evidence.

    Drop only an additional, standalone, explicitly labelled question. Keep
    multi-sentence answers, offers and checks intact, including their metadata.
    """
    if context.get('event') != 'customer_message' or decision['action'] != 'reply':
        return decision
    messages = decision['messages']
    questions = [m for m in messages if m['question_topic']]
    if len(questions) < 2:
        return decision
    from app.reception_v3.contact_policy import is_invitation, mentions_channel
    from app.reception_v3.party_quotes import repair_amount, structured_quote

    def standalone(m):
        text = m['text'].strip()
        return (m.get('purpose') == 'optional_question' and text.endswith(('?', '？'))
                and not any(c in text[:-1] for c in '。？！.?!；;：:，,、\n')
                and not (m.get('question_traveler') or m['script_id'] or m['material_rule_id'] or m['asset_keys']
                         or m['alternative_offer_route'] or m['alternative_source_message_id']
                         or m['route'] or is_invitation(m) or structured_quote(m) or repair_amount(text)
                         or mentions_channel(text)))

    # Prefer a message that already contains an answer over an optional prompt.
    keep = next((m for m in questions if not standalone(m)), questions[0])
    remaining = [m for m in messages if not m['question_topic'] or m is keep or not standalone(m)]
    log['extra_questions'] = len(questions) - 1
    log['deferred_questions'] = len(messages) - len(remaining)
    return dict(decision, messages=remaining)


def independent_script(decision, context, content_route, previous=None):
    """Keep a separate approved answer, including an exact copy of its public text."""
    from app.reception_v3.contact_policy import is_invitation
    from app.reception_v3.party_quotes import structured_quote
    from app.reception_v3.message_references import message_route

    active = context.get('route_variant')
    if (context.get('event') != 'customer_message' or not active or content_route != active
            or decision['action'] != 'reply' or decision['route_choice'] != 'unchanged'
            or decision['route_variant'] not in ('', active) or decision['start_introduction']
            or decision['reference_introduction_route'] or decision['company_inquiry'] or decision['notify_contact']):
        return None
    refs = []
    for message in decision['messages']:
        if structured_quote(message) or is_invitation(message):
            continue
        key = message['script_id']
        if not key and message['text'].strip():
            matches = [s['id'] for s in context['skills']['routes'][active].get('scripts', [])
                       if s.get('status') == 'active' and (s.get('answer_text') or '').strip() == message['text'].strip()]
            if len(matches) != 1:
                continue
            key = matches[0]
        elif not key:
            continue
        elif message['text']:
            return None
        if (message['asset_keys'] or message['material_rule_id'] or message['question_topic']
                or message['alternative_offer_route'] or message['alternative_source_message_id']
                or message_route(context['skills'], message, active) != active):
            return None
        refs.append(key)
    if not refs:
        return previous
    if len(refs) == 1:
        return {'script_id': refs[0]}


def customer_state(decision, prior=None):
    """Carry only restrictive choices and validated customer evidence across a price repair."""
    from app.reception_v3.consultation import PARTY_FIELDS

    prior = prior or {}
    observed = decision['profile']
    safe = dict(prior.get('profile', {}))
    for key in ('calls_declined', 'contact_capture_declined'):
        if observed.get(key) is True:
            safe[key] = True
    if observed.get('contact_preference') == 'current_channel_only':
        safe['contact_preference'] = 'current_channel_only'
    proof = prior.get('party_evidence')
    if ((decision.get('party_evidence') or {}).get('kind') == 'actual'
            and any(observed.get(k) for k in PARTY_FIELDS)):
        proof = decision['party_evidence']
        for key in PARTY_FIELDS:
            safe.pop(key, None)
            if key in observed:
                safe[key] = observed[key]
    return dict(opt_out=True if prior.get('opt_out') or decision.get('opt_out') else None,
                profile=safe, party_evidence=proof)


def clarify_queued_count(context, decision):
    """A pending presentation cannot treat an unlabelled number as a verified correction."""
    from app.reception_v3 import consultation, markets
    from app.reception_v3.runtime import Decision

    if (decision.get('action') != 'queue' or decision.get('messages') or decision.get('opt_out')
            or decision.get('notify_contact') or context.get('state', {}).get('handoff')
            or not any(k in decision.get('profile', {}) for k in consultation.PARTY_FIELDS)
            or not consultation.unattributed_number_turn(context)):
        return decision
    safe = customer_state(dict(decision, party_evidence=None))
    locale = markets.reply_locale(context.get('skills') or {}, context.get('profile'), decision.get('profile'))
    question = {'zh-Hant': '您剛提到的數字是指同行人數，還是其他安排呢？',
                'zh-Hans': '您刚提到的数字是指同行人数，还是其他安排呢？',
                'en': 'Does that number refer to the number of travellers, or to something else?'}.get(locale)
    if not question:
        return decision
    safe['profile']['reply_locale'] = locale
    return Decision(**safe, messages=[dict(text=question)], interrupt=True, stop_followup=True,
                    reason='unattributed_party_number').model_dump()


def price_notice(locale, component='tour'):
    """Reviewed wording shared by independent answers and unresolved requests."""
    if component == 'traveler_terms':
        return {
            'zh-Hant': '成人參考價只供估算，其他同行旅客的適用費用還要另外核對。',
            'zh-Hans': '成人参考价只供估算，其他同行旅客的适用费用还要另外核对。',
            'en': 'The adult rate is an estimate. Fares for other travelers still need a separate check.',
        }.get(locale)
    if component == 'trial_terms':
        return {
            'zh-Hant': '前面的試算只供參考，實際同行人數和房間安排還需要確認。',
            'zh-Hans': '前面的试算只供参考，实际同行人数和房间安排还需要确认。',
            'en': 'The earlier estimate was for reference. The party size and room arrangements are still open.',
        }.get(locale)
    if component == 'exchange':
        return {
            'zh-Hant': '目前沒有核實匯率，換算金額還不能確定。',
            'zh-Hans': '目前没有核实汇率，换算金额还不能确定。',
            'en': 'I still need to verify the exchange rate before confirming the converted amount.',
        }.get(locale)
    if component == 'airfare_only':
        return {
            'zh-Hant': '機票還需要按航段和出發日期核對，目前無法確認金額。',
            'zh-Hans': '机票还需要按航段和出发日期核对，目前无法确认金额。',
            'en': 'I still need to check the flight segments and travel dates before confirming the airfare.',
        }.get(locale)
    if component == 'tour_with_airfare':
        return {
            'zh-Hant': '含機票的總預算還需要分項核對，目前無法確認合計金額。',
            'zh-Hans': '含机票的总预算还需要分项核对，目前无法确认合计金额。',
            'en': 'I still need to check the fare and flights before I can confirm the total.',
        }.get(locale)
    return {
        'zh-Hant': '這次的團費還需要核對，目前無法確認金額。',
        'zh-Hans': '这次的团费还需要核对，目前无法确认金额。',
        'en': 'The tour price still needs to be checked. I can’t confirm the amount yet.',
    }.get(locale)


# These are independent, amount-free comparisons. Only the advisor can choose
# one on a pricing repair. Never reuse unchecked prose, a monetary amount or a
# line extracted from the rejected answer. No assignment of price or itinerary.
_COMPARISONS = {
    'duration': {
        'zh-Hant': '我會先保留您最想看的地方，比較少走一段繞路和少住一晚。只把同樣的路程擠進更少天，反而會更趕，費用也不一定會低。',
        'zh-Hans': '我会先保留您最想看的地方，比较少走一段绕路和少住一晚。只把同样的路程挤进更少天，反而会更赶，费用也不一定会低。',
        'en': 'I’d keep your must-sees and compare skipping a detour with dropping a night. Fitting the same drive into fewer days can feel rushed without saving much.',
    },
    'coverage': {
        'zh-Hant': '比較預算時，可以先把一定要用的交通、住宿和餐食列在一起，再看哪些已含在團費、哪些要另付。這樣比較看得出差在哪裡。',
        'zh-Hans': '比较预算时，可以先把一定要用的交通、住宿和餐食列在一起，再看哪些已含在团费、哪些要另付。这样比较看得出差在哪里。',
        'en': 'I’d list the transport, accommodation and meals you’ll need, then compare what each price covers and what you’d pay separately.',
    },
}


def pending_advice(backup, context, decision, customer, issue, component):
    """Return a bounded action, not authority to mark any question answered."""
    from app.reception_v3.trip_budget import constraint_sources

    if (not isinstance(backup, dict) or set(backup) != {'tradeoff', 'message_id'}
            or component != 'tour' or issue not in ('missing_fare_source', 'unmarked_repair_amount')
            or decision.get('route_choice') != 'unchanged' or decision.get('start_introduction')
            or decision.get('reference_introduction_route') or customer.get('opt_out')
            or (context.get('state') or {}).get('opt_out')
            or (context.get('state') or {}).get('handoff')):
        return
    key, source = backup['tradeoff'], backup['message_id']
    if (isinstance(key, str) and key in _COMPARISONS and source in constraint_sources(context)
            and notice_locale(context, decision) in _COMPARISONS[key]):
        return key, source


def price_guidance(action, locale, pending, context):
    from app.reception_v3.consultation import source

    if not action:
        return
    key, message_id = action
    original = source(context.get('messages', []), message_id, 'incoming')
    actual = source(pending, message_id, 'incoming')
    if original and actual and original.get('content') == actual.get('content') and not actual.get('attachments'):
        return _COMPARISONS[key].get(locale)


def notice_locale(context, rejected):
    """Only a customer-facing reply can authorize the alternative or the notice."""
    if (context.get('event') != 'customer_message' or rejected['action'] != 'reply'
            or rejected.get('company_inquiry') or rejected.get('notify_contact')
            or rejected.get('handoff_reason') or rejected.get('handoff_type', 'other') != 'other'
            or rejected.get('await_customer')):
        return None
    return markets.reply_locale(context['skills'], context.get('profile'), rejected['profile'])


class PriceRecovery:
    """Per-turn evidence for an unresolved price. An unusable correction adds no authority."""

    def __init__(self):
        self.customer = None
        self.component = None
        self.checks = None
        self.locale = None
        self.inbound = False
        self.pending_transfer_review = False

    def remember(self, context, decision, *, party_verified=False):
        self.inbound = context.get('event') == 'customer_message'
        self.locale = notice_locale(context, decision)
        if party_verified:
            self.checks = decision.get('pending_checks')
        else:
            decision = dict(decision, party_evidence=None)
        self.customer = customer_state(decision, self.customer)

    def restrict(self, raw):
        """Even a malformed correction may restrict future contact. It cannot add facts."""
        profile = raw.get('profile')
        self.customer = customer_state(dict(profile=profile if isinstance(profile, dict) else {},
                                            opt_out=raw.get('opt_out') is True), self.customer)

    def defer(self, log, cause, decision=None):
        # A failed correction may tighten permissions. Its messages, facts,
        # new recipient and proposed reassignment never replace the first draft.
        if decision:
            self.restrict(decision)
        log.update(status='invalid_party_quote', quote_issue=cause,
                   error_code='party_quote_not_validated', quote_recovery='pending')
        raise DecisionContractError('party_quote_not_validated')

    def attach(self, error):
        if not self.customer or not isinstance(error, DecisionContractError) or str(error) != 'party_quote_not_validated':
            return
        error.quote_customer_state = self.customer
        if not self.customer.get('opt_out'):
            error.quote_checks = self.checks
            error.quote_locale = self.locale
            error.quote_component = self.component or 'tour'


def independent_reply(alternative, rejected, context, evidence, *, component=None):
    """A failed price draft cannot introduce new free text, sales promises or invitations."""
    from app.reception_v3.contact_policy import mentions_channel
    from app.reception_v3.party_quotes import repair_amount

    if not isinstance(alternative, dict) or set(alternative) != {'script_id'}:
        return None
    key = alternative['script_id']
    if not isinstance(key, str):
        return None
    bundle = context['skills']
    locale = notice_locale(context, rejected)
    note = price_notice(locale, component or price_component(rejected))
    if not note:
        return None
    if key:
        # Keep a separate answer only from the active, pre-existing product.
        # A rejected comparison or selection never authorizes a different source.
        current = bundle['routes'].get(context.get('route_variant'), {})
        script = next((s for s in current.get('scripts', []) if s['id'] == key), None)
        if (not markets.has_copy(bundle, locale) or not script or script.get('status') != 'active'
                or script.get('party_size_min') or script.get('party_size_max') or script.get('answer_scope')
                or script.get('price_cny') or key.startswith('price') or not script.get('topics')
                or not set(script['topics']) <= {'itinerary', 'vehicle', 'hotel', 'weather', 'highlights'}):
            return None
        text = script.get('answer_text', '').strip()
        from app.reception_v3.fare_delivery import fare_lead
        if not text or fare_lead(text) or repair_amount(text) or mentions_channel(text):
            return None
        note = text + '\n' + note
    return dict(opt_out=evidence['opt_out'], party_evidence=evidence['party_evidence'],
                profile={**evidence['profile'], 'reply_locale': locale},
                messages=[dict(text=note, include_itinerary=False)], interrupt=True,
                await_customer=rejected['await_customer'], substantive_reply=True, stop_followup=True,
                reason='费用待核，暂停自动跟进。')


def price_component(decision):
    from app.reception_v3.party_quotes import structured_quote
    items = decision['messages']
    if any(m.get('budget') == 'tour_with_airfare' for m in items):
        return 'tour_with_airfare'
    if any(m.get('budget') == 'airfare_only' for m in items) and not any(map(structured_quote, items)):
        return 'airfare_only'
    return 'tour'


def quote_diagnostic(decision, checks, offers):
    """Closed vocabulary only. Never copy customer text, tool arguments or model amounts."""
    known = {'quoted', 'ask_date', 'advisor', 'unavailable', 'private_departure',
             'shared_departure_request', 'not_seasonal', 'ask_document'}
    return dict(component=price_component(decision), options=len(offers),
                reference=any(o.get('reference_window') for o in offers),
                checks=[dict(origin=c.get('origin') if c.get('origin') in ('query', 'customer') else 'legacy',
                             status=s if (s := (c.get('result') or {}).get('status')) in known else 'other')
                        for c in checks.values()])


def rejected_action(decision, context):
    """Only record validated flags and catalog identifiers, never text or raw profile fields."""
    bundle = context['skills']
    routes = bundle['routes']
    from app.reception_v3.party_quotes import floor_id
    scripts = {s['id'] for s in bundle.get('common_scripts', [])}
    scripts.update(floor_id(name) for name in routes)
    for product in routes.values():
        scripts.update(s['id'] for s in product.get('scripts', []))
        scripts.update(product.get('groups', {}))

    def known(key, catalog):
        if not key:
            return ''
        return key if isinstance(key, str) and key in catalog else '<unknown>'

    return {
        'action': decision['action'],
        'route_choice': decision['route_choice'],
        'route_variant': known(decision['route_variant'] or context.get('route_variant', ''), routes),
        'discussion_route': known(decision['profile'].get('discussion_route'), routes),
        'reply_locale': markets.reply_locale(bundle, context.get('profile'), decision['profile']),
        'start_introduction': decision['start_introduction'],
        'reference_introduction_route': decision['reference_introduction_route'],
        'await_customer': decision['await_customer'],
        'messages': [{
            'route': known(m['route'], routes),
            'script_id': known(m['script_id'], scripts),
            'quote_options': [known(key, scripts) for key in m['quote_options']],
            'is_trip_quote': m['is_trip_quote'],
            'has_text': bool(m['text']),
        } for m in decision['messages']],
    }


def record_conflict(corrections, log, context, decision=None, *, product=None, validation=None):
    """One correction per validation issue, even if wording or tool history changes."""
    if decision is not None:
        log['rejected_action'] = rejected_action(decision, context)
    # One comparison can legitimately need a correction on each product.
    # Keep the discriminator bounded to known catalog IDs, never draft text.
    scope = product if product in context.get('skills', {}).get('routes', {}) else None
    if scope:
        log['conflict_product'] = scope
    # Different unknown fields share a redacted message. Compare only their
    # in-turn paths and diagnostics, never the values or the order of errors.
    identity = log['error_code']
    if validation is not None:
        issues = validation.errors(include_input=False, include_url=False, include_context=False)
        identity = frozenset((issue['type'], tuple(issue['loc']), issue['msg']) for issue in issues)
    # A wrong figure and an invalid price reference for the same product
    # spend the same correction. Keep their distinct causes in diagnostics.
    kind = 'party_quote' if scope and identity == 'party_quote_not_validated' else log['repair_kind']
    key = (kind, identity, scope)
    if key in corrections:
        log['repeated_conflict_of'] = corrections[key]
        raise RepeatedDecisionConflict(log['error_code'])
    corrections[key] = log['attempt']
