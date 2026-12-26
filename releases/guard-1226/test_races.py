"""Regression checks for channel reads and label changes. All external clients are fakes."""

from datetime import timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app import delivery_status as receipts, engagement_labels as labels, unknown_delivery
from app.models import (
    ConversationLabelAddition as Job,
    InboxBinding,
    MessageEvent,
    OutboundMessage,
    StoredMedia,
    utcnow,
)
from app.runtime_settings import dt
from conftest import safe_test_runtime, session_factory  # noqa: F401 - isolated pytest fixtures
from live_fixture import setup
from test_guard import CRM, OLD, TITLE, job_setup


def test_ambiguous_image_in_inactive_inbox_is_not_polled_or_resent(session_factory, monkeypatch):
    setup(session_factory, monkeypatch)
    monkeypatch.setattr(receipts, "SessionLocal", session_factory)
    stamp = dt(utcnow()) - timedelta(minutes=5)
    name = "d" * 64 + ".jpg"
    with session_factory() as db:
        db.add(
            StoredMedia(
                id=23,
                tenant_id=1,
                original_name="test.jpg",
                media_type="image",
                mime_type="image/jpeg",
                file_size=123,
                storage_path="files/" + name,
                created_by=1,
            )
        )
        db.add(
            OutboundMessage(
                conversation_state_id=1,
                source_type="ai",
                content="",
                content_type="image",
                media_id=23,
                idempotency_key="live-v3:123:abc",
                status="submission_unknown",
                created_at=stamp.isoformat(),
            )
        )
        db.get(InboxBinding, 1).status = "inactive"
        db.commit()

    client = Mock(spec=["get_messages", "get_conversation_labels", "close"])
    client.get_conversation_labels.return_value = ["ai"]
    client.get_messages.side_effect = [
        {
            "payload": [
                dict(
                    id=206,
                    message_type=1,
                    private=False,
                    content="",
                    status="read",
                    created_at=(stamp + timedelta(seconds=8)).isoformat(),
                    attachments=[
                        dict(
                            data_url="https://media.invalid/" + name,
                            file_size=123,
                            content_type="image/jpeg",
                        )
                    ],
                )
            ]
        },
        {"payload": []},
    ]
    readonly = Mock(return_value=client)
    for module in (receipts, unknown_delivery):
        monkeypatch.setattr(module, "ReadOnlyChatwootClient", readonly)

    assert receipts.reconcile_live_delivery({}) == 0
    readonly.assert_not_called()
    with session_factory() as db:
        (only,) = db.scalars(select(OutboundMessage)).all()
        assert only.status == "submission_unknown" and only.chatwoot_message_id is None
        db.get(InboxBinding, 1).status = "active"
        db.commit()

    assert receipts.reconcile_live_delivery({}) == 1
    readonly.assert_called_once()
    client.get_conversation_labels.assert_called_once_with(26)
    with session_factory() as db:
        (only,) = db.scalars(select(OutboundMessage)).all()
        assert only.status == "read" and only.chatwoot_message_id == 206
        assert only.content_attributes["no_resend"] is True


@pytest.mark.parametrize("name,attempts", [(OLD, 0), ("已問價", 5)])
@pytest.mark.parametrize("when", ["already_withdrawn", "missing_source", "last_get", "already_present"])
def test_withdrawn_or_missing_source_cannot_create_conversation_label(
    session_factory, monkeypatch, name, attempts, when
):
    title = TITLE if name == OLD else name
    c = CRM([title] if when == "already_present" else [])
    job_setup(session_factory, monkeypatch, c, attempts)
    with session_factory() as db:
        db.get(InboxBinding, 1).channel_type = "Channel::Instagram"
        job = db.get(Job, (1, OLD))
        job.label = name
        if when == "missing_source":
            # Dangling historic FK. Never authorize a change without its source.
            job.source_message_id = 999
        elif when != "last_get":
            db.get(MessageEvent, 1).content_attributes = {"deleted": True}
        db.commit()

    if when == "last_get":
        c.catalog = [title]
        get = c.get_conversation_labels
        calls = []

        def withdraw_before_write(cid):
            calls.append(cid)
            if len(calls) == 2:
                with session_factory() as db:
                    db.get(MessageEvent, 1).content_attributes = {"deleted": True}
                    db.commit()
            return get(cid)

        monkeypatch.setattr(c, "get_conversation_labels", withdraw_before_write)

    assert labels.process_label_addition(session_factory)
    assert c.posts == [] and c.created == []
    if when == "last_get":
        assert calls == [26, 26]
    with session_factory() as db:
        job = db.get(Job, (1, name))
        if when == "already_present":
            assert job.status == "synced" and not job.error
        else:
            assert job.status == "review" and job.error == "invalid_or_withdrawn_source"
    assert not labels.process_label_addition(session_factory)


