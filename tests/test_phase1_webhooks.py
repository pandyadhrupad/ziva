"""Phase 1 tests: health/ready, webhook verify, raw-body HMAC, size limit, 503, no 429."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import Settings
from app.db.models import WebhookEvent
from app.db.session import DatabaseManager
from app.main import create_app
from tests.conftest import (
    TEST_VERIFY_TOKEN,
    build_meta_text_payload,
    json_bytes,
    sign_meta_body,
)


@pytest.mark.asyncio
async def test_health_and_ready(api_client: AsyncClient) -> None:
    r_health = await api_client.get("/health")
    assert r_health.status_code == 200
    assert r_health.json() == {"status": "ok"}

    r_ready = await api_client.get("/ready")
    assert r_ready.status_code == 200
    assert r_ready.json()["status"] == "ready"


@pytest.mark.asyncio
async def test_get_webhook_verify_token(api_client: AsyncClient) -> None:
    ok = await api_client.get(
        "/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": TEST_VERIFY_TOKEN,
            "hub.challenge": "CHALLENGE_XYZ_123",
        },
    )
    assert ok.status_code == 200
    assert ok.text == "CHALLENGE_XYZ_123"
    assert ok.headers["content-type"].startswith("text/plain")

    bad_token = await api_client.get(
        "/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong-token",
            "hub.challenge": "CHALLENGE_XYZ_123",
        },
    )
    assert bad_token.status_code == 403

    bad_mode = await api_client.get(
        "/webhook",
        params={
            "hub.mode": "unsubscribe",
            "hub.verify_token": TEST_VERIFY_TOKEN,
            "hub.challenge": "CHALLENGE_XYZ_123",
        },
    )
    assert bad_mode.status_code == 403


@pytest.mark.asyncio
async def test_post_webhook_hmac_raw_body_and_persistence(
    api_client: AsyncClient, db_manager: DatabaseManager
) -> None:
    payload = build_meta_text_payload(wa_message_id="wamid.HMAC1")
    # Intentionally include trailing spaces to prove raw-body (not re-serialized JSON) HMAC.
    raw = json_bytes(payload) + b"   "

    # Missing signature -> 403
    r_missing = await api_client.post(
        "/webhook", content=raw, headers={"Content-Type": "application/json"}
    )
    assert r_missing.status_code == 403

    # Tampered signature -> 403
    r_bad = await api_client.post(
        "/webhook",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": sign_meta_body(raw, secret="wrong-secret"),
        },
    )
    assert r_bad.status_code == 403

    # Valid signature over raw bytes -> 200 + persisted row
    r_ok = await api_client.post(
        "/webhook",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": sign_meta_body(raw),
        },
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "accepted"

    # Signature computed over stripped bytes fails (raw body sensitivity)
    r_reformatted = await api_client.post(
        "/webhook",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": sign_meta_body(raw.strip()),
        },
    )
    assert r_reformatted.status_code == 403

    async with db_manager.session_factory() as session:
        rows = (await session.execute(select(WebhookEvent))).scalars().all()
        assert len(rows) == 1
        assert rows[0].status == "pending"


@pytest.mark.asyncio
async def test_post_webhook_oversized_body_rejected(
    api_client: AsyncClient, test_settings: Settings
) -> None:
    oversize = b"a" * (test_settings.max_webhook_body_bytes + 64)
    resp = await api_client.post(
        "/webhook",
        content=oversize,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": sign_meta_body(oversize),
        },
    )
    assert resp.status_code == 413


@pytest.mark.asyncio
async def test_post_webhook_db_failure_returns_503(api_client: AsyncClient) -> None:
    payload = build_meta_text_payload(wa_message_id="wamid.DBFAIL")
    raw = json_bytes(payload)
    with patch("app.api.webhooks.get_db_manager", side_effect=RuntimeError("DB down")):
        resp = await api_client.post(
            "/webhook",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": sign_meta_body(raw),
            },
        )
    assert resp.status_code == 503
    assert "Traceback" not in resp.text
    assert "DB down" not in resp.text


@pytest.mark.asyncio
async def test_valid_signed_webhook_never_429_while_bad_sig_rate_limited(
    api_client: AsyncClient, test_settings: Settings
) -> None:
    # Burst 40 valid signed Meta webhooks (above invalid_sig_rate_limit_per_min=30)
    for i in range(40):
        raw = json_bytes(build_meta_text_payload(wa_message_id=f"wamid.BURST{i}"))
        r = await api_client.post(
            "/webhook",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": sign_meta_body(raw),
            },
        )
        assert r.status_code == 200

    # Invalid signature flood hits HTTP 429
    bad_raw = b'{"test":1}'
    statuses = []
    for _ in range(test_settings.invalid_sig_rate_limit_per_min + 2):
        r = await api_client.post(
            "/webhook",
            content=bad_raw,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": "sha256=" + "0" * 64,
            },
        )
        statuses.append(r.status_code)
    assert 403 in statuses
    assert 429 in statuses


@pytest.mark.asyncio
async def test_post_webhook_ignores_non_whatsapp_and_unhandled_fields(
    api_client: AsyncClient,
) -> None:
    other = json_bytes({"object": "instagram", "entry": []})
    r1 = await api_client.post(
        "/webhook",
        content=other,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": sign_meta_body(other)},
    )
    assert r1.status_code == 200
    assert r1.json()["status"] == "ignored"

    unhandled_field = json_bytes(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "WABA",
                    "changes": [
                        {"field": "account_update", "value": {"event": "DISABLED_UPDATE"}},
                        {
                            "field": "message_template_status_update",
                            "value": {"event": "APPROVED"},
                        },
                    ],
                }
            ],
        }
    )
    r2 = await api_client.post(
        "/webhook",
        content=unhandled_field,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": sign_meta_body(unhandled_field),
        },
    )
    assert r2.status_code == 200


def test_prod_settings_fail_fast_and_docs_disabled() -> None:
    prod_missing = Settings(  # type: ignore[call-arg]
        _env_file=None,
        app_env="prod",
        database_url="postgresql+asyncpg://u:p@h/db",
    )
    assert prod_missing.effective_docs_enabled is False
    with pytest.raises(RuntimeError, match="META_APP_SECRET"):
        prod_missing.validate_startup_secrets(has_platform_key_in_db=False)

    prod_sqlite = Settings(  # type: ignore[call-arg]
        _env_file=None,
        app_env="prod",
        database_url="sqlite+aiosqlite:///./bad.db",
        meta_app_secret="s",
        meta_verify_token="v",
        token_encryption_keys="k",
        admin_api_key="a",
    )
    with pytest.raises(RuntimeError, match="PostgreSQL"):
        prod_sqlite.validate_startup_secrets(has_platform_key_in_db=True)

    app_prod = create_app(settings=prod_sqlite)
    assert app_prod.docs_url is None
    assert app_prod.openapi_url is None
