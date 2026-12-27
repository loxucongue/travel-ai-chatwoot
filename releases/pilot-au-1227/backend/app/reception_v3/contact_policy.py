"""Permissions shared by sales replies, quote reviews and scheduled follow-ups."""

import re
from unicodedata import normalize

CALLS_INSTRUCTION = (
    "客户仅拒绝电话或要求文字沟通时，记 profile.calls_declined=true，本轮直接回答，不借机换平台。"
    "这不代表拒绝交换资料或停止跟进。后续用文字，不提议通话。客户主动指定文字渠道可按权限承接。"
    "仅在客户主动改要电话时更新 calls_declined=false 和 contact_preference=电话。"
)

DELIVERED = frozenset(("simulated_delivered", "submitted", "sent", "delivered", "read"))
CAPTURED = ("captured", "provided", "self_reported_added", "attachment_pending_verification")
# Older product and common scripts can be used without setting Message.purpose.
INVITATION_SCRIPTS = frozenset(
    (
        "contact_request",
        "contact_after_read",
        "contact_family",
        "contact_other_dates",
        "contact_email",
        "contact_email_alternative",
    )
)


def is_invitation(message):
    return (
        message.get("purpose") == "contact_invitation"
        or message.get("script_id") in INVITATION_SCRIPTS
        or bool(message.get("contact_invitation"))
    )


# Identifiers in an already tagged invitation. A plain English "line" can
# refer to a train, a queue or a message, so require the brand or a LINE ID.
_CHANNEL_IDENTIFIERS = {
    "LINE": re.compile(
        r"(?<![a-z0-9])(?:(?-i:LINE)|line\s*(?:id|qr\s*code)|line\.me|lin\.ee)(?![a-z0-9])", re.I
    ),
    "WhatsApp": re.compile(r"(?<![a-z0-9])(?:whatsapp|wa\.me)(?![a-z0-9])", re.I),
    "微信": re.compile(r"微信|(?<![a-z0-9])(?:(?:wechat|weixin)(?![a-z0-9])|wxid_\w+)", re.I),
    "Email": re.compile(
        r"邮箱|郵箱|电邮|電郵|(?<![a-z0-9])(?:e-?mail(?![a-z0-9])|mailto:)|@[a-z0-9.-]+\.[a-z]{2,}", re.I
    ),
    "电话": re.compile(r"电话|電話|(?<![a-z0-9])(?:telephone(?![a-z0-9])|(?:tel|phone):\s*\+?\d)", re.I),
}


def mentions_channel(text):
    text = normalize("NFKC", text)
    return any(pattern.search(text) for pattern in _CHANNEL_IDENTIFIERS.values())


def channel_facts(context, update=None):
    """Only offer channel information when already raised by this customer.

    These are optional source texts, never consent, an address or an instruction to invite.
    """
    if context.get('event') != 'customer_message':
        return []
    from app.reception_v3.markets import reply_locale

    bundle = context['skills']
    config = bundle.get('lead_capture') or {}
    profile = context.get('profile') or {}
    if (not config.get('enabled', True) or not config.get('channels')
            or not _service_contact(context, {'profile': update or {}})):
        return []
    locale = reply_locale(bundle, profile, update)
    template = {'zh-Hant': '我們有使用{}，也可以在這裡繼續聊。',
                'zh-Hans': '我们有使用{}，也可以在这里继续聊。',
                'en': 'We use {}. We can also keep chatting here.'}.get(locale)
    if not template:
        return []
    incoming = [normalize('NFKC', m.get('content') or '') for m in fresh_questions(context)
                if m.get('id') not in context.get('product_title_message_ids', [])]
    # Also recognise the brand in mixed-script questions such as 用line.
    # Never treat a generic English "line" as a request to move channels.
    incoming = [re.sub(r'(?<=[\u3400-\u9fff])\s*line(?![a-z0-9])', 'LINE', text, flags=re.I)
                for text in incoming]
    # Only branded chat channels have a locale-independent display name.
    return [template.format(name) for name in config['channels'] if name in ('LINE', 'WhatsApp')
            and any(_CHANNEL_IDENTIFIERS[name].search(text) for text in incoming)]


