"""Shared pytest fixtures for ziva-api (SQLite default + TEST_DATABASE_URL parity)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.config import Settings, clear_settings_cache
from app.core.crypto import TokenCipher
from app.core.rate_limit import edge_rate_limiter
from app.db.base import Base
from app.db.models import Tenant
from app.db.session import DatabaseManager, set_db_manager
from app.main import create_app

TEST_FERNET_KEY = Fernet.generate_key().decode("ascii")
TEST_APP_SECRET = "test-meta-app-secret-0123456789"
TEST_VERIFY_TOKEN = "test-verify-token-9876543210"
TEST_ADMIN_KEY = "test-bootstrap-admin-key-abcdefghijklmnopqrstuvwxyz"


def sign_meta_body(raw_body: bytes, secret: str = TEST_APP_SECRET) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def build_meta_text_payload(
    *,
    phone_number_id: str = "100000000000001",
    wa_message_id: str = "wamid.TEST001",
    wa_id: str | None = "919876543210",
    bsuid: str | None = None,
    parent_user_id: str | None = None,
    username: str | None = None,
    profile_name: str | None = "Test Customer",
    body: str = "Hello",
    timestamp: str = "1735400000",
) -> dict[str, Any]:
    contact_obj: dict[str, Any] = {"profile": {}}
    if wa_id is not None:
        contact_obj["wa_id"] = wa_id
    if bsuid is not None:
        contact_obj["user_id"] = bsuid
    if parent_user_id is not None:
        contact_obj["parent_user_id"] = parent_user_id
    if username is not None:
        contact_obj["profile"]["username"] = username
    if profile_name is not None:
        contact_obj["profile"]["name"] = profile_name

    msg_obj: dict[str, Any] = {
        "id": wa_message_id,
        "timestamp": timestamp,
        "type": "text",
        "text": {"body": body},
    }
    if wa_id is not None:
        msg_obj["from"] = wa_id
    if bsuid is not None:
        msg_obj["from_user_id"] = bsuid
    if parent_user_id is not None:
        msg_obj["from_parent_user_id"] = parent_user_id

    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA_TEST",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": phone_number_id},
                            "contacts": [contact_obj],
                            "messages": [msg_obj],
                        },
                    }
                ],
            }
        ],
    }


def json_bytes(data: dict[str, Any]) -> bytes:
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


@pytest.fixture
def test_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    db_url = (
        os.getenv("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}"
    )
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("META_APP_SECRET", TEST_APP_SECRET)
    monkeypatch.setenv("META_VERIFY_TOKEN", TEST_VERIFY_TOKEN)
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEYS", TEST_FERNET_KEY)
    monkeypatch.setenv("ADMIN_API_KEY", TEST_ADMIN_KEY)
    monkeypatch.setenv("META_GRAPH_API_VERSION", "v27.0")
    monkeypatch.setenv("ALLOW_DEV_TOKEN_FALLBACK", "false")
    clear_settings_cache()
    return Settings(
        app_env="test",
        database_url=db_url,
        meta_app_secret=TEST_APP_SECRET,
        meta_verify_token=TEST_VERIFY_TOKEN,
        token_encryption_keys=TEST_FERNET_KEY,
        admin_api_key=TEST_ADMIN_KEY,
        meta_graph_api_version="v27.0",
        allow_dev_token_fallback=False,
        worker_retry_base_seconds=1,
    )


@pytest_asyncio.fixture
async def db_manager(test_settings: Settings) -> AsyncIterator[DatabaseManager]:
    await edge_rate_limiter.reset()
    mgr = DatabaseManager(test_settings)
    async with mgr.engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    set_db_manager(mgr)
    try:
        yield mgr
    finally:
        set_db_manager(None)
        await mgr.dispose()
        clear_settings_cache()


@pytest_asyncio.fixture
async def api_client(
    test_settings: Settings, db_manager: DatabaseManager
) -> AsyncIterator[AsyncClient]:
    app = create_app(settings=test_settings, db_manager=db_manager)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


@pytest_asyncio.fixture
async def cipher() -> TokenCipher:
    return TokenCipher([TEST_FERNET_KEY])


async def create_test_tenant(
    db_manager: DatabaseManager,
    *,
    slug: str = "tenant-a",
    name: str = "Tenant A",
    phone_number_id: str = "100000000000001",
    access_token: str | None = "EAATESTTOKEN_TENANT_A_1234567890",
    enabled_features: dict[str, bool] | None = None,
    plan_code: str = "ai",
    **kwargs: Any,
) -> Tenant:
    enc_token = TokenCipher([TEST_FERNET_KEY]).encrypt(access_token) if access_token else None
    async with db_manager.session_factory() as session:
        tenant = Tenant(
            slug=slug,
            name=name,
            plan_code=plan_code,
            enabled_features_json=enabled_features or {"desk": True, "ai": True, "flow": True},
            phone_number_id=phone_number_id,
            access_token_encrypted=enc_token,
            **kwargs,
        )
        session.add(tenant)
        await session.commit()
        await session.refresh(tenant)
        return tenant


async def get_sqlite_pragma(db_manager: DatabaseManager, pragma: str) -> Any:
    async with db_manager.session_factory() as session:
        res = await session.execute(text(f"PRAGMA {pragma}"))
        return res.scalar_one()
