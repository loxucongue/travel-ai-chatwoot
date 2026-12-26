"""IG withdrawal invariants for queued plans and legacy mirrors. No external I/O."""

from test_ig_recall import setup  # noqa: F401 - pytest fixture
from test_ig_recall import (
    seed,
    mirror,
    payload,
    MID,
    REMOTE,
    live,
    service,
    webhook_recovery,
    SimpleNamespace,
    AutomationRun,
    select,
    MessageEvent,
    Notification,
)
from unittest.mock import Mock


def draft_for_first(s, content="您剛剛提供的 LINE abc_99999 已收到～"):
    seed(s)
    r = AutomationRun(
        session_id=1,
        generation=s.row.generation,
        module="reply",
        status="completed",
        idempotency_key="merged",
        input_snapshot={"profile": {}, "buffered_questions": s.row.messages},
    )
    s.db.add(r)
    s.db.flush()
    v = service.state(s.row)
    v.update(buffered_questions=[], pending_event=None)
    service.append_plan(s.row, v, [{"content": content, "content_type": "text"}], "reply", 1, r.id)
    service.save(s.row, v)
    s.db.commit()
    return r


def deliver(s, monkeypatch):
    from app import conversation_labels, outgoing_identity

    monkeypatch.setattr(live, "permitted", lambda *a, **k: True)
    monkeypatch.setattr(conversation_labels, "sync_ready", lambda *a: True)
    monkeypatch.setattr(outgoing_identity, "pending", lambda *a: False)
    client = Mock()
    client.get_messages.return_value = [
        payload(),
        payload(mid=MID + 1, content="八月價格？", content_attributes={}),
    ]
    client.get_conversation.return_value = REMOTE
    client.get_conversation_labels.return_value = ["ai"]
    client.create_text_message.return_value = {"id": MID + 10}
    monkeypatch.setattr(live, "client_for", lambda *_: client)
    monkeypatch.setattr(webhook_recovery, "MARKER", SimpleNamespace(exists=lambda: True))
    live.deliver_one(s.db, s.row)
    return client.create_text_message


def test_active_draft_followed_by_separate_question(setup, monkeypatch):
    s = setup
    draft_for_first(s)
    seed(s, "八月價格？", mid=MID + 1)
    generation = s.row.generation
    mirror(s)
    assert s.row.messages[0]["direction"] == "withdrawn"
    stale = s.row.messages[1]["status"]
    assert service.state(s.row)["buffered_questions"] == [f"cw-{MID + 1}"]
    sent = deliver(s, monkeypatch)
    assert stale == "cancelled" and s.row.generation > generation
    assert not sent.called


def test_remote_deleted_before_callback_second_received(setup, monkeypatch):
    s = setup
    draft_for_first(s)
    seed(s, "八月價格？", mid=MID + 1)
    sent = deliver(s, monkeypatch)
    assert not sent.called


def test_withdraw_sibling_during_third_message(setup):
    s = setup
    seed(s)
    seed(s, "八月費用？", mid=MID + 1)
    run = AutomationRun(
        session_id=1,
        generation=s.row.generation,
        module="reply",
        idempotency_key="r",
        input_snapshot={"profile": {}, "buffered_questions": s.row.messages},
    )
    s.db.add(run)
    s.db.flush()
    v = service.state(s.row)
    v.update(buffered_questions=[], pending_event=None)
    service.append_plan(
        s.row, v, [dict(content="您的LINE abc_99999 收到了", content_type="text")], "reply", 1, run.id
    )
    service.save(s.row, v)
    seed(s, "還有機票嗎", mid=MID + 2)
    mirror(s, mid=MID)
    v = service.state(s.row)
    assert s.row.messages[2]["status"] == "cancelled"
    assert v["buffered_questions"] == [f"cw-{MID + 1}", f"cw-{MID + 2}"]


def test_in_flight_generation_superseded(setup):
    s = setup
    seed(s)
    v = service.state(s.row)
    v.update(buffered_questions=[], pending_event=None)
    service.save(s.row, v)
    seed(s, "八月價格？", mid=MID + 1)
    generation = s.row.generation
    s.db.add(
        AutomationRun(
            session_id=1,
            generation=s.row.generation,
            module="reply",
            status="processing",
            idempotency_key="active",
            input_snapshot={"messages": s.row.messages, "buffered_questions": [s.row.messages[-1]]},
        )
    )
    s.db.commit()
    mirror(s)
    assert s.row.generation > generation


def test_second_withdraw_cannot_restore_deleted_contact(setup):
    s = setup
    seed(s)
    v = service.state(s.row)
    v.update(buffered_questions=[], pending_event=None)
    service.save(s.row, v)
    s.row.memory = {
        "party_size": 2,
        "contact_value": "abc_99999",
        "contact_status": "captured",
        "contact_channel": "LINE",
    }
    seed(s, "八月價格？", mid=MID + 1)
    r = AutomationRun(
        session_id=1,
        generation=s.row.generation,
        module="reply",
        status="completed",
        idempotency_key="second",
        input_snapshot={"profile": s.row.memory, "buffered_questions": [s.row.messages[-1]]},
    )
    s.db.add(r)
    s.db.flush()
    v = service.state(s.row)
    v.update(buffered_questions=[], pending_event=None)
    service.append_plan(s.row, v, [{"content": "8月", "content_type": "text"}], "reply", 1, r.id)
    service.save(s.row, v)
    s.db.commit()
    mirror(s, mid=MID)
    assert "contact_value" not in s.row.memory
    mirror(s, mid=MID + 1)
    assert "contact_value" not in s.row.memory


