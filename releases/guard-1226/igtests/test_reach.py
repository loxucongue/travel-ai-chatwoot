"""State transitions via real worker entry points; no external services."""

from copy import deepcopy
from pathlib import Path
import os
from unittest.mock import Mock
from types import SimpleNamespace
import json
import pytest

from test_ig_recall import setup  # noqa: F401 - pytest fixture
from test_ig_recall import (
    mirror,
    payload,
    MID,
    REMOTE,
    live,
    service,
    webhook_recovery,
    AutomationRun,
    select,
    MessageEvent,
    Notification,
    AppSetting,
    settings,
)
from app.reception_v3.runtime import Decision
from app.business_label_models import BusinessLabelState  # noqa: F401 - register models for isolated metadata

default_fixture = Path(__file__).resolve().parents[3] / "tmp/advisor-1226/harness/real.json"
real = json.loads(Path(os.getenv("GUARD_IG_FIXTURE", default_fixture)).read_bytes())


def prepare(s, mp):
    mp.setattr(settings, "live_sop_conversation_ids", str(REMOTE["id"]))
    s.conversation.labels = ["ai"]
    s.db.add(AppSetting(key="global_message_sending", value={"enabled": True}))
    s.db.commit()
    assert live.permitted(s.db, s.conversation)
    mp.setattr(service, "compile_skills", lambda _: deepcopy(real["skills"]))
    mp.setattr(service, "candidate_materials", lambda *_: [])
    mp.setattr(service, "active_web_facts", lambda *a, **k: ([], "offline"))
    mp.setattr(webhook_recovery, "MARKER", SimpleNamespace(exists=lambda: False))
    client = Mock()
    client.get_conversation.return_value = REMOTE
    client.get_conversation_labels.return_value = ["ai"]
    client.create_text_message.side_effect = [{"id": MID + n} for n in range(20, 50)]
    mp.setattr(live, "client_for", lambda *_: client)
    return client


def incoming(s, i, text):
    mirror(s, mid=MID + i, event="message_created", content=text, content_attributes={})
    assert f"cw-{MID + i}" in service.state(s.row)["buffered_questions"]


def run(s, mp, parts, *, before=None, **kw):
    def model(ctx):
        if before:
            before(ctx)
        d = Decision(messages=[dict(text=t) for t in parts], **kw).model_dump()
        return d, [], "offline"

    mp.setattr(service, "run_agent", model)
    with s.factory() as db:
        service.tick(db, session_id=1, advance_clock=False, environment="live")
    s.db.expire_all()
    last = s.db.scalar(select(AutomationRun).order_by(AutomationRun.id.desc()))
    return last


@pytest.mark.parametrize("guard", ["direct", "remote"])
def test_late_withdraw_older_draft(setup, monkeypatch, guard):
    s = setup
    c = prepare(s, monkeypatch)
    incoming(s, 0, "我們希望住在拉薩，只有兩位")
    incoming(s, 1, "有茶館嗎？")
    assert run(s, monkeypatch, ["您們兩位可以住拉薩～", "也可以去喝茶。"]).status == "completed"
    incoming(s, 2, "布達拉宮呢？")
    if guard == "direct":
        mirror(s, mid=MID)
    else:
        c.get_messages.return_value = [
            payload(),
            payload(mid=MID + 1, content_attributes={}),
            payload(mid=MID + 2, content_attributes={}),
        ]
        monkeypatch.setattr(webhook_recovery, "MARKER", SimpleNamespace(exists=lambda: True))
    live.deliver_one(s.db, s.row)
    assert not c.create_text_message.called
    assert service.state(s.row)["buffered_questions"] == [f"cw-{MID + 1}", f"cw-{MID + 2}"]
    assert run(s, monkeypatch, ["茶館和布達拉宮都可以安排。"]).status == "completed"
    live.deliver_one(s.db, s.row)
    assert c.create_text_message.call_count == 1
    assert "兩位" not in c.create_text_message.call_args.args[-1]


def test_running_model(setup, monkeypatch):
    s = setup
    c = prepare(s, monkeypatch)
    incoming(s, 0, "我們只有兩位")
    assert run(s, monkeypatch, ["您喜歡哪裡？"]).status == "completed"
    live.deliver_one(s.db, s.row)
    incoming(s, 1, "布達拉宮")

    def recall(ctx):
        assert any("只有兩位" in m.get("content", "") for m in ctx["messages"])
        s.db.expire_all()
        mirror(s, mid=MID)

    last = run(s, monkeypatch, ["您剛提到的兩位都可以參觀布達拉宮。"], before=recall)
    live.deliver_one(s.db, s.row)
    assert last.status == "cancelled"
    assert s.row.due_at and service.state(s.row)["pending_event"] == "customer_message"
    assert c.create_text_message.call_count == 1


def test_regular_reply_overlap(setup, monkeypatch):
    s = setup
    c = prepare(s, monkeypatch)
    incoming(s, 0, "八天團費？")
    assert run(s, monkeypatch, ["每人 CNY 9,480"]).status == "completed"
    incoming(s, 1, "機票？")
    assert run(s, monkeypatch, ["機票另計。"]).status == "completed"
    mirror(s, mid=MID + 1)
    live.deliver_one(s.db, s.row)
    assert c.create_text_message.call_count == 1
    assert "9,480" in str(c.create_text_message.call_args)


