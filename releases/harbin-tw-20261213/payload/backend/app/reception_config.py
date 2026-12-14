"""Single configuration contract consumed by V3 and its delivery scheduler."""
from copy import deepcopy
from typing import Literal
from pydantic import BaseModel,Field,model_validator
from app.operations import save_setting,setting_value
from app.route_packages import ROUTE_PACKAGES
from app.opening_messages import OpeningItem,delivery_items,opening_media_info
from app.config import settings
SETTING_KEY="route_reception_config"
SUPPORTED_CONTACT_CHANNELS=["LINE","微信","电话","Email","WhatsApp"]
DEFAULT_TONE_GUIDANCE="像台灣旅遊顧問自然聊天，優先使用配置原話，按客戶當前問題選段。"


class ReplySettings(BaseModel):
    opening_items: list[OpeningItem] | None = Field(default=None, min_length=1, max_length=10)
    opening_messages: list[str] | None = Field(default=None, min_length=1, max_length=10)
    opening_interval_seconds: int = Field(default=2, ge=1, le=30)
    opening_message: str = Field(default="您好～這裡是 China2Go 國旅環球，您想先了解哪一條行程呢？", min_length=1, max_length=200)
    goal: str = Field(default="先回答客户，再自然取得一种有效联系方式", min_length=1, max_length=160)
    tone: Literal["friendly_professional", "concise", "warm"] = "friendly_professional"
    tone_guidance: str = Field(default=DEFAULT_TONE_GUIDANCE, max_length=1200)
    opening_character_limit: int = Field(default=200, ge=80, le=200)
    custom_guidance: str = Field(default="", max_length=40000)

    @model_validator(mode="before")
    @classmethod
    def typed_opening_owns_legacy_fields(cls, value):
        if isinstance(value, dict) and value.get("opening_items") is not None:
            value = dict(value)
            value.pop("opening_message", None)
            value.pop("opening_messages", None)
        return value

    @model_validator(mode="after")
    def validate_opening(self):
        self.opening_message = self.opening_message.strip()
        if self.opening_items is not None:
            if len({item.key for item in self.opening_items}) != len(self.opening_items):
                raise ValueError("opening_message_key_duplicate")
            if any(len(item.content) > self.opening_character_limit for item in self.opening_items):
                raise ValueError("opening_message_exceeds_reply_limit")
            items = delivery_items([item.model_dump() for item in self.opening_items], [])
            # The authored list is the entire delivery list; no generated tail.
            self.opening_items = [OpeningItem.model_validate(item) for item in items]
            self.opening_messages = [item["content"] for item in items if item["content"]]
            self.opening_message = self.opening_messages[0] if self.opening_messages else ''
            return self
        messages = self.opening_messages if self.opening_messages is not None else [self.opening_message]
        messages = [item.strip() for item in messages]
        if any(not item or len(item) > self.opening_character_limit for item in messages):
            raise ValueError("opening_message_exceeds_reply_limit")
        self.opening_messages = messages
        self.opening_message = messages[0]
        return self


class LeadSettings(BaseModel):
    enabled: bool = True
    next_day_invitation_enabled: bool = False
    post_quote_invitation_minutes: int = Field(default=0, ge=0, le=1440)
    consultation_turn_threshold: int = Field(default=3, ge=1, le=20)
    after_contact: Literal['handoff', 'assist_until_advisor'] = 'handoff'
    customer_initiated_channels: list[Literal['LINE', '微信', '电话', 'Email', 'WhatsApp']] = Field(default_factory=lambda: ['Email'])
    channels: list[Literal["LINE", "微信", "电话", "Email", "WhatsApp"]] = Field(
        default_factory=lambda: list(SUPPORTED_CONTACT_CHANNELS), min_length=1, max_length=5
    )
    require_supported_route: bool = True
    require_party_size: bool = False
    require_departure_window: bool = False