def _messaging_text(context, text):
    # A payment service is not a chat address. Mentioning it cannot reopen
    # a channel or prevent a factual answer about paying in China.
    value = normalize("NFKC", text or "")
    if _au_service(context):
        return re.sub(r"微信支付|\bwechat\s*pay\b", "", value, flags=re.I)
    return value


def _au_service(context):
    market = context.get("skills", {}).get("market") or {}
    return market.get("id") in ("au_page", "au_intl", "au_zh")


def contact_repair_scope(context):
    return context.get("event") == "customer_message" and _au_service(context)


def restricted_contact_reply(context, decision):
    """Classify a denied action only after independent replies have been separated."""
    if (not contact_repair_scope(context) or decision.get("action") != "reply"
            or decision.get("company_inquiry") or decision.get("notify_contact")
            or decision.get("handoff_reason") or decision.get("handoff_type", "other") != "other"
            or decision.get("await_customer")):
        return False
    profile = decision.get("profile") or {}
    if not (decision.get("opt_out") is True or profile.get("contact_capture_declined") is True
            or profile.get("contact_preference") == "current_channel_only"):
        return False
    return any(is_invitation(m) or undeclared_chat_channel(context, decision, m) for m in decision["messages"])


def unsolicited_channel(context, message, update=None):
    """After a refusal, do not reintroduce an external channel in untagged copy.

    A customer's own new question about a channel can still be answered.
    Actual invitations remain subject to the separate permission check.
    """
    profile = context.get("profile") or {}
    declined = any(data.get("contact_capture_declined") or data.get("contact_preference") == "current_channel_only"
                   for data in (profile, update or {}))
    if not declined and not (update or {}).get("calls_declined"):
        return False
    if is_invitation(message):
        return False
    text = _messaging_text(context, message.get("text"))
    customer = [_messaging_text(context, m.get("content")) for m in context.get("buffered_questions", [])
                if m.get("direction") == "incoming" and not m.get("private")
                and m.get("status") not in ("draft", "queued", "cancelled", "failed", "unknown", "submission_unknown")]
    return any(pattern.search(text) and not any(pattern.search(t) for t in customer)
               for channel, pattern in _CHANNEL_IDENTIFIERS.items() if declined or channel != "电话")


def undeclared_chat_channel(context, decision, message):
    """A new messaging address belongs to a permission-checked action.

    A current customer question or volunteered detail can still be answered
    in ordinary text. Channel names do not constitute a request or consent.
    """
    if is_invitation(message) or not _au_service(context):
        return False
    text = _messaging_text(context, message.get("text"))
    patterns = [_CHANNEL_IDENTIFIERS[name] for name in ("LINE", "WhatsApp", "微信", "Email")]
    used = [p for p in patterns if p.search(text)]
    if not used:
        return False
    # A newly recorded refusal can name the very channel being declined.
    update = decision.get("profile") or {}
    if (decision.get("opt_out") or decision.get("await_customer") or update.get("contact_capture_declined")
            or update.get("contact_preference") == "current_channel_only"):
        return True
    current = [_messaging_text(context, m.get("content")) for m in fresh_questions(context)
               if m.get("id") not in context.get("product_title_message_ids", [])
               and m.get("status") != "withdrawn"]
    return any(not any(p.search(t) for t in current) for p in used)


def service_allows_invitation(bundle, decision, default, *, context=None):
    """Intersect product-level restrictions with the entry's approved channels."""
    restricted = (bundle.get("market") or {}).get("same_channel_products")
    if not restricted:
        return True
    # An invitation cannot supply its own authority. Its route can, however,
    # narrow a valid permission when another service is involved.
    messages = decision.get("messages", [])
    targets = {m["route"] for m in messages if m.get("route") and not is_invitation(m)}
    if default:
        targets.add(default)
    if not targets:
        return False
    targets.update(m[key] for m in messages for key in ("route", "route_variant") if m.get(key))
    if topic := (decision.get("profile") or {}).get("discussion_route"):
        if not isinstance(topic, str):
            return False
        targets.add(topic)
    if context:
        previous = context.get("profile") or {}
        prior = (context.get("route_variant"), previous.get("discussion_route"))
        if any(route in restricted for route in prior):
            # Changing the conversation language or recommending a different
            # service is not a customer selection of a new contract.
            from app.reception_v3.route_choice import selection_source

            if not selection_source(decision, context, context.get("route_understanding")):
                return False
            targets.add(decision["route_variant"])
    return targets <= bundle["routes"].keys() and not targets.intersection(restricted)


