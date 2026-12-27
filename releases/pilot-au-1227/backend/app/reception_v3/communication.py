"""Rehearsal-only expression preferences. Never alter the offer or tool permissions."""

from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from app.models import AppSetting

CATALOG = (
    Path(__file__).resolve().parents[3]
    / "data/knowledge/china2go/communication-styles.json"
)
KEY = "_communication"
TOOL = "adapt_communication"
MAX_STYLES = 32
SOURCES = ("customer", "preference", "neutral", "personal", "clear_personal")


class Style(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    label: str = Field(min_length=1, max_length=36)
    terms: str = Field(min_length=1, max_length=120)
    tone: str = Field(min_length=1, max_length=120)
    etiquette: str = Field(min_length=1, max_length=120)
    sales: str = Field(min_length=1, max_length=160)


class EditStyle(Style):
    inbox_binding_id: int = Field(gt=0)
    revision: int = Field(ge=1)
    id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,39}$")


@lru_cache(maxsize=1)
def builtins():
    data = json.loads(CATALOG.read_text(encoding="utf8"))
    styles = {}
    for row in data["items"]:
        values = dict(row)
        key = values.pop("id")
        if key in styles:
            raise ValueError("duplicate_communication_style")
        styles[key] = Style.model_validate(values).model_dump()
    if "neutral" not in styles or not set(data["defaults"].values()) <= styles.keys():
        raise ValueError("invalid_communication_defaults")
    return {"styles": styles, "defaults": data["defaults"], "revision": 1}


def key_for(owner, inbox):
    return f"trial-voice:{owner}:{inbox}"


def settings_for(db, owner, inbox):
    if inbox:
        setting = db.get(AppSetting, key_for(owner, inbox))
        if setting:
            return deepcopy(setting.value)
    return deepcopy(builtins())


def options(book):
    return {
        "items": [{"id": key, **v} for key, v in book["styles"].items()],
        "defaults": book["defaults"],
        "revision": book["revision"],
    }


def save(db, owner, edit):
    """Replace one record, including on the 1000th edit. Never concatenate revisions."""
    key = key_for(owner, edit.inbox_binding_id)
    book = settings_for(db, owner, edit.inbox_binding_id)
    if book["revision"] != edit.revision:
        return None
    items = book["styles"]
    if edit.id and edit.id not in items:
        raise ValueError("style_not_found")
    if not edit.id and len(items) >= MAX_STYLES:
        raise ValueError("style_catalog_full")
    if any(
        k != edit.id and v["label"].casefold() == edit.label.casefold()
        for k, v in items.items()
    ):
        raise ValueError("duplicate_style_label")
    saved_id = edit.id or "custom_" + uuid4().hex[:12]
    items[saved_id] = edit.model_dump(include=set(Style.model_fields))
    book["revision"] += 1
    if edit.revision == 1:
        db.add(AppSetting(key=key, value=book))
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            return None
    else:
        result = db.execute(
            update(AppSetting)
            .where(
                AppSetting.key == key,
                AppSetting.value["revision"].as_integer() == edit.revision,
            )
            .values(value=book)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            return None
    return {**options(book), "saved_id": saved_id}


def snapshot(book, market_id, style=None):
    selected = style or book["defaults"].get(market_id)
    if not selected:
        # Candidate markets declare the initial voice. A customer's own
        # preference remains independent of product and supplier permissions.
        from app.reception_v3.markets import catalog
        selected = catalog()["markets"].get(market_id, {}).get("style", "neutral")
    if selected not in book["styles"]:
        raise ValueError("style_not_found")
    return {"revision": book["revision"], "styles": book["styles"], "entry": selected}


def current(config, profile):
    saved = (profile or {}).get(KEY) or {}
    if not isinstance(saved, dict) or saved.get("style_id") not in config["styles"]:
        return {
            "style_id": config["entry"],
            "source": "neutral" if config["entry"] == "neutral" else "entry",
        }
    return saved


def view(row):
    config = row.controls.get(KEY)
    if not config or row.environment != "playground":
        return None
    style = current(config, row.memory)
    return {
        "label": config["styles"][style["style_id"]]["label"],
        "source": style["source"],
        "revision": config["revision"],
        "quote": style.get("quote", ""),
        "personal_quote": (style.get("personal") or {}).get("quote", ""),
        "locale": (row.memory or {}).get("reply_locale")
        or row.controls.get("preview_locale"),
    }


def task(config, choice):
    return {**choice, **config["styles"][choice["style_id"]]}


def tool(config):
    return {
        "type": "function",
        "function": {
            "name": TOOL,
            "description": "答复前需要查阅新风格的具体用词或语气时，按 expression 的规则引用本人原话调取。"
            "已成功调取的要求不用在 expression 里重复提交。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "style_id": {
                        "type": "string",
                        "enum": list(config["styles"]),
                        "description": json.dumps(
                            {
                                key: item["label"]
                                for key, item in config["styles"].items()
                            },
                            ensure_ascii=False,
                        ),
                    },
                    "source": {
                        "type": "string",
                        "enum": list(SOURCES),
                    },
                    "place": {
                        "type": "string", "maxLength": 80,
                        "description": "customer 或 preference 必须从 quote 摘出本人城市、地区或地域形容词原文。无地名时留空，不提交地区变更。其余来源留空。"
                    },
                    "message_id": {"type": "string"},
                    "quote": {"type": "string", "maxLength": 160},
                },
                "required": ["style_id", "source", "message_id", "quote", "place"],
            },
        },
    }


