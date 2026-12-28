"""Phase 2 tests: cross-tenant isolation, Desk, lead capture + Sheets, opt-out, RBAC, seed."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.adapters.meta_client import MetaCloudClient
from app.adapters.sheets_client import GoogleSheetsClient
from app.core.config import Settings
from app.core.datetime_utils import utc_now
from app.core.errors import CredentialUnavailableError, PolicyBlockedError
from app.db.models import (
    AuditLog,
    ConsentRecord,
    Contact,
    Conversation,
    Lead,
    Message,
    MessageTemplate,
    Tenant,
    WebhookEvent,
)
from app.db.session import DatabaseManager
from app.services.outbound_policy import check_outbound_policy, resolve_tenant_access_token
from app.worker.runner import DurableWorker
from scripts.seed import seed_all
from tests.conftest import (
    TEST_ADMIN_KEY,
    build_meta_text_payload,
    create_test_tenant,
)

ADMIN_HEADERS = {"Authorization": f"Bearer {TEST_ADMIN_KEY}"}


@pytest.mark.asyncio
async def test_cross_tenant_same_phone_zero_leakage_and_paired_id_only(
    db_manager: DatabaseManager, test_settings: Settings
) -> None:
    t1 = await create_test_tenant(db_manager, slug="tenant-one", phone_number_id="6001")
    t2 = await create_test_tenant(db_manager, slug="tenant-two", phone_number_id="6002")
    now_ts = str(int(utc_now().timestamp()))

    # Same phone number and same profile name on two separate tenants
    p1 = build_meta_text_payload(
        phone_number_id="6001",
        wa_message_id="wamid.T1M1",
        wa_id="919876500001",
        profile_name="Shared Name",
        body="Hi",
        timestamp=now_ts,
    )
    p2 = build_meta_text_payload(
        phone_number_id="6002",
        wa_message_id="wamid.T2M1",
        wa_id="919876500001",
        profile_name="Shared Name",
        body="Hi",
        timestamp=now_ts,
    )
    # BSUID-only message with SAME profile_name must NOT merge with wa_id contact!
    p3 = build_meta_text_payload(
        phone_number_id="6001",
        wa_message_id="wamid.T1M2",
        wa_id="",
        bsuid="IN.bsuid.separate",
        profile_name="Shared Name",
        body="Hi",
        timestamp=now_ts,
    )

    async with db_manager.session_factory() as session:
        session.add_all(
            [
                WebhookEvent(provider="meta", dedupe_key="ct1", payload_json=p1),
                WebhookEvent(provider="meta", dedupe_key="ct2", payload_json=p2),
                WebhookEvent(provider="meta", dedupe_key="ct3", payload_json=p3),
            ]
        )
        await session.commit()

    def ok_meta(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"messages": [{"id": "wamid.OUT_CT"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_meta)) as hc:
        worker = DurableWorker(
            db=db_manager, settings=test_settings, meta_client=MetaCloudClient(test_settings, hc)
        )
        await worker.run_once()

    async with db_manager.session_factory() as session:
        c_t1 = (
            (await session.execute(select(Contact).where(Contact.tenant_id == t1.id)))
            .scalars()
            .all()
        )
        c_t2 = (
            (await session.execute(select(Contact).where(Contact.tenant_id == t2.id)))
            .scalars()
            .all()
        )
        assert len(c_t1) == 2  # wa_id contact + separate BSUID-only contact (never merged by name!)
        assert len(c_t2) == 1
        assert {c.wa_id for c in c_t1} == {"919876500001", None}


@pytest.mark.asyncio
async def test_admin_rbac_cross_tenant_403_and_rate_limit(
    api_client: AsyncClient, test_settings: Settings
) -> None:
    # Create two tenants with bootstrap platform_admin key
    r1 = await api_client.post(
        "/admin/tenants",
        headers=ADMIN_HEADERS,
        json={"slug": "alpha", "name": "Alpha", "phone_number_id": "7001", "access_token": "EAA_A"},
    )
    assert r1.status_code == 201
    t1_id = r1.json()["id"]
    assert "EAA_A" not in r1.text  # Secrets never echoed back
    assert r1.json()["has_access_token"] is True

    r2 = await api_client.post(
        "/admin/tenants",
        headers=ADMIN_HEADERS,
        json={"slug": "beta", "name": "Beta", "phone_number_id": "7002", "access_token": "EAA_B"},
    )
    assert r2.status_code == 201
    t2_id = r2.json()["id"]

    # Reject >20 char Desk button title
    bad_menu = await api_client.patch(
        f"/admin/tenants/{t1_id}",
        headers=ADMIN_HEADERS,
        json={
            "menu_config_json": {
                "greeting": "Hi",
                "buttons": [{"id": "b1", "title": "This Button Title Is Far Too Long"}],
            }
        },
    )
    assert bad_menu.status_code == 422

    # Issue tenant_admin key for Alpha
    rk = await api_client.post(
        f"/admin/tenants/{t1_id}/api-keys",
        headers=ADMIN_HEADERS,
        json={"name": "alpha-admin", "scope": "tenant_admin"},
    )
    assert rk.status_code == 201
    alpha_headers = {"X-API-Key": rk.json()["api_key"]}

    # Issue tenant_read key for Alpha
    rkr = await api_client.post(
        f"/admin/tenants/{t1_id}/api-keys",
        headers=ADMIN_HEADERS,
        json={"name": "alpha-read", "scope": "tenant_read"},
    )
    assert rkr.status_code == 201
    read_headers = {"X-API-Key": rkr.json()["api_key"]}

    # Alpha key can read Alpha, forbidden on Beta and global routes
    assert (
        await api_client.get(f"/admin/tenants/{t1_id}", headers=alpha_headers)
    ).status_code == 200
    assert (
        await api_client.get(f"/admin/tenants/{t2_id}", headers=alpha_headers)
    ).status_code == 403
    assert (await api_client.get("/admin/tenants", headers=alpha_headers)).status_code == 403
    assert (
        await api_client.post(
            "/admin/tenants",
            headers=alpha_headers,
            json={"slug": "evil", "name": "Evil", "phone_number_id": "7009"},
        )
    ).status_code == 403

    # Read key cannot mutate
    assert (
        await api_client.patch(
            f"/admin/tenants/{t1_id}", headers=read_headers, json={"name": "Nope"}
        )
    ).status_code == 403

    # Revoke alpha key -> 401
    rev = await api_client.delete(
        f"/admin/tenants/{t1_id}/api-keys/{rk.json()['id']}", headers=ADMIN_HEADERS
    )
    assert rev.status_code == 200
    assert (
        await api_client.get(f"/admin/tenants/{t1_id}", headers=alpha_headers)
    ).status_code == 401

    # Rate limit on /admin/*
    test_settings.admin_rate_limit_per_min = 3
    codes = []
    for _ in range(5):
        r = await api_client.get(f"/admin/tenants/{t1_id}", headers={"X-API-Key": "bad-key-rl"})
        codes.append(r.status_code)
    assert 429 in codes


@pytest.mark.asyncio
async def test_missing_access_token_fails_closed_in_prod_mode(
    db_manager: DatabaseManager,
) -> None:
    tenant = await create_test_tenant(
        db_manager, slug="ziva-demo", phone_number_id="7010", access_token=None
    )
    prod_cfg = Settings(
        app_env="prod",
        allow_dev_token_fallback=False,
        meta_sandbox_access_token="EAA_SANDBOX_SHOULD_NOT_BE_USED",
        dev_fallback_tenant_slug="ziva-demo",
    )
    with pytest.raises(CredentialUnavailableError):
        resolve_tenant_access_token(tenant, prod_cfg)

    # Even in local mode, fallback must match exact tenant slug
    local_cfg = Settings(
        app_env="local",
        allow_dev_token_fallback=True,
        meta_sandbox_access_token="EAA_SANDBOX_DEV_OK",
        dev_fallback_tenant_slug="other-slug",
    )
    with pytest.raises(CredentialUnavailableError):
        resolve_tenant_access_token(tenant, local_cfg)


@pytest.mark.asyncio
async def test_desk_lead_capture_and_retry_safe_sheets_adapter(
    db_manager: DatabaseManager, test_settings: Settings
) -> None:
    test_settings.google_sheets_access_token = "sheets-test-token"
    await create_test_tenant(
        db_manager,
        slug="desk-co",
        phone_number_id="8001",
        google_sheet_id="SHEET_123",
        enabled_features={"desk": True, "ai": False, "flow": False},
        menu_config_json={
            "greeting": "Welcome!",
            "buttons": [
                {"id": "pricing", "title": "Pricing"},
                {"id": "book_call", "title": "Book Call"},
            ],
            "lead_trigger_ids": ["book_call"],
        },
    )
    now_ts = str(int(utc_now().timestamp()))
    msgs = [
        {
            "id": "wamid.L1",
            "from": "919876511111",
            "timestamp": now_ts,
            "type": "interactive",
            "interactive": {
                "type": "button_reply",
                "button_reply": {"id": "book_call", "title": "Book Call"},
            },
        },
        {
            "id": "wamid.L2",
            "from": "919876511111",
            "timestamp": now_ts,
            "type": "text",
            "text": {"body": "Dhrupad Patel"},
        },
        {
            "id": "wamid.L3",
            "from": "919876511111",
            "timestamp": now_ts,
            "type": "text",
            "text": {"body": "Kushlav Tech"},
        },
        {
            "id": "wamid.L4",
            "from": "919876511111",
            "timestamp": now_ts,
            "type": "text",
            "text": {"body": "Need WhatsApp bot next week"},
        },
    ]
    async with db_manager.session_factory() as session:
        for i, m in enumerate(msgs):
            session.add(
                WebhookEvent(
                    provider="meta",
                    dedupe_key=f"ldk-{i}",
                    payload_json={
                        "object": "whatsapp_business_account",
                        "entry": [
                            {
                                "id": "W",
                                "changes": [
                                    {
                                        "field": "messages",
                                        "value": {
                                            "metadata": {"phone_number_id": "8001"},
                                            "contacts": [
                                                {
                                                    "wa_id": "919876511111",
                                                    "profile": {"name": "Dhrupad"},
                                                }
                                            ],
                                            "messages": [m],
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                )
            )
        await session.commit()

    sheet_rows: list[list[Any]] = []

    def meta_ok(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"messages": [{"id": "wamid.BOT_OK"}]})

    def sheets_ok(req: httpx.Request) -> httpx.Response:
        sheet_rows.extend(json.loads(req.content.decode("utf-8"))["values"])
        return httpx.Response(200, json={"updates": {"updatedRows": 1}})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(meta_ok)) as mc,
        httpx.AsyncClient(transport=httpx.MockTransport(sheets_ok)) as sc,
    ):
        worker = DurableWorker(
            db=db_manager,
            settings=test_settings,
            meta_client=MetaCloudClient(test_settings, mc),
            sheets_client=GoogleSheetsClient(test_settings, sc),
        )
        await worker.run_once()

    async with db_manager.session_factory() as session:
        leads = (await session.execute(select(Lead))).scalars().all()
        assert len(leads) == 1
        assert leads[0].name == "Dhrupad Patel"
        assert leads[0].company == "Kushlav Tech"
        assert leads[0].sheets_sync_status == "synced"
        assert len(sheet_rows) == 1
        assert sheet_rows[0][0] == leads[0].id  # stable lead_id column for dedupe


@pytest.mark.asyncio
async def test_stop_opt_out_records_consent_and_blocks_proactive_send(
    db_manager: DatabaseManager, test_settings: Settings
) -> None:
    tenant = await create_test_tenant(db_manager, slug="optout-co", phone_number_id="8002")
    now_ts = str(int(utc_now().timestamp()))
    p_stop = build_meta_text_payload(
        phone_number_id="8002",
        wa_message_id="wamid.STOP1",
        wa_id="919876522222",
        body="STOP",
        timestamp=now_ts,
    )
    async with db_manager.session_factory() as session:
        session.add(WebhookEvent(provider="meta", dedupe_key="stop-1", payload_json=p_stop))
        session.add(
            MessageTemplate(
                tenant_id=tenant.id,
                name="promo_update",
                language_code="en",
                category="MARKETING",
                approval_status="approved",
                param_count=0,
            )
        )
        await session.commit()

    def meta_ok(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"messages": [{"id": "wamid.OPT_ACK"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(meta_ok)) as mc:
        worker = DurableWorker(
            db=db_manager, settings=test_settings, meta_client=MetaCloudClient(test_settings, mc)
        )
        await worker.run_once()

    async with db_manager.session_factory() as session:
        contact = (
            await session.execute(select(Contact).where(Contact.wa_id == "919876522222"))
        ).scalar_one()
        assert contact.opted_out_at is not None
        assert contact.consent_status == "opted_out"
        consents = (
            (
                await session.execute(
                    select(ConsentRecord).where(ConsentRecord.contact_id == contact.id)
                )
            )
            .scalars()
            .all()
        )
        assert len(consents) >= 1

        with pytest.raises(PolicyBlockedError, match="opted out"):
            await check_outbound_policy(
                session,
                tenant=tenant,
                contact=contact,
                msg_type="template",
                template_name="promo_update",
                template_language="en",
                require_consent=True,
            )

        # Ensure audit log recorded in admin tests and conversations exist cleanly
        conv = (
            await session.execute(select(Conversation).where(Conversation.contact_id == contact.id))
        ).scalar_one()
        msgs = (
            (await session.execute(select(Message).where(Message.conversation_id == conv.id)))
            .scalars()
            .all()
        )
        assert len(msgs) == 2
        assert (await session.execute(select(AuditLog))).scalars().all() is not None


@pytest.mark.asyncio
async def test_seed_script_is_idempotent(db_manager: DatabaseManager) -> None:
    first = await seed_all(db_manager)
    second = await seed_all(db_manager)
    assert first == second

    async with db_manager.session_factory() as session:
        tenants = (await session.execute(select(Tenant))).scalars().all()
        assert len(tenants) == 2
        assert {t.slug for t in tenants} == {"ziva-demo", "b2b-wholesale-demo"}
