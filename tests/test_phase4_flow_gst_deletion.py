"""Phase 4 tests: 24h boundary, Flow HMACs, Stripe rotation, GST PDF, tenant deletion."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.adapters.meta_client import MetaCloudClient
from app.core.config import Settings
from app.core.crypto import TokenCipher
from app.core.datetime_utils import is_within_24h_window, utc_now
from app.core.errors import PolicyBlockedError
from app.db.models import (
    ConsentRecord,
    Contact,
    Conversation,
    FlowEvent,
    Invoice,
    Lead,
    Message,
    MessageTemplate,
    NotificationAttempt,
    OutboxEvent,
    WebhookEvent,
)
from app.db.session import DatabaseManager
from app.services.invoice_service import (
    assert_bundled_fonts_valid,
    compute_gst_totals,
    create_or_get_gst_invoice,
)
from app.services.outbound_policy import check_outbound_policy
from app.worker.runner import DurableWorker
from tests.conftest import TEST_ADMIN_KEY, TEST_FERNET_KEY, create_test_tenant

ADMIN_HEADERS = {"Authorization": f"Bearer {TEST_ADMIN_KEY}"}


def _hmac_hex(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _hmac_b64(secret: str, body: bytes) -> str:
    return base64.b64encode(hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()).decode(
        "ascii"
    )


@pytest.mark.asyncio
async def test_exact_utc_24h_window_boundary(db_manager: DatabaseManager) -> None:
    tenant = await create_test_tenant(db_manager, slug="win24", phone_number_id="10001")
    now = utc_now()
    inside = now - timedelta(hours=23, minutes=59, seconds=59)
    outside = now - timedelta(hours=24, minutes=0, seconds=1)

    assert is_within_24h_window(inside, now) is True
    assert is_within_24h_window(outside, now) is False

    async with db_manager.session_factory() as session:
        session.add(
            MessageTemplate(
                tenant_id=tenant.id,
                name="dispatch_tpl",
                language_code="en",
                category="UTILITY",
                approval_status="approved",
                param_count=2,
            )
        )
        c_in = Contact(tenant_id=tenant.id, wa_id="919800010001", last_inbound_at=inside)
        c_out = Contact(tenant_id=tenant.id, wa_id="919800010002", last_inbound_at=outside)
        session.add_all([c_in, c_out])
        await session.flush()

        # Inside 24h allows free-form
        await check_outbound_policy(session, tenant=tenant, contact=c_in, msg_type="text", now=now)
        # Outside 24h blocks free-form
        with pytest.raises(PolicyBlockedError, match="24-hour"):
            await check_outbound_policy(
                session, tenant=tenant, contact=c_out, msg_type="text", now=now
            )
        # Outside 24h allows approved Utility template
        tpl = await check_outbound_policy(
            session,
            tenant=tenant,
            contact=c_out,
            msg_type="template",
            template_name="dispatch_tpl",
            template_language="en",
            now=now,
        )
        assert tpl is not None
        assert tpl.name == "dispatch_tpl"


@pytest.mark.asyncio
async def test_flow_webhooks_signatures_missing_ids_stripe_rotation_and_dedupe(
    api_client: AsyncClient, db_manager: DatabaseManager, test_settings: Settings
) -> None:
    cipher = TokenCipher([TEST_FERNET_KEY])
    tenant = await create_test_tenant(
        db_manager,
        slug="flow-shop",
        phone_number_id="10002",
        razorpay_webhook_secret_encrypted=cipher.encrypt("rzp_sec_1"),
        shopify_webhook_secret_encrypted=cipher.encrypt("shp_sec_1"),
        stripe_webhook_secret_encrypted=cipher.encrypt("whsec_new_active"),
        custom_webhook_secret_encrypted=cipher.encrypt("cust_sec_1"),
        enabled_features={"desk": True, "ai": True, "flow": True},
        template_map_json={
            "payment_link": "payment_link_reminder",
            "order_update": "order_dispatch_update",
        },
    )
    async with db_manager.session_factory() as session:
        session.add(
            MessageTemplate(
                tenant_id=tenant.id,
                name="payment_link_reminder",
                language_code="en",
                category="UTILITY",
                approval_status="approved",
                param_count=3,
            )
        )
        await session.commit()

    # 1. Razorpay: missing event-id header -> 400; bad sig -> 403; valid -> 200; replay -> duplicate
    rzp_body = json.dumps(
        {
            "event": "payment_link.created",
            "customer_phone": "919876580001",
            "buyer_name": "Kiran",
            "payment_link": "https://rzp.io/i/demo",
            "order_ref": "ORD-1",
        }
    ).encode("utf-8")
    assert (
        await api_client.post(
            "/webhooks/flow/razorpay/flow-shop",
            content=rzp_body,
            headers={"X-Razorpay-Signature": _hmac_hex("rzp_sec_1", rzp_body)},
        )
    ).status_code == 400
    assert (
        await api_client.post(
            "/webhooks/flow/razorpay/flow-shop",
            content=rzp_body,
            headers={
                "X-Razorpay-Event-Id": "evt_rzp_1",
                "X-Razorpay-Signature": "deadbeef",
            },
        )
    ).status_code == 403
    r_ok = await api_client.post(
        "/webhooks/flow/razorpay/flow-shop",
        content=rzp_body,
        headers={
            "X-Razorpay-Event-Id": "evt_rzp_1",
            "X-Razorpay-Signature": _hmac_hex("rzp_sec_1", rzp_body),
        },
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["duplicate"] is False
    r_dup = await api_client.post(
        "/webhooks/flow/razorpay/flow-shop",
        content=rzp_body,
        headers={
            "X-Razorpay-Event-Id": "evt_rzp_1",
            "X-Razorpay-Signature": _hmac_hex("rzp_sec_1", rzp_body),
        },
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["duplicate"] is True

    # 2. Shopify: missing X-Shopify-Webhook-Id -> 400; valid base64 HMAC -> 200
    shp_body = json.dumps({"customer_phone": "919876580002", "order_ref": "SHP-1"}).encode("utf-8")
    assert (
        await api_client.post(
            "/webhooks/flow/shopify/flow-shop",
            content=shp_body,
            headers={"X-Shopify-Hmac-Sha256": _hmac_b64("shp_sec_1", shp_body)},
        )
    ).status_code == 400
    assert (
        await api_client.post(
            "/webhooks/flow/shopify/flow-shop",
            content=shp_body,
            headers={
                "X-Shopify-Webhook-Id": "shp_wh_1",
                "X-Shopify-Topic": "orders/paid",
                "X-Shopify-Hmac-Sha256": _hmac_b64("shp_sec_1", shp_body),
            },
        )
    ).status_code == 200

    # 3. Stripe: multiple v1= rotation header succeeds; stale timestamp rejected (403)
    st_body = json.dumps(
        {"id": "evt_stripe_1", "type": "invoice.paid", "customer_phone": "919876580003"}
    ).encode("utf-8")
    now_t = int(time.time())
    signed_good = f"{now_t}.".encode() + st_body
    sig_good = _hmac_hex("whsec_new_active", signed_good)
    sig_old = _hmac_hex("whsec_old_rotated", signed_good)
    r_stripe_ok = await api_client.post(
        "/webhooks/flow/stripe/flow-shop",
        content=st_body,
        headers={"Stripe-Signature": f"t={now_t},v1={sig_old},v1={sig_good}"},
    )
    assert r_stripe_ok.status_code == 200

    stale_t = now_t - 600
    sig_stale = _hmac_hex("whsec_new_active", f"{stale_t}.".encode() + st_body)
    r_stripe_stale = await api_client.post(
        "/webhooks/flow/stripe/flow-shop",
        content=st_body,
        headers={"Stripe-Signature": f"t={stale_t},v1={sig_stale}"},
    )
    assert r_stripe_stale.status_code == 403

    # 4. Custom X-Ziva-Signature verified
    cust_body = json.dumps(
        {"event_id": "cust_1", "event_type": "order.shipped", "customer_phone": "919876580004"}
    ).encode("utf-8")
    assert (
        await api_client.post(
            "/webhooks/flow/custom/flow-shop",
            content=cust_body,
            headers={"X-Ziva-Signature": _hmac_hex("cust_sec_1", cust_body)},
        )
    ).status_code == 200

    # Drain worker with mocked Meta client
    sent: list[dict[str, Any]] = []

    def meta_ok(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json={"messages": [{"id": f"wamid.FL{len(sent)}"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(meta_ok)) as mc:
        worker = DurableWorker(
            db=db_manager, settings=test_settings, meta_client=MetaCloudClient(test_settings, mc)
        )
        await worker.run_once()

    assert len(sent) == 1  # Razorpay payment_link_reminder template dispatched ONCE
    assert sent[0]["type"] == "template"

    # Manual template endpoint works too
    r_tpl = await api_client.post(
        f"/admin/tenants/{tenant.id}/messages/template",
        headers=ADMIN_HEADERS,
        json={
            "wa_id": "919876580001",
            "template_name": "payment_link_reminder",
            "language_code": "en",
            "body_params": ["Kiran", "ORD-2", "https://rzp.io/i/2"],
        },
    )
    assert r_tpl.status_code == 202


@pytest.mark.asyncio
async def test_gst_invoice_pdf_unicode_tax_math_idempotency_and_meta_upload(
    db_manager: DatabaseManager, test_settings: Settings
) -> None:
    fonts = assert_bundled_fonts_valid()
    assert len(fonts) == 4

    # Intra-state Gujarat (24 -> 24): CGST + SGST split
    intra = compute_gst_totals(
        seller_state_code="24",
        place_of_supply_code="24",
        raw_items=[
            {"description": "Jeera Khakhra", "quantity": 10, "unit_price": 48, "gst_rate": 12}
        ],
    )
    assert intra.is_interstate is False
    assert intra.taxable_value == Decimal("480.00")
    assert intra.cgst_amount == Decimal("28.80")
    assert intra.sgst_amount == Decimal("28.80")
    assert intra.igst_amount == Decimal("0.00")
    assert (
        intra.taxable_value + intra.cgst_amount + intra.sgst_amount + intra.rounding_adjustment
        == intra.total_amount
    )

    # Inter-state Gujarat -> Maharashtra (24 -> 27): IGST
    inter = compute_gst_totals(
        seller_state_code="24",
        place_of_supply_code="27",
        raw_items=[{"description": "Gathiya", "quantity": 10, "unit_price": 95, "gst_rate": 12}],
    )
    assert inter.is_interstate is True
    assert inter.cgst_amount == Decimal("0.00")
    assert inter.sgst_amount == Decimal("0.00")
    assert inter.igst_amount == Decimal("114.00")

    tenant = await create_test_tenant(
        db_manager,
        slug="gst-co",
        phone_number_id="10003",
        legal_name="Kushlav Foods Pvt Ltd",
        legal_address="GIDC Makarpura, Vadodara 390010",
        gstin="24AABCD1234E1Z5",
        state_code="24",
        invoice_prefix="KFL",
    )
    async with db_manager.session_factory() as session:
        contact = Contact(tenant_id=tenant.id, wa_id="919876590001", last_inbound_at=utc_now())
        session.add(contact)
        await session.flush()
        fe = FlowEvent(
            tenant_id=tenant.id,
            source="razorpay",
            external_event_id="evt_inv_1",
            event_type="payment.captured",
            payload_json={
                "customer_phone": "919876590001",
                "buyer_name": "પટેલ ટ્રેડર્સ / राजेश शर्मा",
                "buyer_gstin": "24BBBBB1111B1Z2",
                "buyer_address": "અમદાવાદ, ગુજરાत / वडोदरा, गुजरात",
                "place_of_supply_code": "24",
                "line_items": [
                    {
                        "description": "Jeera Khakhra 200g (જીરા ખાખરા)",
                        "hsn_sac": "19059040",
                        "quantity": 10,
                        "uqc": "PKT",
                        "unit_price": 48,
                        "gst_rate_percent": 12,
                    }
                ],
            },
        )
        session.add(fe)
        await session.flush()

        inv1, pdf1 = await create_or_get_gst_invoice(
            session,
            tenant=tenant,
            flow_event_id=fe.id,
            contact=contact,
            buyer_name="પટેલ ટ્રેડર્સ / राजेश शर्मा",
            buyer_gstin="24BBBBB1111B1Z2",
            buyer_address="અમદાવાદ, ગુજરાત / वडोदरा",
            place_of_supply_code="24",
            line_items_input=fe.payload_json["line_items"],
        )
        # Retry with same flow_event_id returns SAME invoice number (never burns a number!)
        inv2, _ = await create_or_get_gst_invoice(
            session,
            tenant=tenant,
            flow_event_id=fe.id,
            contact=contact,
            buyer_name="પટેલ ટ્રેડર્સ / राजेश शर्मा",
            buyer_gstin="24BBBBB1111B1Z2",
            buyer_address="અમદાવાદ, ગુજરાત / वडोदरा",
            place_of_supply_code="24",
            line_items_input=fe.payload_json["line_items"],
        )
        assert pdf1.startswith(b"%PDF-")
        assert len(pdf1) > 2000
        assert inv1.invoice_number == inv2.invoice_number
        assert len(inv1.invoice_number) <= 16
        assert inv1.seller_snapshot_json["gstin"] == "24AABCD1234E1Z5"
        assert inv1.pdf_sha256 is not None

        # Wire through worker -> Meta media upload + document send
        session.add(
            WebhookEvent(
                tenant_id=tenant.id,
                provider="razorpay",
                dedupe_key="inv-wh-1",
                payload_json={"flow_event_id": fe.id},
                status="pending",
            )
        )
        await session.commit()
        fe_id = fe.id

    uploaded = 0
    docs_sent = 0

    def meta_handler(req: httpx.Request) -> httpx.Response:
        nonlocal uploaded, docs_sent
        if req.url.path.endswith("/media"):
            uploaded += 1
            return httpx.Response(200, json={"id": "MEDIA_INV_999"})
        docs_sent += 1
        body = json.loads(req.content.decode("utf-8"))
        assert body["type"] == "document"
        return httpx.Response(200, json={"messages": [{"id": "wamid.INV_DOC"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(meta_handler)) as mc:
        worker = DurableWorker(
            db=db_manager, settings=test_settings, meta_client=MetaCloudClient(test_settings, mc)
        )
        await worker.run_once()

    assert uploaded == 1
    assert docs_sent == 1
    async with db_manager.session_factory() as session:
        fe_after = (
            await session.execute(select(FlowEvent).where(FlowEvent.id == fe_id))
        ).scalar_one()
        assert fe_after.status == "processed"


@pytest.mark.asyncio
async def test_tenant_scoped_data_deletion_scrubs_all_tables_and_preserves_other_tenant(
    api_client: AsyncClient, db_manager: DatabaseManager
) -> None:
    target_phone = "919876599001"
    t1 = await create_test_tenant(db_manager, slug="del-a", phone_number_id="10004")
    t2 = await create_test_tenant(db_manager, slug="del-b", phone_number_id="10005")

    async with db_manager.session_factory() as session:
        c1 = Contact(tenant_id=t1.id, wa_id=target_phone, profile_name="Erase Me")
        c2 = Contact(tenant_id=t2.id, wa_id=target_phone, profile_name="Keep Me")
        session.add_all([c1, c2])
        await session.flush()

        conv1 = Conversation(tenant_id=t1.id, contact_id=c1.id, state="menu")
        conv2 = Conversation(tenant_id=t2.id, contact_id=c2.id, state="menu")
        session.add_all([conv1, conv2])
        await session.flush()

        session.add_all(
            [
                ConsentRecord(
                    tenant_id=t1.id,
                    contact_id=c1.id,
                    purpose="marketing",
                    status="opted_in",
                    source="test",
                ),
                Lead(tenant_id=t1.id, contact_id=c1.id, conversation_id=conv1.id, name="Erase Me"),
                Message(
                    tenant_id=t1.id,
                    conversation_id=conv1.id,
                    wa_message_id="wamid.DEL_M1",
                    direction="inbound",
                    sender_type="customer",
                    msg_type="text",
                    body="secret info",
                    delivery_status="delivered",
                ),
                FlowEvent(
                    tenant_id=t1.id,
                    source="razorpay",
                    external_event_id="evt_del_1",
                    event_type="payment.captured",
                    payload_json={"customer_phone": target_phone, "name": "Erase Me"},
                ),
                WebhookEvent(
                    tenant_id=t1.id,
                    provider="meta",
                    dedupe_key="tombstone:wh:1",
                    payload_json={"from": target_phone, "body": "PII"},
                    status="processed",
                ),
                OutboxEvent(
                    tenant_id=t1.id,
                    event_type="send_whatsapp_message",
                    idempotency_key="tombstone:ob:1",
                    payload_json={"wa_id": target_phone, "body": "PII"},
                    status="processed",
                ),
                NotificationAttempt(
                    tenant_id=t1.id,
                    conversation_id=conv1.id,
                    channel="email",
                    status="failed",
                    error_detail=f"failed for {target_phone}",
                ),
                Invoice(
                    tenant_id=t1.id,
                    contact_id=c1.id,
                    financial_year="2026-27",
                    invoice_number="DEL/2627/0001",
                    seller_snapshot_json={"legal_name": "Del A"},
                    buyer_name="Erase Me",
                    buyer_address="Secret Street",
                    place_of_supply_code="24",
                    is_interstate=False,
                    reverse_charge=False,
                    line_items_json=[],
                    taxable_value=Decimal("100.00"),
                    total_amount=Decimal("100.00"),
                ),
            ]
        )
        await session.commit()

    resp = await api_client.delete(
        f"/admin/tenants/{t1.id}/contacts/{target_phone}",
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 200
    receipt = resp.json()
    assert target_phone not in json.dumps(receipt)  # Receipt is strictly non-PII!
    assert receipt["counts"]["contacts_deleted"] == 1
    assert receipt["counts"]["invoices_detached"] == 1
    assert receipt["counts"]["flow_events_scrubbed"] == 1
    assert receipt["counts"]["webhook_events_scrubbed"] == 1
    assert receipt["counts"]["outbox_events_scrubbed"] == 1
    assert receipt["counts"]["notifications_redacted"] == 1
    assert len(receipt["disclosures"]) >= 3

    async with db_manager.session_factory() as session:
        # Target tenant contact & cascaded children deleted; other tenant UNTOUCHED!
        assert (
            await session.execute(select(Contact).where(Contact.tenant_id == t1.id))
        ).scalar_one_or_none() is None
        assert (
            await session.execute(select(Contact).where(Contact.tenant_id == t2.id))
        ).scalar_one().wa_id == target_phone

        # Tombstones preserved with scrubbed payloads
        we = (
            await session.execute(
                select(WebhookEvent).where(WebhookEvent.dedupe_key == "tombstone:wh:1")
            )
        ).scalar_one()
        assert we.payload_json == {"scrubbed": True}
        oe = (
            await session.execute(
                select(OutboxEvent).where(OutboxEvent.idempotency_key == "tombstone:ob:1")
            )
        ).scalar_one()
        assert oe.payload_json == {"scrubbed": True}
        fe = (
            await session.execute(select(FlowEvent).where(FlowEvent.tenant_id == t1.id))
        ).scalar_one()
        assert fe.status == "scrubbed"
        assert fe.payload_json == {"scrubbed": True}

        inv = (
            await session.execute(select(Invoice).where(Invoice.tenant_id == t1.id))
        ).scalar_one()
        assert inv.contact_id is None
        assert inv.buyer_name == "REDACTED"
        assert inv.invoice_number == "DEL/2627/0001"