def expression_schema(config):
    return {
        "type": "array",
        "maxItems": 2,
        "items": tool(config)["function"]["parameters"],
        "description": (
            "本轮新增的地区和个人要求各至多一项。message_id 取 buffered_questions 的 source_message_id，"
            "quote 引用能体现本人意思的连续原话。customer=本人常居地，preference=指定地区风格，"
            "两者并存只取 preference，已指定的风格优先于常居地。neutral=明确撤销地区要求。personal=语气、称呼等，"
            "clear_personal=撤销个人要求，两者沿用当前 style_id。只换语言或无新增填 []。"
        ),
    }


def dimension(source):
    return "personal" if source in ("personal", "clear_personal") else "regional"


def can_apply(applied, source):
    prior = applied.get(dimension(source))
    # One explicit regional preference outranks a residence even in the
    # same customer message. Neither permits rewriting that preference again.
    return prior is None or (prior == "customer" and source == "preference")


def validate(context, args, last=None):
    """Validate the reference, not the meaning. The main advisor interprets the customer."""
    config = context.get("skills", {}).get(KEY)
    if not config or context.get("event") != "customer_message":
        raise ValueError("communication_change_not_available")
    fields = {"style_id", "source", "message_id", "quote"}
    if (
        not isinstance(args, dict)
        or set(args) - {"place"} != fields
        or not all(isinstance(v, str) for v in args.values())
        or args["style_id"] not in config["styles"]
        or args["source"] not in SOURCES
        or not args["quote"].strip()
        or len(args["quote"]) > 160
        or len(args.get("place", "")) > 80
    ):
        raise ValueError("invalid_communication_choice")
    if args["source"] in ("customer", "preference"):
        place = args.get("place", "").strip()
        if not place or place not in args["quote"] or args["style_id"] == "neutral":
            raise ValueError("regional_style_requires_place_in_customer_quote")
    from app.reception_v3.consultation import source

    messages = context.get("messages") or []
    key = args["message_id"]
    msg = source(messages, key, "incoming")
    pending = {m.get("id") for m in context.get("buffered_questions", [])}
    if (
        not msg
        or key not in pending
        or key in context.get("product_title_message_ids", [])
        or args["quote"] not in (msg.get("content") or "")
    ):
        raise ValueError("communication_requires_current_customer_words")
    previous = last or current(config, context.get("profile"))
    if previous.get("source") == "preference" and args["source"] == "customer":
        raise ValueError("explicit_preference_has_priority")
    positions = {m.get("id"): i for i, m in enumerate(messages)}
    personal = dimension(args["source"]) == "personal"
    prior = previous.get("personal", {}) if personal else previous
    if positions.get(prior.get("message_id"), -1) > positions[key]:
        raise ValueError("stale_communication_choice")
    if personal:
        # Retain the last cancellation ID for ordering, but never reuse its text.
        evidence = {"message_id": key}
        if args["source"] == "personal":
            evidence["quote"] = args["quote"]
        return {**previous, "personal": evidence}
    choice = dict(args)
    if args["source"] == "neutral":
        choice["style_id"] = "neutral"
    if "personal" in previous:
        choice["personal"] = previous["personal"]
    return choice


def observations(context, items, *, last=None, applied=None):
    """Merge evidence atomically across pre-reading, live tools and the accepted reply."""
    if not isinstance(items, list) or len(items) > 2:
        return None
    active = last
    seen = dict(applied or {})
    for args in items:
        try:
            active = validate(context, args, active)
        except ValueError:
            return None
        part = dimension(args["source"])
        if not can_apply(seen, args["source"]):
            return None
        seen[part] = args["source"]
    if applied is not None:
        applied.update(seen)
    return active or current(context["skills"][KEY], context.get("profile"))


def from_run(run):
    """Replay only the customer evidence used by this generation."""
    context = run.input_snapshot
    if not context.get("skills", {}).get(KEY):
        return None
    latest = None
    applied = {}
    for log in (run.trace or {}).get("logs", []):
        if log.get("node") not in ("route_understanding", "reception_v3") or log.get("status") != "completed":
            continue
        if log["node"] == "reception_v3":
            for call in log.get("tool_calls", []):
                if call.get("name") == TOOL and not call.get("error"):
                    args = json.loads(call["arguments"])
                    latest = observations(context, [args], last=latest, applied=applied) or latest
        if log.get("expression"):
            latest = observations(context, log["expression"], last=latest, applied=applied) or latest
    return latest
