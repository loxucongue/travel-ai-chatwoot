"""Personal, inbox-scoped rehearsal copy. Never installed as a route package."""

from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select, update

from app.models import AppSetting
from app.reception_v3.markets import LOCALES


class RouteCopy(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=60)
    intro: str = Field(min_length=1, max_length=1000)
    difference: str = Field(min_length=1, max_length=600)
    source: str = Field(min_length=1, max_length=200)


class DraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    inbox_binding_id: int = Field(gt=0)
    id: str | None = Field(default=None, pattern=r"^draft_[a-f0-9]{24}$")
    revision: int | None = Field(default=None, ge=1)
    label: str = Field(min_length=1, max_length=40)
    timezone: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_+/-]+$")
    locale: Literal["zh-Hans", "zh-Hant", "en"]
    sales_note: str = Field(min_length=1, max_length=400)
    routes: list[RouteCopy] = Field(min_length=1, max_length=8)

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value):
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("invalid_timezone") from exc
        return value

    @model_validator(mode="after")
    def valid_version(self):
        if (self.id is None) != (self.revision is None):
            raise ValueError("draft_revision_required")
        if len({route.name.casefold() for route in self.routes}) != len(self.routes):
            raise ValueError("duplicate_route")
        return self


def prefix(owner_id, inbox_id):
    return f"trial:{owner_id}:{inbox_id}:"


def list_drafts(db, owner_id, inbox_id):
    return db.scalars(
        select(AppSetting.value)
        .where(AppSetting.key.startswith(prefix(owner_id, inbox_id)))
        .order_by(AppSetting.key)
    ).all()


def get_draft(db, owner_id, inbox_id, draft_id):
    row = db.get(AppSetting, prefix(owner_id, inbox_id) + draft_id)
    return row.value if row else None


def save(db, owner_id, data):
    draft_id = data.id or "draft_" + uuid4().hex[:24]
    key = prefix(owner_id, data.inbox_binding_id) + draft_id
    value = {**data.model_dump(), "id": draft_id, "revision": (data.revision or 0) + 1}
    if data.id:
        # The version check and write must be one operation across open browser tabs.
        result = db.execute(
            update(AppSetting)
            .where(AppSetting.key == key, AppSetting.value["revision"].as_integer() == data.revision)
            .values(value=value)
            .execution_options(synchronize_session=False)
        )
        if not result.rowcount:
            return None
    else:
        db.add(AppSetting(key=key, value=value))
    return value


def preview(draft):
    names = [item["name"] for item in draft["routes"]]
    # Product keys are local to this snapshot. Never use user-entered package IDs.
    return {
        "id": draft["id"], "revision": draft["revision"], "label": draft["label"],
        "locale": draft["locale"], "timezone": draft["timezone"], "channels": [],
        "products": [f"trial_{i}" for i in range(1, len(names) + 1)],
        "names": {lang: names for lang in LOCALES},
    }


def as_catalog(draft):
    market = preview(draft)
    products = {}
    for key, route in zip(market["products"], draft["routes"], strict=True):
        products[key] = {
            "source": route["source"],
            draft["locale"]: [route["name"], route["intro"], route["difference"]],
        }
    return {
        "revision": f"{draft['id']}-v{draft['revision']}",
        "markets": {draft["id"]: {**market, "trial_note": draft["sales_note"]}},
        "products": products,
    }
