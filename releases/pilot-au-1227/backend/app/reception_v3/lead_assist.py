"""Distinguish a customer-requested takeover from an advisor lead notification."""
import hashlib
import json
import re


_RECEIPTS = {
    'zh-Hant': '收到您提供的聯絡方式了，謝謝您。',
    'zh-Hans': '收到您提供的联系方式了，谢谢您。',
    'en': 'Thank you. I’ve received your contact details.',
}

_CUSTOM_NOTICES = {
    'zh-Hant': '具體行程和費用還需要另外核實，目前都尚未確認。',
    'zh-Hans': '具体行程和费用还需要另外核实，目前都尚未确认。',
    'en': 'The itinerary and cost still need to be checked. Neither is confirmed yet.',
}
_CUSTOM_KINDS = ('itinerary', 'quote', 'availability', 'booking')

# A completed transfer is an execution claim. Only inspect proposed public
# copy, never the customer's words, internal summary or a pending task ID.
_TRANSFER_CLAIM = re.compile(
    r'(?:^|[。！？!?，,～~\n])\s*'
    r'(?:(?:我[們们]?)?(?:這邊|这边)?|(?:您|你)?的?(?:資料|资料|聯絡方式|联系方式))'
    r'(?:已[經经]?(?:[幫帮為为]您)?(?:[把將将][^。！？!?，,\n]{1,24})?'
    r'(?:轉交|转交|轉發|转发|交給|交给|通知|轉給|转给|移交|轉達|转达)'
    r'[^。！？!?，,\n]{0,12}(?:顧問|顾问|同事|客服|專員|专员|人工)'
    r'|(?:專業|专业)?(?:顧問|顾问|專員|专员)(?:這邊|这边)?已[經经]?(?:收到|接到|接手|接管|獲通知|获通知)'
    r'|已[經经]?(?:完成)?(?:轉交|转交|交接|轉接|转接)(?:了|完畢|完毕)?(?=[。！!，,\s]|$))'
    r'(?=[^。！？!?，,\n]*(?:[。！!，,\n]|$))')


def _customer_turn(context):
    from app.reception_v3.contact_policy import fresh_questions
    return [m for m in fresh_questions(context) if m.get('direction') == 'incoming' and m.get('id')]


def ownership_task(context):
    """Expose the active policy and its current evidence, never infer intent from text."""
    from app.reception_v3.large_party import policy_for

    pending = _customer_turn(context)
    if not pending:
        return None
    task = {
        'customer_message_ids': [m['id'] for m in pending],
        'requested': ('合看本轮全部客户发言。客户本人明确要求真人接待且未撤回，即使同时留言咨询，'
                      '也只执行 action=handoff、handoff_type=requested、messages=[]，需求写入 handoff_reason。'
                      '尽量用 handoff_message_id 引用本轮明确请求或对上条转接邀请的确认。转述或条件未成立不接管。'),
        'consultation': ('普通咨询先区分已知条件、客户还没给的参数和确需顾问落实的事项。'
                         '可解释条件或差别就 reply，答明已知范围和未知部分，必要时只问一个缺参。'
                         '询问本身不表示选定团型、委托定制或要求真人。'),
        'knowledge': ('核心问题必须人工处理或政策要求接管时才停止整个会话。'
                      'knowledge 或 other 交接在 handoff_reason 写明必须人工处理的客户要求。'),
    }
    route = context.get('route_variant', '')
    bundle = context.get('skills', {})
    if not bundle.get('market') and bundle.get('lead_capture', {}).get('after_contact') == 'assist_until_advisor':
        task['contact_receipt'] = {
            'advisor_receipt': 'unconfirmed',
            'instruction': ('本轮主动提供联系方式按 notify_contact 登记待办，不能推断已转交或顾问已收到。'
                            '仅确认收到文字联系方式用 reply、messages=[]，系统核对原文后回执。'
                            '还有咨询就把答复和报价直接放入 messages，照常继续接待。'),
        }
    policy = bundle.get('routes', {}).get(route, {}).get('large_party') or {}
    if policy.get('enabled'):
        task['introduction_before_handoff'] = {
            'route': route, 'minimum': policy['minimum'],
            'include_explicit_private': bool(policy.get('include_explicit_private')),
            'eligible_before_turn': bool(policy_for(bundle, route, context.get('profile', {}))),
        }
    return task