class RoutingSettings(BaseModel):
    live_inbox_ids: list[int] | None = Field(default=None, max_length=100)
    manual_inbox_ids: list[int] = Field(default_factory=list, max_length=100)
    enabled_route_variants: list[str] = Field(default_factory=lambda: list(ROUTE_PACKAGES), min_length=1)
    allow_route_switch: bool = True
    preserve_profile_on_switch: bool = True
    outside_catalog_action: Literal["recommend_supported_routes", "explain_boundary_only", "consult_advisor"] = "consult_advisor"

    @model_validator(mode="after")
    def supported_routes_only(self):
        if any(type(value) is not int or value <= 0 for value in self.manual_inbox_ids):
            raise ValueError('invalid_manual_inbox_ids')
        self.manual_inbox_ids = list(dict.fromkeys(self.manual_inbox_ids))
        if self.live_inbox_ids is not None:
            if any(type(value) is not int or value <= 0 for value in self.live_inbox_ids):
                raise ValueError('invalid_live_inbox_ids')
            self.live_inbox_ids = list(dict.fromkeys(self.live_inbox_ids))
        unknown = set(self.enabled_route_variants) - set(ROUTE_PACKAGES)
        if unknown:
            # API config validation can run before the first worker compile after hot install.
            from app.route_packages import ensure_route_packages_current
            ensure_route_packages_current()
            unknown = set(self.enabled_route_variants) - set(ROUTE_PACKAGES)
        if unknown:
            raise ValueError(f"unsupported_route_variants:{','.join(sorted(unknown))}")
        self.enabled_route_variants = list(dict.fromkeys(self.enabled_route_variants))
        return self


class HandoffSettings(BaseModel):
    large_group_enabled: bool = True
    large_group_minimum: int = Field(default=8, ge=2, le=100)


class CommonScript(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=100)
    scenario: str = Field(min_length=1, max_length=1000)
    text: str = Field(min_length=1, max_length=10000)
    enabled: bool = True



class IntakeSettings(BaseModel):
    enabled: bool = True
    question: str = Field(default="您好，請問預計幾位想來旅遊？\n（幫我回答一下大概人數，才能快速幫助您匹配適合的方案跟團型）", min_length=1, max_length=500)
    options: list[str] = Field(default_factory=lambda: ['自己一位', '2～3位', '4～6位', '7～10位', '10位以上'], min_length=1, max_length=10)
    wait_seconds: int = Field(default=90, ge=1, le=300)

    @model_validator(mode="after")
    def valid(self):
        if any(not option.strip() or len(option)>20 for option in self.options) or len(set(self.options)) != len(self.options):
            raise ValueError('intake_options_invalid')
        return self


class MaterialRule(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=100)
    enabled: bool = True
    purpose: Literal['reply', 'followup', 'both'] = 'reply'
    route_variants: list[str] = Field(min_length=1, max_length=100)
    any_labels: list[str] = Field(default_factory=list, max_length=30)
    scenario: str = Field(min_length=1, max_length=1000)
    approved_text: str = Field(min_length=1, max_length=4000)
    asset_keys: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode='after')
    def normalize(self):
        for field in ('route_variants', 'any_labels', 'asset_keys'):
            setattr(self, field, list(dict.fromkeys(x.strip() for x in getattr(self, field) if x.strip())))
        if not self.route_variants or any(not getattr(self, f).strip() for f in ('id', 'name', 'scenario', 'approved_text')):
            raise ValueError('material_rule_incomplete')
        return self


class UndecidedFollowupSettings(BaseModel):
    enabled: bool = False
    entry_only_max: int = Field(default=1, ge=1, le=3)
    needs_known_max: int = Field(default=3, ge=1, le=7)