def _service_contact(context, decision):
    bundle = context.get("skills", {})
    if not (bundle.get("market") or {}).get("same_channel_products"):
        return True
    from app.reception_v3.route_choice import reply_route

    previous = context.get("profile") or {}
    scope = reply_route(decision, previous, context.get("route_variant"))
    return service_allows_invitation(bundle, decision, scope or previous.get("discussion_route"), context=context)


def preview_invitation_error(bundle, message, preferred=None, *, route=None):
    """Check both a proposed invitation and its rendered draft against the current preview."""
    if not bundle.get("market") or not is_invitation(message):
        return None
    if not service_allows_invitation(bundle, {"messages": [message]}, route or message.get("route_variant")):
        return "这项服务留在当前对话接待，保留行程答复。"
    config = bundle.get("lead_capture", {})
    allowed = config.get("channels", []) if config.get("enabled") else []
    if isinstance(preferred, str) and (preferred in _CHANNEL_IDENTIFIERS or preferred == "current_channel_only"):
        allowed = [preferred] if preferred in allowed else []
    if not allowed:
        return "当前渠道权限不允许外部邀联，请在当前平台继续咨询。"
    text = normalize("NFKC", message.get("content") or message.get("text") or "")
    if any(
        channel not in allowed and pattern.search(text) for channel, pattern in _CHANNEL_IDENTIFIERS.items()
    ):
        return "邀联中出现本入口未开放的渠道。仅可使用：" + "、".join(allowed) + "。"
    return None


def already_invited(messages):
    return any(
        m.get("direction") == "outgoing"
        and not m.get("private")
        and m.get("status") in DELIVERED
        and is_invitation(m)
        for m in messages
    )


def can_follow_up(state, profile):
    # A customer declining an exchange of contact details may still talk here.
    return not (
        any(state.get(k) for k in ("human_followup", "handoff", "opt_out", "lead_assist", "await_customer"))
        or profile.get("reception_status") == "abusive"
        or profile.get("contact_value")
        or profile.get("contact_status") in CAPTURED
    )


def proactive_channels(config, profile=None):
    if not config.get("enabled", True):
        return []
    from app.reception_config import SUPPORTED_CONTACT_CHANNELS

    on_request = config.get("customer_initiated_channels", ["Email"])
    available = [ch for ch in config.get("channels", SUPPORTED_CONTACT_CHANNELS) if ch not in on_request]
    if (profile or {}).get("calls_declined"):
        available = [ch for ch in available if ch != "电话"]
    preferred = (profile or {}).get("contact_preference")
    if isinstance(preferred, str) and preferred in _CHANNEL_IDENTIFIERS:
        return [preferred] if preferred in available else []
    return available


def accepts_contact(state, profile):
    return (
        can_follow_up(state, profile)
        and not state.get("contact_deferred")
        and not profile.get("contact_capture_declined")
        and profile.get("contact_preference") != "current_channel_only"
    )


def can_invite(config, state, profile):
    """Recheck current permissions, including for a queued draft."""
    preferred = profile.get("contact_preference")
    return bool(
        config.get("enabled", True)
        and accepts_contact(state, profile)
        and not (preferred == "电话" and profile.get("calls_declined"))
        and (proactive_channels(config, profile) or preferred in config.get("channels", []))
    )