def _text_only(pending):
    return bool(pending) and all(isinstance(m.get('content'), str) and m['content'].strip()
                                 and not m.get('attachments') and not m.get('asset_key')
                                 and m.get('content_type') in (None, '', 'text') for m in pending)


def attach_custom_request(context, task, schema):
    """Only an unassigned enquiry under the consultation policy needs this proof."""
    from app.reception_v3.markets import reply_locale

    bundle = context['skills']
    if (bundle.get('market') or bundle.get('routing', {}).get('outside_catalog_action') != 'consult_advisor'
            or context.get('state', {}).get('handoff') or not _text_only(_customer_turn(context))
            or reply_locale(bundle, context.get('profile')) not in _CUSTOM_NOTICES):
        return
    task['custom_request'] = (
        '目录外 consult_advisor 先用 reply 讨论取舍，说明哪些安排待核。补充人数、日期、假期或偏好只更新条件，'
        '条件齐全不等于委托。有 verification 时可随答复登记分项核实。'
        '仅客户明确要求落实定制方案、实际报价、查库存或预订才用 custom 静默交接，'
        '同时提交顶层 custom_request，逐字引用本轮提出该要求的客户原话。')
    schema['properties']['custom_request'] = {'type': 'object', 'properties': {
        'kind': {'enum': list(_CUSTOM_KINDS)}, 'message_id': {'type': 'string'}, 'quote': {'type': 'string'}}}


def custom_notice(context, decision):
    from app.reception_v3.markets import reply_locale
    locale = reply_locale(context['skills'], context.get('profile'), decision['profile'])
    return _CUSTOM_NOTICES.get(locale)


def _condition_only(context, part):
    """Reuse complete-answer and quantity parsers. A date within a request is fine."""
    from app.reception_v3 import consultation, context_gap, extension_plan
    from app.reception_v3.seasonal_quotes import explicit_date_window, month_answer_window

    part = part.strip().rstrip('。！!~～').strip()
    return (context_gap._affirmation(part) or consultation._acknowledged({'content': part})
            or consultation._PARTY_QUANTITY.fullmatch(part) or consultation._only_party_declaration(part)
            or extension_plan._DURATION.fullmatch(part) or extension_plan._PAIR.fullmatch(part)
            or extension_plan._DATE.fullmatch(part)
            or (context.get('now') and month_answer_window(part, context['now']))
            or (explicit_date_window(part) and all(c.isdigit() or c in '-/年月日號号' for c in part)))


def _custom_source(context, pending, evidence):
    """Require the customer's original request, not an isolated response to our question."""
    from app.reception_v3 import consultation

    if not isinstance(evidence, dict) or evidence.get('kind') not in _CUSTOM_KINDS:
        return False
    key, quote = evidence.get('message_id'), evidence.get('quote')
    if (not isinstance(key, str) or not isinstance(quote, str) or not any(c.isalnum() for c in quote)
            or key in context.get('product_title_message_ids', [])
            or key in context.get('state', {}).get('operator_resume_history_ids', [])):
        return False
    source = consultation.source(context.get('messages', []), key, 'incoming')
    if not source or not any(m['id'] == key and m['content'] == source.get('content') for m in pending):
        return False
    text = source['content']
    if quote not in text or consultation.product_title_only(text, context['skills']['routes']):
        return False
    return not any(_condition_only(context, part) for part in {text, quote})