def test_real_company_inquiry(setup, monkeypatch):
    s = setup
    c = prepare(s, monkeypatch)
    incoming(s, 0, "你們在台灣有辦公室嗎？")
    assert run(s, monkeypatch, [], company_inquiry="office", action="wait").status == "completed"
    orig = service.state(s.row)["company_handoff_pending"]
    incoming(s, 1, "👏")
    mirror(s, mid=MID + 1)
    live.deliver_one(s.db, s.row)
    v = service.state(s.row)
    assert orig and c.create_text_message.called
    assert v.get("pending_event") == "company_handoff_after_delivery"


def test_retracted_text_removed_from_next_model_context(setup, monkeypatch):
    s = setup
    prepare(s, monkeypatch)
    text = "我們兩位，想住拉薩"
    ev = {"message_id": f"cw-{MID}", "quote": text}
    incoming(s, 0, text)
    assert (
        run(
            s,
            monkeypatch,
            ["您是哪個月出發呢？"],
            profile={"party_size": 2},
            party_evidence={"kind": "actual", **ev},
            need_evidence=[{"topic": "party", "status": "known", **ev}],
        ).status
        == "completed"
    )
    live.deliver_one(s.db, s.row)
    incoming(s, 1, "八月費用呢？")
    mirror(s, mid=MID)
    seen = []
    assert (
        run(
            s, monkeypatch, ["費用請稍等～"], before=lambda ctx: seen.append(deepcopy(ctx["profile"]))
        ).status
        == "completed"
    )
    assert text not in str(seen)
    assert not seen[0].get("party_size") and "_party_evidence" not in seen[0]


def test_no_restored_contact_after_second_withdrawal(setup, monkeypatch):
    s = setup
    prepare(s, monkeypatch)
    incoming(s, 0, "我的 LINE 是 abc_99999")
    assert (
        run(
            s,
            monkeypatch,
            ["好的，已收到。"],
            notify_contact=True,
            interrupt=True,
            handoff_type="contact",
            handoff_reason="客人提供了 LINE 請顧問後續接洽",
            profile={"contact_value": "abc_99999", "contact_channel": "LINE", "contact_status": "captured"},
        ).status
        == "completed"
    )
    assert service.state(s.row)["lead_assist"]
    live.deliver_one(s.db, s.row)
    incoming(s, 1, "布達拉宮")
    assert run(s, monkeypatch, ["行程會去布達拉宮喔～"]).status == "completed"
    mirror(s, mid=MID)
    assert "contact_value" not in s.row.memory
    mirror(s, mid=MID + 1)
    assert "contact_value" not in s.row.memory


def test_recovery_preflight_no_callback(setup, monkeypatch):
    s = setup
    c = prepare(s, monkeypatch)
    incoming(s, 0, "我們只有兩位")
    assert run(s, monkeypatch, ["您們兩位想去的月份？"]).status == "completed"
    c.get_messages.return_value = [payload()]
    monkeypatch.setattr(webhook_recovery, "MARKER", SimpleNamespace(exists=lambda: True))
    live.deliver_one(s.db, s.row)
    assert not c.create_text_message.called
    m = s.db.scalar(select(MessageEvent))
    assert not m.content and not s.conversation.last_customer_message_at


def test_legacy_tombstone_after_distinct_turn(setup, monkeypatch):
    s = setup
    prepare(s, monkeypatch)
    incoming(s, 0, "請問住宿？")
    assert run(s, monkeypatch, ["兩人一間。"]).status == "completed"
    live.deliver_one(s.db, s.row)
    incoming(s, 1, "八月團費？")

    def model(ctx):
        return (
            Decision(messages=[dict(text="八月每人 CNY 9,480", is_trip_quote=True)]).model_dump(),
            [],
            "offline",
        )

    monkeypatch.setattr(service, "run_agent", model)
    with s.factory() as db:
        service.tick(db, session_id=1, advance_clock=False, environment="live")
    s.db.expire_all()
    live.deliver_one(s.db, s.row)
    v = service.state(s.row)
    assert v["interaction_pending"]["round_id"] == f"cw-{MID + 1}"
    assert v["post_quote_pending"]
    a = s.db.scalar(select(MessageEvent).where(MessageEvent.chatwoot_message_id == MID))
    a.content_attributes = {"deleted": True}
    s.db.commit()
    assert live.reconcile_ig_recalls(s.db, s.conversation, s.row)
    for key in ("interaction_pending", "next_check_at", "post_quote_pending"):
        assert service.state(s.row)[key] == v[key]


