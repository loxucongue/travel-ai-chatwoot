"""Reviewed service markets for new live sessions, scoped to one Chatwoot binding.

A small pointer + draft is updated atomically. Approved revisions are separate records:
old conversations keep their approved products and contact limits, even after rollback.
Nothing here enables AI, sends a message, or promotes a personal rehearsal catalog.
"""
from hashlib import sha256
import json

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.channel_ai import channel_settings
from app.models import AppSetting, AuditLog, ConversationState, InboxBinding, Tenant, utcnow
from app.operations import is_admin
from app.reception_v3 import communication, markets
from app.reception_v3.campaign_source import Campaign

from app.pilot_market import PIN as PIN, settings_key


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    inbox_binding_id: int = Field(gt=0)
    revision: int = Field(ge=0)


class Selection(Change):
    market: str = Field(min_length=1, max_length=40)
    locale: str = Field(min_length=1, max_length=16)
    products: list[str] = Field(min_length=1, max_length=64)
    channels: list[str] = Field(max_length=16)
    followup_enabled: bool = False
    style: communication.Style | None = None
    campaigns: list[Campaign] = Field(default_factory=list, max_length=100)


class Publish(Change):
    reviewed_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class Rollback(Change):
    version: int = Field(ge=0)


class ReleaseError(ValueError):
    def __init__(self, code, status=409):
        super().__init__(code)
        self.status = status


def _scope(inbox):
    return {"tenant_id": inbox.tenant_id, "inbox_binding_id": inbox.id,
            "chatwoot_inbox_id": inbox.chatwoot_inbox_id}


def _key(inbox):
    return settings_key(inbox)