TRANSFER_SOURCE = '整轮交接（knowledge、other 或 custom）需附本轮客户消息 ID handoff_message_id 和需接管的事项。单项待核用 reply，客户要求真人仍用 requested。'


def trial_transfer_scope(context, offers):
    """A customer-specific trial tier can invite verification, never select an answer."""
    if context.get('event') != 'customer_message' or context['skills'].get('market'):
        return False
    active = context.get('route_variant')
    tier = offers.get(active) or {}
    return bool(active and tier.get('status') == 'reference' and tier.get('party_size')
                and (tier.get('message') or {}).get('is_trip_quote')
                and (tier.get('message') or {}).get('route') == active)


def transfer_review(context, decision, ownership, source_id, custom_request=None, *, price_scope=False):
    """Only review an ungrounded discretionary stop on a fresh text enquiry.

    Discretionary stops retain their original permission. Under consult_advisor
    a proposal without a customer mandate has no permission to change owners.
    """
    if (not ownership or decision['action'] != 'handoff' or decision['handoff_type'] not in ('other', 'knowledge', 'custom')
            or (decision.get('opt_out') and not price_scope) or decision.get('notify_contact') or decision.get('company_inquiry')
            or (not price_scope and (ownership.get('introduction_before_handoff') or {}).get('eligible_before_turn'))
            or context['skills'].get('market') or context.get('state', {}).get('handoff')):
        return None
    pending = _customer_turn(context)
    if not _text_only(pending):
        return None
    if decision['handoff_type'] == 'custom':
        from app.reception_v3.route_choice import selection_source
        if ('custom_request' in ownership and not selection_source(decision, context, None) and custom_notice(context, decision)
                and not (decision['handoff_reason'].strip() and _custom_source(context, pending, custom_request))):
            return 'unverified_custom_request'
        if not price_scope or _custom_source(context, pending, custom_request):
            return None
    if not decision['handoff_reason'].strip():
        return 'missing_reason'
    if source_id not in (None, '') and source_id not in ownership['customer_message_ids']:
        return 'stale_source'
    if (price_scope or len(pending) > 1) and not source_id:
        return 'missing_source'
    return None


def direct_answer(context, decision):
    """Only a validated, independent answer can replace a discretionary stop."""
    from app.reception_v3.contact_policy import is_invitation, unsolicited_channel

    if decision['action'] != 'reply' or any(decision.get(k) for k in (
            'notify_contact', 'start_introduction', 'reference_introduction_route', 'company_inquiry',
            'await_customer', 'next_check_minutes', 'followup_checkpoint')):
        return False
    messages = decision['messages']
    return (any(m.get('purpose') == 'reply' and (m.get('text', '').strip() or m.get('script_id')
                or m.get('quote_options') or m.get('asset_keys')) for m in messages)
            and not any(is_invitation(m) or unsolicited_channel(context, m, decision['profile']) for m in messages))


def resolve_requested(context, decision, *, source_id=None, log=None, replay=False):
    """Verify the proposed takeover before suppressing a separate answer."""
    from app.reception_v3 import requested_handoff

    if decision.get('action') != 'handoff' or decision.get('handoff_type') != 'requested':
        return decision
    if source_id is None:
        source_id = decision.get('handoff_message_id')
    status, current = requested_handoff.evidence(context, _customer_turn(context), source_id)
    if log is not None:
        log['requested_evidence'] = status
    if status != 'confirmed':
        result = requested_handoff.recover(context, decision, current, status, replay=replay)
        if log is not None:
            log['requested_recovery'] = result['reason']
            log['requested_review_required'] = result['reason'] not in ('requested_independent_answer', 'requested_fare')
        return result

    if log is not None and decision.get('messages'):
        log['requested_suppressed_messages'] = len(decision['messages'])
    if decision.get('handoff_reason') and decision.get('route_choice') == 'unchanged' and not any(
            decision.get(k) for k in ('messages', 'start_introduction', 'reference_introduction_route',
                                      'notify_contact', 'company_inquiry', 'followup_checkpoint',
                                      'next_check_minutes', 'await_customer')):
        return decision
    # Keep customer facts, including contact restrictions. No recommendation,
    # product change, reminder or contact notification comes with this action.
    profile = dict(decision.get('profile') or {})
    if decision.get('route_choice') == 'recommend':
        profile.pop('discussion_route', None)
    return dict(decision, profile=profile, messages=[], interrupt=True, notify_contact=False,
                handoff_reason=decision.get('handoff_reason') or '客户要求真人接待，请查看本轮留言。',
                route_choice='unchanged', route_variant='', selection_evidence=None, comparison_evidence=[],
                start_introduction=False, reference_introduction_route='', answer_before_introduction=False,
                company_inquiry='', followup_checkpoint='', next_check_minutes=None, await_customer='')