def can_offer(context, decision=None):
    """First proactive invitation. Unsolicited contact details never require this permission."""
    if context.get("event") == "interaction_due":
        return False
    skills = context.get("skills", {})
    config = skills.get("lead_capture", {})
    state = context.get("state", {})
    previous = context.get("profile", {})
    decision = decision or {}
    profile = {**previous, **decision.get("profile", {})}
    if context.get("event") == "silence_due" and skills.get("market"):
        from app.reception_v3.post_quote import due

        if not (
            config.get("next_day_invitation_enabled")
            or config.get("post_quote_invitation_minutes")
            and due(context)
        ):
            return False
    if (
        decision.get("opt_out")
        or decision.get("await_customer")
        or decision.get("notify_contact")
        or decision.get("profile", {}).get("calls_declined")
        or not proactive_channels(config, profile)
        or not can_invite(config, state, previous)
        or not can_invite(config, state, profile)
        or already_invited(context.get("messages", []))
    ):
        return False
    route = decision.get("route_variant") or context.get("route_variant")
    if not _service_contact(context, decision):
        return False
    if config.get("require_supported_route") and route not in skills.get("routes", {}):
        return False
    if config.get("require_party_size"):
        from app.reception_v3.consultation import withdraws_party

        if withdraws_party(decision) or not (profile.get("party_size") or profile.get("party_size_min")):
            return False
    if config.get("require_departure_window") and not profile.get("departure_window"):
        return False
    return True


def fresh_questions(context):
    """Only customer input after a pause may resume it, even if a reply was interrupted."""
    from app.reception_v3.consultation import customer_input

    if context.get("event") != "customer_message":
        return []
    state = context.get("state", {})
    anchor = state.get("await_customer") or state.get("contact_deferred")
    newer = None
    if anchor:
        history = context.get("messages", [])
        index = next((i for i, m in enumerate(history) if m.get("id") == anchor), None)
        if index is None:
            return []
        newer = {m.get("id") for m in history[index + 1:]}
    return [
        m for m in context.get("buffered_questions", [])
        if customer_input(m) and (newer is None or m.get("id") in newer)
    ]


def requested_channel(context, decision):
    """Allow a customer's new channel choice or correction of an unusable WeChat ID once."""
    if decision.get("await_customer") or decision.get("opt_out") or decision.get("notify_contact"):
        return None
    config = context.get("skills", {}).get("lead_capture", {})
    # Only the customer's new request can lift a temporary hold. All other
    # permission checks still apply, including opt-out and handoff.
    state = {k: v for k, v in context.get("state", {}).items() if k not in ("await_customer", "contact_deferred")}
    previous = context.get("profile", {})
    update = decision.get("profile", {})
    if (not can_follow_up(state, previous) or not can_invite(config, state, {**previous, **update})
            or not _service_contact(context, decision)):
        return None
    inbound = [
        m
        for m in fresh_questions(context)
        if m.get("id") not in context.get("product_title_message_ids", [])
    ]
    if not inbound:
        return None
    preferred = update.get("contact_preference")
    if preferred in config.get("channels", []) and (
        preferred != previous.get("contact_preference") or previous.get("contact_capture_declined")
        or context.get("state", {}).get("contact_deferred")
        or preferred == "电话" and previous.get("calls_declined")
    ):
        # Only an explicitly mentioned channel can reopen a previous refusal.
        # Model chooses intent; channel name alone never starts an invitation.
        aliases = {
            "Email": ("email", "e-mail", "信箱", "郵箱", "邮箱", "電郵", "电邮"),
            "微信": ("wechat", "微信", "weixin"),
            "电话": ("电话", "電話", "phone"),
        }
        names = aliases.get(preferred, (preferred.casefold(),))
        texts = [m.get("content") or "" for m in inbound]
        if _au_service(context):
            texts = [_messaging_text(context, text) for text in texts]
        if any(
            re.search(
                r"(?<![a-z])" + re.escape(name) + r"(?![a-z])" if name.isascii() else name,
                text.casefold(),
            )
            for name in names
            for text in texts
        ):
            return preferred
    raw = update.get("wechat_raw_id")
    if (
        isinstance(raw, str)
        and raw != previous.get("wechat_raw_id")
        and update.get("contact_status") == "raw_id_needs_qr"
        and "微信" in config.get("channels", [])
        and raw.lower().startswith("wxid_")
        and any(raw in (m.get("content") or "") for m in inbound)
    ):
        return "微信"
    return None


