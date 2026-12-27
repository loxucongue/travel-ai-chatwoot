"""Execution limits for the TW winter product. No keyword-based route selection."""
import re
import unicodedata

ROUTE = "harbin_tw_9d"
MONEY = re.compile(
    r"(?:[$¥]|人民幣|人民币|台幣|台币|CNY|RMB|TWD|NT)\s*[零一二三四五六七八九十百千萬万兩两\d]"
    r"|[\d零一二三四五六七八九十百千萬万兩两.,]+\s*(?:元|塊|块|萬|万|千|RMB|CNY|TWD|/人)"
    r"|(?:團費|团费|每位|每人|報價|报价|起價|总价|總價)\D{0,5}\d{3,}"
    r"|(?<!\d)\d{1,3},\d{3}(?!\d)",
    re.I,
)


def review(decision, row, event):
    if decision["action"] == "handoff" and event not in (
        "interaction_due",
        "silence_due",
    ):
        return decision
    route = decision.get("route_variant") or row.controls.get("route_variant")
    messages = decision.get("messages", [])
    if route != ROUTE and not any(m.get("route") == ROUTE or
        (not route and re.search("哈爾濱|哈尔滨|雪鄉|雪乡",m.get("text") or "")) for m in messages):
        return decision
    profile = {**(row.memory or {}), **(decision.get("profile") or {})}
    closed = (
        profile.get("contact_capture_declined")
        or profile.get("contact_value")
        or profile.get("contact_status")
        in (
            "captured",
            "provided",
            "self_reported_added",
            "attachment_pending_verification",
        )
    )
    reason = ""
    count = profile.get("party_size")
    if route == ROUTE and type(count) is int and (count == 1 or count >= 15) and not decision.get("opt_out"):
        reason = "哈爾濱特殊人數，請顧問確認包車及成行條件"
    for m in messages:
        text = unicodedata.normalize("NFKC", m.get("text") or "")
        if (
            m.get("is_trip_quote")
            or m.get("quote_options")
            or (m.get("script_id") or "").startswith("price")
            or MONEY.search(text)
            or re.search(r"(?<![\d/])(?:[1-9]\d{4,}|[3-9]\d{3})(?![\d/年月日])", text)
        ):
            reason = "哈爾濱9日須由顧問核價"
        if closed and (
            m.get("purpose") == "contact_invitation"
            or m.get("script_id") == "contact_request"
            or re.search(r"@china2go|china2go-cits", text, re.I)
        ):
            reason = "聯絡意願已記錄，請核對回覆"
    if closed and event in ("interaction_due", "silence_due"):
        reason = "已留資或拒聯，停止主動跟進"
    if not reason:
        if closed:
            return {**decision, "stop_followup": True, "followup_checkpoint": ""}
        return decision
    # Do not allow blocked text into the interaction timer or a customer delivery plan.
    if event in ("interaction_due", "silence_due"):
        return None
    return {
        **decision,
        "action": "handoff",
        "handoff_reason": reason,
        "handoff_type": "other",
        "messages": [],
        "start_introduction": False,
        "notify_contact": False,
    }


# Only confirmed TW inboxes may opt in. No production ids inferred from page names.
TW_INBOX_IDS = frozenset({128853, 142196, 152413, 152400, 151638})
_SOURCE = re.compile(
    r"^(?:(?:你好|您好|哈囉|hi|hello)[，,！!～~]*)?"
    r"(?:(?:我(?:們|们)?(?:是|從|从|看了|看到|看過|看过)|從|从|來自|来自|想了解|請問|请问))?"
    r"(?:j旅冰雪團|j的?旅(?!行)|justtravel|jtravel|jlv)"
    r"(?=$|[，,。！？!?～~、]|粉絲|粉丝|推薦|推荐|介紹|介绍|來的|来的|冰雪團|攻略|的粉|的影片|的視頻|哈爾濱|哈尔滨)",
    re.I,
)


def source_review(db, row, event, decision):
    """Handle explicit referrals only in this turn. Ambiguous language stays with the model."""
    if (
        event != "customer_message"
        or decision.get("opt_out")
        or row.controls.get("human")
    ):
        return decision
    state = row.controls.get("v3", {})
    ids = set(state.get("buffered_questions", []))
    if not ids or state.get("handoff") or state.get("opt_out") or row.inbox_binding_id is None:
        return decision
    from app.models import InboxBinding

    binding = db.get(InboxBinding, row.inbox_binding_id)
    if not binding or binding.chatwoot_inbox_id not in TW_INBOX_IDS:
        return decision
    for m in row.messages:
        if (
            m.get("id") not in ids
            or m.get("direction") != "incoming"
            or m.get("private")
        ):
            continue
        text = "".join(unicodedata.normalize("NFKC", m.get("content") or "").split())
        if _SOURCE.match(text) and not re.search("不是|並非|并非|無關|无关|不要|沒看|没看", text):
            from app.reception_v3.runtime import Decision

            return Decision(
                action="handoff",
                route_variant=row.controls.get("route_variant", ""),
                handoff_reason="J旅來源，請依本輪原訊息核對目的地及需求",
            ).model_dump()
    return decision


def scope(db, row, bundle):
    if ROUTE not in bundle["routes"]:
        return bundle
    if row.environment != "live" and not getattr(row, "inbox_binding_id", None):
        return bundle
    from app.models import InboxBinding
    binding = db.get(InboxBinding, row.inbox_binding_id)
    if binding and binding.chatwoot_inbox_id in TW_INBOX_IDS:
        return bundle
    import json, hashlib
    bundle = {**bundle, "routes":dict(bundle["routes"]), "routing":dict(bundle["routing"])}
    bundle["routes"].pop(ROUTE)
    enabled=bundle["routing"]["enabled_route_variants"]
    bundle["routing"]["enabled_route_variants"]=[r for r in enabled if r!=ROUTE]
    bundle.pop("digest",None)
    bundle["digest"]=hashlib.sha256(json.dumps(bundle,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
    return bundle