def test_overlapping_reply_plans_retain_previous_fare(setup):
    s = setup
    draft_for_first(s, "每人 CNY 9,480")
    seed(s, "機票呢", mid=MID + 1)
    r = AutomationRun(
        session_id=1,
        generation=s.row.generation,
        module="reply",
        status="completed",
        idempotency_key="second",
        input_snapshot={"profile": {}, "buffered_questions": [s.row.messages[-1]]},
    )
    s.db.add(r)
    s.db.flush()
    v = service.state(s.row)
    v.update(buffered_questions=[], pending_event=None)
    service.append_plan(s.row, v, [{"content": "機票另計", "content_type": "text"}], "reply", 1, r.id)
    service.save(s.row, v)
    s.db.commit()
    mirror(s, mid=MID + 1)
    v = service.state(s.row)
    a, b = [m for m in s.row.messages if m["direction"] == "outgoing"]
    assert a["status"] == "draft" and b["status"] == "cancelled"
    assert v["delivery_plan_id"] == a["plan_id"] and v["delivery_due_at"]


def test_memory_clears_withdrawn_evidence(setup):
    s = setup
    seed(s, "2位六月，LINE abc_99999")
    v = service.state(s.row)
    v.update(buffered_questions=[], pending_event=None)
    service.save(s.row, v)
    ev = {"message_id": f"cw-{MID}", "quote": "2位六月，LINE abc_99999"}
    s.row.memory = {
        "party_size": 2,
        "contact_value": "abc_99999",
        "contact_status": "captured",
        "_party_evidence": {"kind": "actual", **ev},
        "_route_dialogue": {"evidence": [ev]},
        "_consultation_needs": {"party": dict(topic="party", **ev)},
    }
    seed(s, "八月價格？", mid=MID + 1)
    mirror(s, mid=MID)
    assert "abc_99999" not in str(s.row.memory)


def test_preflight_resets_customer_time_and_mirror(setup, monkeypatch):
    s = setup
    draft_for_first(s)
    monkeypatch.setattr(webhook_recovery, "MARKER", SimpleNamespace(exists=lambda: True))
    client = SimpleNamespace(get_messages=lambda _: [payload()])
    assert not webhook_recovery.before_send(s.db, client, s.conversation, s.row)
    m = s.db.scalar(select(MessageEvent))
    assert not m.content and m.content_attributes.get("deleted")
    assert not s.conversation.last_customer_message_at


def test_legacy_recall_keeps_new_timers(setup):
    s = setup
    old = seed(s)
    v = service.state(s.row)
    v.update(buffered_questions=[], pending_event=None)
    service.save(s.row, v)
    seed(s, "八月價格？", mid=MID + 1)
    v = service.state(s.row)
    v.update(
        buffered_questions=[],
        pending_event=None,
        interaction_round=f"cw-{MID + 1}",
        interaction_policy={"enabled": True, "minutes": 15, "revision": 1},
        next_check_minutes=60,
    )
    service.append_plan(
        s.row,
        v,
        [{"content": "每人 CNY 9,480", "content_type": "text", "post_quote_minutes": 5}],
        "reply",
        1,
    )
    service.save(s.row, v)
    service.complete_delivery(s.row, s.row.messages[-1]["id"], "submitted")
    prior = service.state(s.row)
    assert prior["interaction_pending"]["round_id"] == f"cw-{MID + 1}"
    old.content_attributes = {"deleted": True}
    old.content = "This message was deleted"
    s.db.commit()
    assert live.reconcile_ig_recalls(s.db, s.conversation, s.row)
    after = service.state(s.row)
    assert after.get("post_quote_pending") == prior["post_quote_pending"]
    assert after.get("interaction_pending") == prior["interaction_pending"]


def test_independent_handoff_preserved(setup):
    s = setup
    seed(s, "六位")
    v = service.state(s.row)
    v.update(buffered_questions=[], pending_event=None, handoff_after_plan={"reason": "large_party"})
    service.append_plan(
        s.row, v, [{"content": "六位可以安排包團", "content_type": "text"}], "large_party", 1
    )
    service.save(s.row, v)
    seed(s, "！", mid=MID + 1)
    mirror(s, mid=MID + 1)
    before = service.state(s.row)
    service.complete_delivery(s.row, s.row.messages[1]["id"], "submitted")
    after = service.state(s.row)
    assert (
        before["delivery_kind"] == "large_party" and before["handoff_after_plan"]["reason"] == "large_party"
    )
    assert after.get("pending_event") == "handoff_after_delivery"


def test_recall_before_fresh_update(setup):
    s = setup
    mirror(s, event="message_created")
    mirror(s)
    assert len(s.db.scalars(select(Notification)).all()) == 1