def _has_contact_value(messages, value):
    # Neither a previous answer nor an excerpt from a longer ID is evidence.
    token = re.compile(r'(?<![\w@.+-])' + re.escape(value) + r'(?![\w@+-]|\.\w)', re.ASCII)
    return any(m.get('direction') == 'incoming' and not m.get('private')
               and token.search(m.get('content') or '') for m in messages)


def _current_contact(context, profile):
    """A supplied value, a reported addition and an image prove different things."""
    if not contact_key(profile):
        return None
    pending = [m for m in _customer_turn(context)
               if m['id'] not in context.get('state', {}).get('operator_resume_history_ids', [])
               and m['id'] not in context.get('product_title_message_ids', [])]
    value = str(profile.get('contact_value') or '').strip()
    if value:
        if value in ('[資料隱去]', '[资料隐去]', '[REDACTED]'):
            return None
        return 'contact' if _has_contact_value(pending, value) else None
    source = profile.get('contact_message_id')
    if profile.get('contact_status') == 'attachment_pending_verification':
        if any(m['id'] == source and (m.get('attachments') or m.get('asset_key')) for m in pending):
            return 'contact_image'
    if profile.get('contact_status') == 'self_reported_added':
        quote = str(profile.get('contact_evidence') or '').strip()
        if any((not source or m['id'] == source) and quote and quote in (m.get('content') or '') for m in pending):
            return 'contact_reported'
    return None


def contact_receipt(context, decision):
    """Render only an explicit receipt-only reply. Never edit a model's prose."""
    from app.reception_v3.markets import reply_locale
    from app.reception_v3.route_understanding import DecisionContractError

    bundle = context['skills']
    mode = bundle.get('lead_capture', {}).get('after_contact')
    if bundle.get('market') or context.get('event') != 'customer_message':
        return None
    transfer = decision['action'] == 'handoff'
    if transfer and decision['handoff_type'] not in ('contact', 'contact_image', 'contact_reported'):
        return None
    if not transfer and any(_TRANSFER_CLAIM.search(m.get('text') or '') for m in decision['messages']):
        raise DecisionContractError(
            'advisor_receipt_unconfirmed: 没有顾问接收或交接完成的回执。保留独立答疑、报价及本轮真实资料。'
            '在协助模式仅确认收到文字联系方式时，保留 notify_contact=true、action=reply，messages=[]。')
    if not (decision['notify_contact'] or transfer) or mode not in ('handoff', 'assist_until_advisor'):
        return None
    evidence = _current_contact(context, decision['profile'])
    if not evidence or (transfer and evidence != decision['handoff_type']):
        raise DecisionContractError(
            'contact_source_missing: 本轮公开客户消息无对应留资依据。请核对 contact_value 原文、'
            '图片消息 ID 或自报已加原话。无依据时不要发起留资通知或留资交接，保留其他答复。')
    if transfer and mode == 'assist_until_advisor':
        raise DecisionContractError(
            'contact_assist_only: 当前留资只登记待办，使用 notify_contact=true、reply 或 wait。'
            '客户另有明确接管要求时才用相应交接原因。')
    if (mode == 'assist_until_advisor' and evidence == 'contact' and decision['action'] == 'reply'
            and not decision['messages'] and not any(decision.get(k) for k in (
                'start_introduction', 'reference_introduction_route', 'opt_out', 'company_inquiry'))):
        return _RECEIPTS.get(reply_locale(bundle, context.get('profile'), decision['profile']))
    return None