@pytest.mark.parametrize(
    "case",
    ["valid", "deleted", "missing", "during_get", "already_present", "removed", "repair", "retired"],
)
def test_enabled_business_labels_isolate_engagement_from_destination_and_operator_edits(
    session_factory, monkeypatch, case
):
    from app import business_label_config, business_labels, chatwoot_service
    from app.business_label_models import BusinessLabelState
    from app.models import AppSetting

    setup(session_factory, monkeypatch)
    config = business_label_config.defaults()
    config["enabled"] = True
    engaged = business_label_config.ENGAGED
    legacy = business_label_config.LEGACY_ENGAGED
    existing = [legacy, "客服手動"]
    if case in ("already_present", "retired"):
        existing.append(engaged)
    c = CRM(existing)
    c.catalog = [v["label"] for v in config["categories"]] + [engaged]
    monkeypatch.setattr(chatwoot_service, "client_for", lambda *_: c)
    with session_factory() as db:
        db.add(AppSetting(key="business_labels", value=config))
        db.get(InboxBinding, 1).channel_type = "Channel::Instagram"
        if case in ("deleted", "already_present"):
            db.get(MessageEvent, 1).content_attributes = {"deleted": True}
        db.add(
            Job(
                conversation_state_id=1,
                label=engaged,
                source_message_id=999 if case == "missing" else 1,
                status={"removed": "synced", "retired": "retired"}.get(case, "pending"),
            )
        )
        db.add(
            BusinessLabelState(
                conversation_state_id=1,
                consulted=["tibet"],
                managed_labels=[engaged] if case in ("removed", "retired") else [],
                remove_labels=[legacy] if case == "repair" else [],
            )
        )
        db.commit()
    if case == "during_get":
        get = c.get_conversation_labels

        def withdraw_during_get(cid):
            if not c.posts:
                with session_factory() as db:
                    db.get(MessageEvent, 1).content_attributes = {"deleted": True}
                    db.commit()
            return get(cid)

        monkeypatch.setattr(c, "get_conversation_labels", withdraw_during_get)

    assert business_labels.process_sync(session_factory)
    expected = {"ai", "custom", "客服手動", "西藏"}
    if case != "repair":
        expected.add(legacy)
    if case in ("already_present", "valid", "repair"):
        expected.add(engaged)
    assert c.posts == [sorted(expected)] and not c.created
    with session_factory() as db:
        row = db.get(BusinessLabelState, 1)
        assert row.sync_status == "synced" and row.consulted == ["tibet"]
        assert "西藏" in row.managed_labels and "客服手動" not in row.managed_labels
        job = db.get(Job, (1, engaged))
        if case in ("deleted", "missing", "during_get"):
            assert job.status == "review" and job.error == "invalid_or_withdrawn_source"
        else:
            assert job.status == ("retired" if case == "retired" else "synced")
    assert not business_labels.process_sync(session_factory)


@pytest.mark.parametrize("case", ["fresh", "operator", "deleted", "echo", "private", "option", "same"])
def test_engagement_review_only_recovers_from_new_valid_message(session_factory, monkeypatch, case):
    from app import business_label_config, business_labels, chatwoot_service
    from app.business_label_models import BusinessLabelState
    from app.models import AppSetting, ConversationState

    setup(session_factory, monkeypatch)
    monkeypatch.setattr("app.reception_v3.skills.compile_skills", lambda _: {"routes": {}})
    config = business_label_config.defaults()
    config["enabled"] = True
    engaged = business_label_config.ENGAGED
    c = CRM()
    c.catalog = [v["label"] for v in config["categories"]] + [engaged]
    monkeypatch.setattr(chatwoot_service, "client_for", lambda *_: c)
    error = "possible_operator_removal" if case == "operator" else "invalid_or_withdrawn_source"
    with session_factory() as db:
        db.add(AppSetting(key="business_labels", value=config))
        db.get(InboxBinding, 1).channel_type = "Channel::Instagram"
        db.add(
            Job(
                conversation_state_id=1,
                label=engaged,
                source_message_id=1,
                attempts=4,
                status="review",
                error=error,
            )
        )
        old = db.get(MessageEvent, 1)
        if case != "same":
            old.content_attributes = {"deleted": True}
        db.commit()
        if case == "same":
            next_msg = old
        else:
            next_msg = MessageEvent(
                id=2,
                conversation_state_id=1,
                chatwoot_message_id=101,
                direction="incoming",
                private=case == "private",
                content="我人數有4位以上，想自己包團" if case == "option" else "八月團費多少呢？",
                content_attributes={"deleted": case == "deleted", "external_echo": case == "echo"},
            )
            db.add(next_msg)
            db.flush()
        labels.observe_reply(db, db.get(ConversationState, 1), next_msg)
        db.commit()
        job = db.get(Job, (1, engaged))
        if case != "fresh":
            assert (job.status, job.source_message_id, job.error, job.attempts) == ("review", 1, error, 4)
            return
        assert (job.status, job.source_message_id, job.error, job.attempts) == ("pending", 2, None, 0)
        assert db.get(BusinessLabelState, 1).engagement["source_message_id"] == 2
    assert business_labels.process_sync(session_factory)
    assert c.posts == [["ai", "custom", engaged]]
    with session_factory() as db:
        job = db.get(Job, (1, engaged))
        assert job.status == "synced" and job.source_message_id == 2