class SilenceSettings(BaseModel):
    undecided_followup: UndecidedFollowupSettings = Field(default_factory=UndecidedFollowupSettings)
    material_selection: Literal['route_catalog', 'configured_rules'] = 'route_catalog'
    advisor_reply_followup_enabled: bool = False
    enabled: bool = True
    live_enabled: bool = False
    intervals_minutes: list[int] = Field(default_factory=lambda:[360],min_length=1,max_length=20)
    initial_checkpoints_minutes: list[int] | None = Field(default=None, min_length=3, max_length=5)
    recurring_interval_minutes: int = Field(default=180, ge=60, le=1380)
    daily_at: str | None = None
    active_start: str = "09:00"
    active_end: str = "21:00"
    max_proactive_messages_per_day: int = Field(default=6,ge=1,le=20)

    @model_validator(mode="after")
    def valid(self):
        from datetime import time
        time.fromisoformat(self.active_start);time.fromisoformat(self.active_end)
        if self.daily_at is not None:
            clock = time.fromisoformat(self.daily_at)
            if len(self.daily_at) != 5 or clock.tzinfo or self.initial_checkpoints_minutes is not None:
                raise ValueError('daily_followup_requires_HH_MM_and_no_initial_checkpoints')
            start, end = self.active_start, self.active_end
            if not (start <= self.daily_at < end if start < end else self.daily_at >= start or self.daily_at < end):
                raise ValueError('daily_followup_must_be_in_active_hours')
            if self.max_proactive_messages_per_day != 1:
                raise ValueError('daily_followup_limit_must_be_one')
        if any(x<1 or x>7*24*60 for x in self.intervals_minutes):
            raise ValueError("silence_interval_out_of_range")
        if sum(self.intervals_minutes)>7*24*60:
            raise ValueError('silence_window_exceeds_seven_days')
        points = self.initial_checkpoints_minutes
        if points is not None and (points != sorted(set(points)) or points[0] < 1 or points[-1] != 60):
            raise ValueError('first_hour_checkpoints_must_increase_and_end_at_60')
        return self

class ReceptionConfiguration(BaseModel):
    schema_version: int = 7
    reply: ReplySettings = Field(default_factory=ReplySettings)
    intake: IntakeSettings = Field(default_factory=IntakeSettings)
    lead_capture: LeadSettings = Field(default_factory=LeadSettings)
    routing: RoutingSettings = Field(default_factory=RoutingSettings)
    handoff: HandoffSettings = Field(default_factory=HandoffSettings)
    silence: SilenceSettings = Field(default_factory=SilenceSettings)
    common_scripts: list[CommonScript] = Field(default_factory=list,max_length=100)
    material_rules: list[MaterialRule] = Field(default_factory=list, max_length=100)

    @model_validator(mode='after')
    def unique_material_rules(self):
        keys = [rule.id for rule in self.material_rules]
        if len(keys) != len(set(keys)):
            raise ValueError('duplicate_material_rule_ids')
        return self

def default_reception_configuration():
    return ReceptionConfiguration().model_dump()

def get_reception_configuration(db):
    value=deepcopy(setting_value(db,SETTING_KEY,default_reception_configuration()))
    # One-time stored-data compatibility; no legacy engine or execution path.
    if value.get('schema_version',0)<7:
        silence=value.setdefault('silence',{})
        if silence.get('v2_intervals_minutes'):
            silence['intervals_minutes']=silence.pop('v2_intervals_minutes')
        if silence.get('live_enabled') is None:
            silence['live_enabled']=settings.live_sop_enabled
    value['schema_version']=7
    return ReceptionConfiguration.model_validate(value).model_dump()

def put_reception_configuration(db,payload):
    value=payload.model_dump()
    from app.models import Tenant
    from sqlalchemy import select
    tenant=db.scalar(select(Tenant).order_by(Tenant.id))
    for item in value['reply'].get('opening_items') or []:
        if item['content_type']!='text':
            info=opening_media_info(db,item,tenant.id if tenant else None)
            item['media_hash']=info['media_hash']
    save_setting(db,SETTING_KEY,value)
    return value

def live_silence_enabled(db):
    value=get_reception_configuration(db)['silence']
    return value['enabled'] and value['live_enabled']