def resolve_contact_action(bundle, context, decision):
    """Apply the configured owner only to a newly supplied, evidenced contact."""
    if (bundle.get('lead_capture', {}).get('after_contact') != 'handoff'
            or context.get('event') != 'customer_message' or not decision.get('notify_contact')
            or decision.get('action') not in ('reply', 'wait')):
        return decision
    profile = decision.get('profile') or {}
    if bundle.get('market'):
        value = str(profile.get('contact_value') or '').strip()
        if not value or not contact_key(profile) or not _has_contact_value(context.get('buffered_questions', []), value):
            return decision
    elif _current_contact(context, profile) != 'contact':
        return decision
    return dict(decision, action='handoff', handoff_type='contact', notify_contact=False,
                handoff_reason=decision.get('handoff_reason') or '客户主动提供联系方式，请顾问核实。',
                interrupt=True, start_introduction=False)


def contact_key(profile):
    from app.reception_v3.contact_details import unusable_contact
    if unusable_contact(profile):
        return None
    channel = str(profile.get('contact_channel') or '').strip().casefold()
    value = str(profile.get('contact_value') or '').strip()
    if value:
        identity = [channel, value.casefold() if channel == 'email' else value]
    elif profile.get('contact_status') in ('attachment_pending_verification', 'self_reported_added'):
        evidence = profile.get('contact_message_id') or profile.get('contact_evidence')
        if not evidence:
            return None
        identity = [channel, profile['contact_status'], str(evidence)]
    else:
        return None
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


def remember_contact(state, profile):
    key = contact_key(profile)
    if key:
        state['notified_contact_keys'] = list(dict.fromkeys([*state.get('notified_contact_keys', []), key]))


def notify(db, row, state, decision, bundle):
    if bundle['lead_capture'].get('after_contact') != 'assist_until_advisor':
        raise ValueError('lead_assist_not_enabled')
    key = contact_key(row.memory)
    if not key:
        raise ValueError('contact_notice_requires_contact_evidence')
    if key in state.get('notified_contact_keys', []):
        return
    reason = ('contact' if row.memory.get('contact_value') else 'contact_image'
              if row.memory.get('contact_status') == 'attachment_pending_verification' else 'contact_reported')
    if row.environment == 'live':
        from app.models import ConversationState
        from app.operations import ensure_handoff
        conversation = db.get(ConversationState, row.conversation_state_id)
        task = ensure_handoff(db, conversation, reason, decision.get('handoff_reason', ''), allow_ai_assist=True)
        state['lead_notice_task_id'] = task.id
    remember_contact(state, row.memory)
    state.update(lead_assist=True, next_check_at=None, next_check_minutes=None)


def advisor_takes_lead(db, row, message):
    """Only a public advisor reply to this still-pending lead ends assistance."""
    from app.models import HandoffTask
    from app.runtime_settings import dt

    state = row.controls.get('v3', {}) if row else {}
    if (not state.get('lead_assist') or not state.get('lead_notice_task_id')
            or message.private or message.direction != 'outgoing'
            or message.attribution not in ('human', 'inferred_human')
            or message.status not in (None, 'submitted', 'sent', 'delivered', 'read')):
        return False
    task = db.get(HandoffTask, state['lead_notice_task_id'])
    return bool(task and task.conversation_state_id == row.conversation_state_id == message.conversation_state_id
                and task.ai_assist_allowed and task.status == 'pending' and not task.claimed_at
                and dt(message.created_at) >= dt(task.created_at))