def test_late_withdraw_after_model_already_used_previous_turn(setup, monkeypatch):
    s = setup
    client = prepare(s, monkeypatch)
    incoming(s, 0, "我們只有兩位")
    assert run(s, monkeypatch, ["您想去哪裡？"]).status == "completed"
    live.deliver_one(s.db, s.row)
    incoming(s, 1, "布達拉宮")
    assert run(s, monkeypatch, ["您們兩位可以參觀。"]).status == "completed"
    mirror(s, mid=MID)
    live.deliver_one(s.db, s.row)
    assert client.create_text_message.call_count == 1
    assert service.state(s.row)["buffered_questions"] == [f"cw-{MID + 1}"]
    assert s.row.due_at


@pytest.mark.parametrize(
    "overrides",
    [
        {"conversation_id": 42},
        {"account_id": 42},
        {"inbox_id": 42},
        {"conversation": dict(REMOTE, channel="Channel::FacebookPage")},
        {"content_attributes": {"deleted": True, "external_echo": True}},
        {"private": True},
    ],
)
def test_recovery_read_scoped_to_current_conversation(setup, monkeypatch, overrides):
    s = setup
    prepare(s, monkeypatch)
    incoming(s, 0, "兩位")
    assert not live.ig_block_recalled_send(s.db, s.conversation, s.row, [payload(**overrides)])
    assert s.db.scalar(select(MessageEvent)).content == "兩位"
    assert service.state(s.row)["buffered_questions"] == [f"cw-{MID}"]


def test_repeated_withdrawal_does_not_duplicate_notes_or_clear_unrelated_facts(setup):
    from test_ig_recall import seed

    s = setup
    seed(s, "四位")
    seed(s, "日期再確認", mid=MID + 1)
    s.row.memory = {
        "party_size": 4,
        "trip_days": 9,
        "contact_capture_declined": True,
        "_party_evidence": {"message_id": f"cw-{MID}", "quote": "四位"},
        "_consultation_needs": {
            "party": {"message_id": f"cw-{MID}", "quote": "四位"},
            "departure": {"message_id": f"cw-{MID + 1}", "quote": "日期再確認"},
        },
    }
    mirror(s, mid=MID)
    mirror(s, mid=MID, status="read")
    assert s.row.memory == {
        "trip_days": 9,
        "contact_capture_declined": True,
        "_consultation_needs": {"departure": {"message_id": f"cw-{MID + 1}", "quote": "日期再確認"}},
    }
    assert len(s.db.scalars(select(Notification)).all()) == 1


@pytest.mark.parametrize("other_question", [False, True])
def test_delayed_public_advisor_response_does_not_rearm_withdrawn_message(
    setup, monkeypatch, other_question
):
    from app.models import utcnow

    s = setup
    client = prepare(s, monkeypatch)
    incoming(s, 0, "八月天氣如何？")
    assert run(s, monkeypatch, ["八月大致溫暖。"]).status == "completed"
    live.deliver_one(s.db, s.row)
    assert client.create_text_message.call_count == 1
    if other_question:
        incoming(s, 50, "可以介紹風景嗎？")
    incoming(s, 51, "兩位")
    mirror(s, mid=MID + 51)
    advisor = MessageEvent(
        conversation_state_id=s.conversation.id,
        chatwoot_message_id=MID + 49,
        direction="outgoing",
        content="顧問補充",
        attribution="inferred_human",
        status="sent",
        private=False,
        created_at=utcnow(),
    )
    s.db.add(advisor)
    s.db.flush()
    live.record_human_reply(s.db, s.conversation, advisor)
    s.db.commit()
    s.db.expire_all()
    v = service.state(s.row)
    assert v["buffered_questions"] == ([f"cw-{MID + 50}"] if other_question else [])
    observed = []
    result = run(s, monkeypatch, ["風景很美。"], before=lambda ctx: observed.append(ctx))
    live.deliver_one(s.db, s.row)
    if other_question:
        assert v["pending_event"] == "customer_message" and result.status == "completed"
        (context,) = observed
        assert [m["content"] for m in context["buffered_questions"]] == ["可以介紹風景嗎？"]
        assert all(m["id"] != f"cw-{MID + 51}" for m in context["messages"])
        assert client.create_text_message.call_count == 2
    else:
        assert not v.get("pending_event") and not s.row.due_at
        assert not observed and client.create_text_message.call_count == 1


@pytest.mark.parametrize("other_question", [False, True])
def test_operator_return_excludes_unseen_tombstones_and_keeps_independent_questions(
    setup, monkeypatch, other_question
):
    from app.models import utcnow

    s = setup
    client = prepare(s, monkeypatch)
    if other_question:
        incoming(s, 1, "幾月可以出發？")
    # A deletion arrived before this session saw any original content.
    mirror(s, mid=MID + 2, created_at=utcnow())
    assert all(m["id"] != f"cw-{MID + 2}" for m in s.row.messages)
    live.return_by_ai_label(s.db, s.conversation)
    s.db.commit()
    s.db.expire_all()
    v = service.state(s.row)
    assert f"cw-{MID + 2}" not in v["operator_resume_history_ids"]
    assert all(m["id"] != f"cw-{MID + 2}" for m in s.row.messages)
    assert v["buffered_questions"] == ([f"cw-{MID + 1}"] if other_question else [])
    assert v["pending_event"] == ("customer_message" if other_question else None)
    assert not client.create_text_message.called