def third_party_invitation(message):
    """A channel invitation belongs to this conversation's participant.

    Check the recipient attached to an actual contact field on the outgoing
    invitation. Mentioning an agent's guests, their route, or their needs
    does not change the recipient. This never interprets an incoming turn.
    """
    if not is_invitation(message):
        return False
    text = normalize("NFKC", message.get("content") or message.get("text") or "")
    for field in (*_CHANNEL_IDENTIFIERS.values(), re.compile(r'聯絡方式|联系方式|聯絡資料|联系资料')):
        for match in field.finditer(text):
            if re.search(r'(?:客人|客戶|客户|旅客)(?:本人)?\s*的?\s*$', text[:match.start()]):
                return True
    return False


def phone_invitation(message):
    """Check channel identifiers only in a declared invitation, including a rendered script."""
    text = message.get("content") or message.get("text") or ""
    return is_invitation(message) and bool(_CHANNEL_IDENTIFIERS["电话"].search(normalize("NFKC", text)))


def pause_conflicts(decision):
    """Identify incompatible actions by field, without saving customer text."""
    if not decision.get("await_customer"):
        return []
    action = decision.get("action")
    conflicts = [key for key in ("start_introduction", "reference_introduction_route", "notify_contact",
                                  "opt_out", "next_check_minutes", "followup_checkpoint") if decision.get(key)]
    if action == "queue" or (action != "reply" and decision.get("messages")):
        conflicts.append("action")
    if decision.get("profile", {}).get("contact_preference") not in (None, "current_channel_only"):
        conflicts.append("profile.contact_preference")
    if any(is_invitation(m) for m in decision.get("messages", [])):
        conflicts.append("contact_invitation")
    return conflicts


def pacing_error(context, decision):
    """Validate the chosen action, never infer intent from customer wording."""
    waiting = decision.get("await_customer")
    state = context.get("state", {})
    if waiting and not fresh_questions(context):
        return "await_customer 只适用于本轮新收到的客户消息。"
    introduction = decision.get("start_introduction") or decision.get("reference_introduction_route")
    conflicts = pause_conflicts(decision)
    if conflicts:
        return ("等待客户主动继续时只答当前问题或 wait，取消介绍、邀联和预约。明确停联单独用 opt_out。"
                "请根据客户原话核对 await_customer 与 " + ", ".join(conflicts))
    if (state.get("contact_deferred") and not decision.get("notify_contact")
            and decision.get("profile", {}).get("contact_preference") not in (None, "current_channel_only")
            and not requested_channel(context, decision)):
        return "客户此前暂缓交换联系方式。仅在新的客户消息主动要求该渠道时才更新偏好。"
    if introduction and decision.get("opt_out"):
        return "本轮明确停联时请停止介绍，保留必要答复。"
    if introduction:
        substantive = decision.get("substantive_reply")
        if state.get("await_customer") and (substantive is not True or not fresh_questions(context)):
            return "等待客户继续期间，需要本轮有新的实际咨询才能恢复介绍。"
        if state.get("intake_answered") and substantive is False and context.get("event") == "customer_message":
            return "先依据最新原话判断。确认有实际需求才填 substantive_reply=true 并介绍，意愿不明时等待客户。"
    return None


def call_preference_error(context, decision):
    """Apply the model's channel decision to both new replies and replayed decisions."""
    previous = context.get("profile") or {}
    update = decision.get("profile") or {}
    if "calls_declined" in update and not isinstance(update["calls_declined"], bool):
        return "calls_declined 只接受布尔值，未变更请省略。"
    if not previous.get("calls_declined") and not update.get("calls_declined"):
        return None
    if update.get("calls_declined") is False:
        if requested_channel(context, decision) != "电话":
            return "只有客户本轮主动指定电话，才能解除此前的电话限制。"
        return None
    if update.get("contact_preference") == "电话":
        return "客户要求文字沟通，不能把电话记成偏好渠道。"
    for message in decision.get("messages", []):
        if phone_invitation(message):
            return "客户要求文字沟通，不主动提议电话。"
        if update.get("calls_declined") and (
            is_invitation(message) and not requested_channel(context, decision)
            or unsolicited_channel(context, message, update)
        ):
            return "本轮客户限制了沟通方式，请保留该偏好并直接答疑，不主动换平台。"
    return None
