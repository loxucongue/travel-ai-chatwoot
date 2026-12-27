"""Optional, reviewed campaign context. Never interpret customer text or notes."""
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.models import ChatwootConnection, ConversationState, InboxBinding, MessageEvent, WebhookEvent
from app.reception_v3.consultation import UNSENT


Region = Literal["AU", "TW", "MY", "CN", "SG", "US", "EU", "NZ", "HK"]
_UNAVAILABLE = UNSENT | {"deleted", "withdrawn", "recalled"}


class Campaign(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    ad_id: str = Field(min_length=1, max_length=32, pattern=r"^[0-9]+$")
    region: Region
    product: str = ""


def public_hint(value, products):
    """Fail closed if a caller supplies raw metadata or a product outside the projection."""
    if (type(value) is not dict or value.keys() != {"region", "product"}
            or not isinstance(products, (dict, list, tuple, set, frozenset))):
        return None
    region, product = value["region"], value["product"]
    if (type(region) is not str or region not in get_args(Region)
            or type(product) is not str or product and product not in products):
        return None
    return {"region": region, "product": product}


def _pending(row):
    state = (row.controls or {}).get("v3") or {}
    pending = state.get("buffered_questions")
    if (not isinstance(pending, list) or not pending or state.get("pending_event") != "customer_message"
            or state.get("handoff") or state.get("opt_out") or row.controls.get("human")):
        return None
    first = next((m for m in row.messages or [] if not m.get("private")
                  and m.get("direction") in ("incoming", "withdrawn")), None)
    if (not first or first["direction"] != "incoming" or first.get("status") in _UNAVAILABLE
            or first.get("id") not in pending or first.get("id") in (state.get("operator_resume_history_ids") or [])):
        return None
    return first.get("id")


def _first_source(db, row, scope, pending):
    """Do not promote a later referral if the first public inbound has no usable one."""
    attrs = MessageEvent.content_attributes
    first = db.execute(
        select(MessageEvent.chatwoot_message_id, MessageEvent.status,
               attrs["deleted"], attrs["external_echo"], attrs["edited"], attrs["is_edited"], attrs["edited_at"],
               attrs["referral"]["ad_id"])
        .join(ConversationState, ConversationState.id == MessageEvent.conversation_state_id)
        .join(InboxBinding, InboxBinding.id == ConversationState.inbox_binding_id)
        .where(
            MessageEvent.conversation_state_id == row.conversation_state_id,
            ConversationState.tenant_id == scope["tenant_id"],
            InboxBinding.tenant_id == scope["tenant_id"],
            InboxBinding.id == scope["inbox_binding_id"],
            InboxBinding.chatwoot_inbox_id == scope["chatwoot_inbox_id"],
            MessageEvent.direction == "incoming", MessageEvent.private.is_(False),
        )
        .order_by(MessageEvent.created_at, MessageEvent.chatwoot_message_id)
        .limit(1)
    ).first()
    if first is None:
        return None
    mid, status, deleted, echo, edited, is_edited, edited_at, ad_id = first
    if (pending != f"cw-{mid}" or not isinstance(ad_id, str) or deleted or echo
            or edited or is_edited or edited_at or status in _UNAVAILABLE):
        return None
    return mid, ad_id


def _updated(db, scope, mid):
    # Mirroring merges message_updated attributes into the original record.
    # Check only event metadata for this binding. Never read the webhook body.
    change = (select(WebhookEvent.id)
              .join(ChatwootConnection, ChatwootConnection.id == WebhookEvent.connection_id)
              .where(ChatwootConnection.tenant_id == scope["tenant_id"],
                     WebhookEvent.account_id == ChatwootConnection.account_id,
                     WebhookEvent.inbox_id == scope["chatwoot_inbox_id"],
                     WebhookEvent.event == "message_updated",
                     WebhookEvent.resource_id == str(mid)))
    return db.scalar(select(change.exists()))


def hint(db, row):
    """Project the session's approved mapping only, without a raw identifier or payload."""
    from app.reception_v3 import market_release

    if row.environment != "live" or not (row.controls or {}).get(market_release.PIN):
        return None
    pending = _pending(row)
    if not pending:
        return None
    try:
        record = market_release.approved(db, row)
    except market_release.ReleaseError:
        return None
    if not record.get("campaigns"):
        return None
    source = _first_source(db, row, record["scope"], pending)
    if source is None:
        return None
    mid, ad_id = source
    for item in record["campaigns"]:
        if item["ad_id"] == ad_id:
            if _updated(db, record["scope"], mid):
                return None
            return public_hint({"region": item["region"], "product": item["product"]}, record["products"])
    return None
