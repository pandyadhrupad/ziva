"""Phase 1 tests: worker recovery, dedupe, outcome_unknown, statuses, BSUID, Meta client."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError
from sqlalchemy import select

from app.adapters.meta_client import (
    ListMessagePayload,
    ListRowItem,
    ListSectionItem,
    MetaCloudClient,
    ReplyButtonItem,
    ReplyButtonsMessage,
    sanitize_template_param,
)
from app.core.config import Settings
from app.core.crypto import TokenCipher
from app.core.datetime_utils import utc_now
from app.core.logging import redact_data, redact_string
from app.db.models import Contact, Conversation, Message, OutboxEvent, Tenant, WebhookEvent
from app.db.session import DatabaseManager
from app.services.outbound_policy import enqueue_outbound_message
from app.worker.runner import DurableWorker
from tests.conftest import build_meta_text_payload, create_test_tenant


class _MockTransportClient:
    """Builds an httpx.AsyncClient backed by a custom MockTransport handler."""

    @staticmethod
    def make(handler: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_duplicate_wa_message_id_processed_once(
    db_manager: DatabaseManager, test_settings: Settings
) -> None:
    await create_test_tenant(db_manager, slug="t-dedupe", phone_number_id="5001")
    payload = build_meta_text_payload(phone_number_id="5001", wa_message_id="wamid.DUP1")

    async with db_manager.session_factory() as session:
        session.add(WebhookEvent(provider="meta", dedupe_key="dk1", payload_json=payload))
        session.add(WebhookEvent(provider="meta", dedupe_key="dk2", payload_json=payload))
        await session.commit()

    worker = DurableWorker(db=db_manager, settings=test_settings)
    res = await worker.run_once()
    assert res["webhooks"] == 2

    async with db_manager.session_factory() as session:
        msgs = (
            (await session.execute(select(Message).where(Message.wa_message_id == "wamid.DUP1")))
            .scalars()
            .all()
        )
        assert len(msgs) == 1


@pytest.mark.asyncio
async def test_worker_crash_recovery_reclaims_expired_lease(
    db_manager: DatabaseManager, test_settings: Settings
) -> None:
    await create_test_tenant(db_manager, slug="t-crash", phone_number_id="5002")
    payload = build_meta_text_payload(phone_number_id="5002", wa_message_id="wamid.RECOVER1")
    expired = utc_now() - timedelta(minutes=5)

    async with db_manager.session_factory() as session:
        ev = WebhookEvent(
            provider="meta",
            dedupe_key="dk-recover",
            payload_json=payload,
            status="processing",
            attempt_count=1,
            lease_until=expired,
        )
        session.add(ev)
        await session.commit()
        ev_id = ev.id

    worker = DurableWorker(db=db_manager, settings=test_settings)
    counts = await worker.run_once()
    assert counts["webhooks"] == 1

    async with db_manager.session_factory() as session:
        ev_after = (
            await session.execute(select(WebhookEvent).where(WebhookEvent.id == ev_id))
        ).scalar_one()
        assert ev_after.status == "processed"
        msg = (
            await session.execute(select(Message).where(Message.wa_message_id == "wamid.RECOVER1"))
        ).scalar_one()
        assert msg.direction == "inbound"


@pytest.mark.asyncio
async def test_meta_read_timeout_transitions_to_outcome_unknown_no_blind_resend(
    db_manager: DatabaseManager, test_settings: Settings
) -> None:
    tenant = await create_test_tenant(db_manager, slug="t-timeout", phone_number_id="5003")
    calls = 0

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("Timed out after sending bytes", request=request)

    async with db_manager.session_factory() as session:
        contact = Contact(tenant_id=tenant.id, wa_id="919800001111", last_inbound_at=utc_now())
        session.add(contact)
        await session.flush()
        conv = Conversation(tenant_id=tenant.id, contact_id=contact.id, state="menu")
        session.add(conv)
        await session.flush()
        msg, outbox = await enqueue_outbound_message(
            session,
            tenant_id=tenant.id,
            conversation_id=conv.id,
            idempotency_key="idem:timeout:1",
            msg_type="text",
            body="Hello",
            payload={"body": "Hello"},
        )
        await session.commit()
        msg_id, outbox_id = msg.id, outbox.id

    async with _MockTransportClient.make(timeout_handler) as http_client:
        meta = MetaCloudClient(test_settings, http_client=http_client)
        worker = DurableWorker(db=db_manager, settings=test_settings, meta_client=meta)
        await worker.run_once()
        # Running worker a second time MUST NOT resend an outcome_unknown message.
        await worker.run_once()

    assert calls == 1
    async with db_manager.session_factory() as session:
        m = (await session.execute(select(Message).where(Message.id == msg_id))).scalar_one()
        o = (
            await session.execute(select(OutboxEvent).where(OutboxEvent.id == outbox_id))
        ).scalar_one()
        assert m.delivery_status == "outcome_unknown"
        assert o.status == "outcome_unknown"


@pytest.mark.asyncio
async def test_meta_connect_error_retries_and_dead_letters(
    db_manager: DatabaseManager, test_settings: Settings
) -> None:
    tenant = await create_test_tenant(db_manager, slug="t-retry", phone_number_id="5004")
    test_settings.worker_max_attempts = 2
    calls = 0

    def connect_fail(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("DNS failed", request=request)

    async with db_manager.session_factory() as session:
        contact = Contact(tenant_id=tenant.id, wa_id="919800001112", last_inbound_at=utc_now())
        session.add(contact)
        await session.flush()
        conv = Conversation(tenant_id=tenant.id, contact_id=contact.id, state="menu")
        session.add(conv)
        await session.flush()
        _, outbox = await enqueue_outbound_message(
            session,
            tenant_id=tenant.id,
            conversation_id=conv.id,
            idempotency_key="idem:retry:1",
            msg_type="text",
            body="Hi",
            payload={"body": "Hi"},
        )
        await session.commit()
        outbox_id = outbox.id

    async with _MockTransportClient.make(connect_fail) as http_client:
        meta = MetaCloudClient(test_settings, http_client=http_client)
        worker = DurableWorker(db=db_manager, settings=test_settings, meta_client=meta)
        await worker.run_once()
        # Force retry due
        async with db_manager.session_factory() as session:
            ob = (
                await session.execute(select(OutboxEvent).where(OutboxEvent.id == outbox_id))
            ).scalar_one()
            assert ob.status == "failed"
            ob.next_retry_at = utc_now() - timedelta(seconds=1)
            await session.commit()
        await worker.run_once()

    assert calls == 2
    async with db_manager.session_factory() as session:
        ob = (
            await session.execute(select(OutboxEvent).where(OutboxEvent.id == outbox_id))
        ).scalar_one()
        assert ob.status == "dead_letter"


@pytest.mark.asyncio
async def test_statuses_monotonic_orphaned_and_error_codes(
    db_manager: DatabaseManager, test_settings: Settings
) -> None:
    tenant = await create_test_tenant(db_manager, slug="t-status", phone_number_id="5005")
    async with db_manager.session_factory() as session:
        contact = Contact(tenant_id=tenant.id, wa_id="919800001113", last_inbound_at=utc_now())
        session.add(contact)
        await session.flush()
        conv = Conversation(tenant_id=tenant.id, contact_id=contact.id, state="menu")
        session.add(conv)
        await session.flush()
        m_read = Message(
            tenant_id=tenant.id,
            conversation_id=conv.id,
            wa_message_id="wamid.OUT1",
            direction="outbound",
            sender_type="bot",
            msg_type="text",
            delivery_status="accepted",
        )
        m_err = Message(
            tenant_id=tenant.id,
            conversation_id=conv.id,
            wa_message_id="wamid.OUT2",
            direction="outbound",
            sender_type="bot",
            msg_type="text",
            delivery_status="accepted",
        )
        m_tok = Message(
            tenant_id=tenant.id,
            conversation_id=conv.id,
            wa_message_id="wamid.OUT3",
            direction="outbound",
            sender_type="bot",
            msg_type="text",
            delivery_status="accepted",
        )
        session.add_all([m_read, m_err, m_tok])
        await session.commit()

    def status_payload(statuses: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "WABA",
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "metadata": {"phone_number_id": "5005"},
                                "statuses": statuses,
                            },
                        }
                    ],
                }
            ],
        }

    # 1. Orphaned + read first + late sent/delivered regression
    p1 = status_payload(
        [
            {"id": "wamid.ORPHAN", "status": "delivered", "timestamp": "1735400010"},
            {"id": "wamid.OUT1", "status": "read", "timestamp": "1735400020"},
            {"id": "wamid.OUT1", "status": "sent", "timestamp": "1735400005"},
            {"id": "wamid.OUT1", "status": "delivered", "timestamp": "1735400010"},
        ]
    )
    # 2. Failed error codes including 131031 (pauses outbound) and 190 (degrades token)
    p2 = status_payload(
        [
            {
                "id": "wamid.OUT2",
                "status": "failed",
                "timestamp": "1735400030",
                "errors": [{"code": 131031, "message": "Account locked"}],
            },
            {
                "id": "wamid.OUT2",
                "status": "delivered",
                "timestamp": "1735400040",
            },
            {
                "id": "wamid.OUT3",
                "status": "failed",
                "timestamp": "1735400050",
                "errors": [{"code": 190, "message": "OAuth token expired"}],
            },
        ]
    )

    async with db_manager.session_factory() as session:
        session.add(WebhookEvent(provider="meta", dedupe_key="s1", payload_json=p1))
        session.add(WebhookEvent(provider="meta", dedupe_key="s2", payload_json=p2))
        await session.commit()

    worker = DurableWorker(db=db_manager, settings=test_settings)
    await worker.run_once()

    async with db_manager.session_factory() as session:
        out1 = (
            await session.execute(select(Message).where(Message.wa_message_id == "wamid.OUT1"))
        ).scalar_one()
        assert out1.delivery_status == "read"

        out2 = (
            await session.execute(select(Message).where(Message.wa_message_id == "wamid.OUT2"))
        ).scalar_one()
        assert out2.delivery_status == "failed"
        assert out2.error_code == "131031"

        t_after = (await session.execute(select(Tenant).where(Tenant.id == tenant.id))).scalar_one()
        assert t_after.outbound_paused_reason == "meta_131031"
        assert t_after.token_health_status == "degraded"


@pytest.mark.asyncio
async def test_bsuid_only_inbound_and_outbound_uses_recipient_field(
    db_manager: DatabaseManager, test_settings: Settings
) -> None:
    tenant = await create_test_tenant(db_manager, slug="t-bsuid", phone_number_id="5006")
    captured: list[dict[str, Any]] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"messages": [{"id": "wamid.OUT_BSUID"}]})

    now_ts = int(utc_now().timestamp())
    # Blank wa_id "" must normalize to None, keeping BSUID-only contact valid.
    payload = build_meta_text_payload(
        phone_number_id="5006",
        wa_message_id="wamid.BSUID1",
        wa_id="",
        bsuid="IN.bsuid.998877",
        parent_user_id="IN.parent.11",
        username="guj_buyer",
        profile_name="Aarav",
        body="Rate card?",
        timestamp=str(now_ts),
    )
    # Test button_reply, list_reply, quick-reply button, and unsupported media.
    payload["entry"][0]["changes"][0]["value"]["messages"].extend(
        [
            {
                "id": "wamid.BTN1",
                "from_user_id": "IN.bsuid.998877",
                "timestamp": str(now_ts + 1),
                "type": "interactive",
                "interactive": {
                    "type": "button_reply",
                    "button_reply": {"id": "pricing", "title": "Pricing"},
                },
            },
            {
                "id": "wamid.LIST1",
                "from_user_id": "IN.bsuid.998877",
                "timestamp": str(now_ts + 2),
                "type": "interactive",
                "interactive": {
                    "type": "list_reply",
                    "list_reply": {"id": "sku_1", "title": "Snacks"},
                },
            },
            {
                "id": "wamid.QBTN1",
                "from_user_id": "IN.bsuid.998877",
                "timestamp": str(now_ts + 3),
                "type": "button",
                "button": {"payload": "yes_call", "text": "Yes"},
            },
            {
                "id": "wamid.IMG1",
                "from_user_id": "IN.bsuid.998877",
                "timestamp": str(now_ts + 4),
                "type": "image",
                "image": {"id": "MEDIA_123"},
            },
        ]
    )

    async with db_manager.session_factory() as session:
        session.add(WebhookEvent(provider="meta", dedupe_key="dk-bsuid", payload_json=payload))
        await session.commit()

    async with _MockTransportClient.make(ok_handler) as http_client:
        meta = MetaCloudClient(test_settings, http_client=http_client)
        worker = DurableWorker(db=db_manager, settings=test_settings, meta_client=meta)
        await worker.run_once()

    async with db_manager.session_factory() as session:
        contact = (
            await session.execute(select(Contact).where(Contact.tenant_id == tenant.id))
        ).scalar_one()
        assert contact.wa_id is None
        assert contact.bsuid == "IN.bsuid.998877"
        assert contact.parent_user_id == "IN.parent.11"
        assert contact.username == "guj_buyer"

    assert len(captured) == 1
    assert "to" not in captured[0]
    assert captured[0]["recipient_type"] == "individual"
    assert captured[0]["recipient"] == "IN.bsuid.998877"


def test_meta_version_url_interactive_validators_and_param_sanitizer() -> None:
    cfg = Settings(app_env="test", meta_graph_api_version="v28.0")
    client = MetaCloudClient(cfg)
    assert client.messages_url("12345") == "https://graph.facebook.com/v28.0/12345/messages"

    with pytest.raises(ValidationError):
        ReplyButtonsMessage(
            body_text="Choose",
            buttons=[
                ReplyButtonItem(id="1", title="One"),
                ReplyButtonItem(id="2", title="Two"),
                ReplyButtonItem(id="3", title="Three"),
                ReplyButtonItem(id="4", title="Four"),
            ],
        )

    with pytest.raises(ValidationError):
        ReplyButtonsMessage(
            body_text="Choose",
            buttons=[ReplyButtonItem(id="1", title="This title exceeds twenty chars")],
        )

    with pytest.raises(ValidationError):
        ListMessagePayload(
            body_text="Catalog",
            button_text="Open",
            sections=[
                ListSectionItem(
                    title="All",
                    rows=[ListRowItem(id=f"r{i}", title=f"Row {i}") for i in range(11)],
                )
            ],
        )

    sanitized = sanitize_template_param("Line1\nLine2\tTab      Spaces")
    assert "\n" not in sanitized
    assert "\t" not in sanitized
    assert "     " not in sanitized


def test_multifernet_rotation_and_log_redaction() -> None:
    old_key = Fernet.generate_key().decode("ascii")
    new_key = Fernet.generate_key().decode("ascii")

    ct_old = TokenCipher([old_key]).encrypt("EAA_SUPER_SECRET_TOKEN_XYZ")
    rotator = TokenCipher([new_key, old_key])
    assert rotator.decrypt(ct_old) == "EAA_SUPER_SECRET_TOKEN_XYZ"

    ct_new = rotator.rotate(ct_old)
    assert TokenCipher([new_key]).decrypt(ct_new) == "EAA_SUPER_SECRET_TOKEN_XYZ"

    raw_msg = "Bearer EAA1234567890123456789012345 contact +919876543210 owner@example.com"
    scrubbed = redact_string(raw_msg)
    assert "EAA1234567890" not in scrubbed
    assert "9876543210" not in scrubbed
    assert "owner@example.com" not in scrubbed

    data = redact_data({"access_token": "secret", "nested": {"wa_id": "919876543210", "ok": 1}})
    assert data["access_token"] == "[REDACTED]"
    assert data["nested"]["wa_id"] == "[REDACTED]"
    assert data["nested"]["ok"] == 1