def _hash(data):
    return sha256(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _source(record):
    """Detect changes to approved content without invalidating unrelated market edits."""
    data = markets.catalog()
    config = data["markets"].get(record["market"])
    if not config or not set(record["products"]) <= set(config["products"]):
        raise ReleaseError("market_source_changed")
    data = markets.for_market(record["market"], data)
    return _hash({
        **({"guides": markets.guides_for(data, record["products"])} if data.get("guides") else {}),
        "config": {k: v for k, v in config.items() if k not in ("products", "inherit_cny_pricing")},
        "rates": [k for k in record["products"] if k in config.get("inherit_cny_pricing", [])],
        "products": {k: data["products"][k] for k in record["products"]},
        "communication": record["approved_styles"],
        **({"campaigns": record["campaigns"]} if record.get("campaigns") else {}),
    })


def _state(db, inbox):
    return db.scalar(select(AppSetting.value).where(AppSetting.key == _key(inbox))) or {
        "revision": 0, "active": 0, "draft": None, "latest": 0,
    }


def _version(db, inbox, version):
    if type(version) is not int or version <= 0:
        raise ReleaseError("market_version_not_found")
    record = db.scalar(select(AppSetting.value).where(AppSetting.key == f"{_key(inbox)}:v:{version}"))
    if not record or record.get("version") != version or record.get("scope") != _scope(inbox):
        raise ReleaseError("market_version_not_found")
    return record


def _options(bundle):
    choices = [item for item in markets.choices(bundle["lead_capture"])
               if not markets.catalog()["markets"][item["id"]].get("rehearsal_only")]
    for item in choices:
        styles = communication.snapshot(communication.builtins(), item["id"])
        item["style"] = styles["styles"][styles["entry"]]
        item["followup_enabled"] = bool(bundle["silence"]["enabled"] and bundle["silence"].get("live_enabled"))
        # The public catalog lists potential rate bindings. Show only verified rates here.
        same_channel = markets.catalog()["markets"][item["id"]].get("same_channel_families")
        if item["shared_rates"] or same_channel:
            projection = markets.project(bundle, item["id"])
            item["shared_rates"] = [key for key, spec in projection["routes"].items()
                                    if spec["party_pricing_enabled"]]
            if same_channel:
                item["same_channel_products"] = list(projection["market"]["same_channel_products"])
    return choices


def view(db, inbox, user, bundle):
    state = _state(db, inbox)
    channels = channel_settings(db)
    selected = next(row for row in channels["items"] if row["id"] == inbox.id)
    channel = {**selected, "global_sending_enabled": channels["global_sending_enabled"],
               "tenant_ai_enabled": db.get(Tenant, inbox.tenant_id).ai_enabled}
    versions = db.scalars(select(AppSetting.value).where(
        AppSetting.key.startswith(_key(inbox) + ":v:"))).all()
    history = sorted(versions, key=lambda v: v["version"], reverse=True)
    active = next((v for v in history if v["version"] == state["active"]), None)
    return {**_scope(inbox), "revision": state["revision"], "active": active, "draft": state["draft"],
            "history": history, "can_publish": is_admin(user), "options": _options(bundle),
            "locales": markets.LOCALES, "channel": channel}


def _subset(selected, allowed):
    return len(set(selected)) == len(selected) and set(selected) <= set(allowed)


def _prepare(inbox, payload, bundle):
    option = next((item for item in _options(bundle) if item["id"] == payload.market), None)
    if not option or payload.locale not in markets.LOCALES:
        raise ReleaseError("invalid_market_selection", 422)
    if not _subset(payload.products, option["products"]):
        raise ReleaseError("invalid_market_products", 422)
    if not _subset(payload.channels, option["channels"]):
        raise ReleaseError("invalid_market_channels", 422)
    if (len({item.ad_id for item in payload.campaigns}) != len(payload.campaigns)
            or any(item.product and item.product not in payload.products for item in payload.campaigns)):
        raise ReleaseError("invalid_market_campaigns", 422)
    if payload.followup_enabled and not option["followup_enabled"]:
        raise ReleaseError("market_followup_disabled", 422)
    excluded = {"revision", "inbox_binding_id"}
    if not payload.campaigns:
        # Omit the key to preserve legacy digests, including on older worker serializers.
        excluded.add("campaigns")
    item = {
        **payload.model_dump(exclude=excluded),
        "style": payload.style.model_dump() if payload.style else option["style"],
        "approved_styles": communication.snapshot(communication.builtins(), payload.market),
        "label": option["label"], "timezone": option["timezone"], "scope": _scope(inbox),
        "shared_rates": [key for key in payload.products if key in option["shared_rates"]],
    }
    projection = markets.project(bundle, payload.market, payload.locale, approval=item)
    item["preview"] = [
        {"product": key, "name": spec["name"], "overview": spec["groups"]["overview"]["text"],
         "auto_quote": spec["party_pricing_enabled"]}
        for key, spec in projection["routes"].items()
    ]
    item["quote_wait"] = projection["lead_capture"]["post_quote_invitation_minutes"]
    item["source"] = _source(item)
    item["digest"] = _hash(item)
    return item


def _recheck(inbox, record, bundle):
    try:
        selection = Selection(inbox_binding_id=inbox.id, revision=0, campaigns=record.get("campaigns", []), **{
            k: record[k] for k in ("market", "locale", "products", "channels", "style", "followup_enabled")
        })
        current = _prepare(inbox, selection, bundle)
    except (ReleaseError, ValidationError) as exc:
        raise ReleaseError("market_source_changed") from exc
    if current["digest"] != record["digest"]:
        raise ReleaseError("market_source_changed")


def _write(db, inbox, state, previous):
    key = _key(inbox)
    state["revision"] = previous + 1
    if not previous:
        db.add(AppSetting(key=key, value=state))
        try:
            db.flush()
        except IntegrityError as exc:
            db.rollback()
            raise ReleaseError("market_revision_changed") from exc
    else:
        result = db.execute(update(AppSetting).where(
            AppSetting.key == key, AppSetting.value["revision"].as_integer() == previous,
        ).values(value=state).execution_options(synchronize_session=False))
        if result.rowcount != 1:
            raise ReleaseError("market_revision_changed")


def change(db, inbox, user, payload, bundle):
    """The router enforces manager/CSRF and scope. Only admins may move the live pointer."""
    if payload.inbox_binding_id != inbox.id:
        raise ReleaseError("inbox_forbidden", 403)
    if not isinstance(payload, Selection) and not is_admin(user):
        raise ReleaseError("market_review_forbidden", 403)
    state = _state(db, inbox)
    if state["revision"] != payload.revision:
        raise ReleaseError("market_revision_changed")
    previous = state["active"]
    if isinstance(payload, Selection):
        action = "draft"
        record = {**_prepare(inbox, payload, bundle), "version": state["latest"] + 1,
                  "author_id": user.id, "saved_at": utcnow()}
        state["draft"] = record
    elif isinstance(payload, Publish):
        action = "publish"
        record = state["draft"]
        if not record or payload.reviewed_digest != record["digest"]:
            raise ReleaseError("market_review_changed")
        _recheck(inbox, record, bundle)
        record = {**record, "reviewer_id": user.id, "published_at": utcnow()}
        state.update(active=record["version"], latest=record["version"], draft=None)
    else:
        action = "rollback"
        record = _version(db, inbox, payload.version) if payload.version else None
        if record:
            _recheck(inbox, record, bundle)
        state["active"] = payload.version
    _write(db, inbox, state, payload.revision)
    if action == "publish":
        db.add(AppSetting(key=f"{_key(inbox)}:v:{record['version']}", value=record))
    db.add(AuditLog(tenant_id=inbox.tenant_id, user_id=user.id, action=f"market.{action}",
                    resource_type="inbox_binding", resource_id=str(inbox.id),
                    details={"revision": state["revision"], "previous": previous, "active": state["active"],
                             "digest": record["digest"] if record else None}))
    db.flush()


def _binding(db, row):
    inbox = db.get(InboxBinding, row.inbox_binding_id) if row.inbox_binding_id else None
    conversation = db.get(ConversationState, row.conversation_state_id) if row.conversation_state_id else None
    if (not inbox or not conversation or conversation.inbox_binding_id != inbox.id
            or conversation.tenant_id != inbox.tenant_id):
        raise ReleaseError("market_scope_mismatch")
    return inbox


def pin_session(db, row):
    """Called exactly at live session creation, never on resume or an ordinary turn."""
    if row.environment != "live" or PIN in (row.controls or {}):
        return
    if (row.controls or {}).get("market_preview"):
        raise ReleaseError("preview_only")
    inbox = _binding(db, row)
    active = _state(db, inbox)["active"]
    if active:
        record = _version(db, inbox, active)
        row.controls = {**(row.controls or {}), PIN: {
            **_scope(inbox), "version": active, "digest": record["digest"],
            "conversation_state_id": row.conversation_state_id,
        }}


def approved(db, row):
    pin = row.controls.get(PIN)
    if row.environment != "live" or not isinstance(pin, dict) or row.controls.get("market_preview"):
        raise ReleaseError("market_scope_mismatch")
    inbox = _binding(db, row)
    record = _version(db, inbox, pin.get("version"))
    if pin != {**_scope(inbox), "conversation_state_id": row.conversation_state_id,
               "version": record["version"], "digest": record["digest"]}:
        raise ReleaseError("market_scope_mismatch")
    if record.get("campaigns"):
        # The pilot dispatcher verifies this same envelope before admission.
        # Also enforce it for pinned readers outside the dispatcher.
        metadata = ("version", "author_id", "saved_at", "reviewer_id", "published_at", "digest")
        if (not record.get("reviewer_id") or not record.get("published_at")
                or record["digest"] != _hash({k: v for k, v in record.items() if k not in metadata})):
            raise ReleaseError("market_source_changed")
    if record["source"] != _source(record):
        raise ReleaseError("market_source_changed")
    return record
