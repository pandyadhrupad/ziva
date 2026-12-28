"""Tests for v2 worker INFO observability, local token-health reset CLI, and replay safety."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.adapters.meta_client import (
    CREDENTIAL_STATE_DEGRADED,
    CREDENTIAL_STATE_HEALTHY,
    MetaCloudClient,
)
from app.core.config import Settings
from app.core.datetime_utils import utc_now
from app.core.logging import JsonLogFormatter
from app.db.models import AuditLog, Contact, Conversation, Message, OutboxEvent, Tenant
from app.db.session import DatabaseManager
from app.services.outbound_policy import enqueue_outbound_message
from app.worker.runner import DurableWorker
from scripts.reset_tenant_health import ResetNotAllowedError, ensure_local_only, reset_tenant_health
from tests.conftest import create_test_tenant


class _JsonCaptureHandler(logging.Handler):
    """Formats records with JsonLogFormatter at emit time while correlation_id_var is bound."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self._formatter = JsonLogFormatter()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self._formatter.format(record))


@contextmanager
def _capture_json_logs() -> Iterator[list[str]]:
    root = logging.getLogger()
    prev_level = root.level
    handler = _JsonCaptureHandler()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    try:
        yield handler.lines
    finally:
        root.removeHandler(handler)
        root.setLevel(prev_level)


async def _seed_pending_text(
    db_manager: DatabaseManager,
    *,
    tenant_id: str,
    wa_id: str,
    idem_key: str,
) -> tuple[str, str]:
    async with db_manager.session_factory() as session:
        contact = Contact(tenant_id=tenant_id, wa_id=wa_id, last_inbound_at=utc_now())
        session.add(contact)
        await session.flush()
        conv = Conversation(tenant_id=tenant_id, contact_id=contact.id, state="menu")
        session.add(conv)
        await session.flush()
        msg, outbox = await enqueue_outbound_message(
            session,
            tenant_id=tenant_id,
            conversation_id=conv.id,
            idempotency_key=idem_key,
            msg_type="text",
            body="Hello smoke test",
            payload={"body": "Hello smoke test"},
        )
        await session.commit()
        return msg.id, outbox.id


@pytest.mark.asyncio
async def test_worker_logs_info_when_skipped_due_to_token_degraded_without_secrets(
    db_manager: DatabaseManager,
    test_settings: Settings,
) -> None:
    secret_token = "EAASUPERSECRETTOKEN_DO_NOT_LOG_1234567890"
    tenant = await create_test_tenant(
        db_manager,
        slug="degraded-obs",
        phone_number_id="1541592675705139",
        access_token=secret_token,
        token_health_status=CREDENTIAL_STATE_DEGRADED,
    )
    _, outbox_id = await _seed_pending_text(
        db_manager,
        tenant_id=tenant.id,
        wa_id="919800099001",
        idem_key="obs:degraded:1",
    )

    with _capture_json_logs() as lines:
        worker = DurableWorker(db=db_manager, settings=test_settings)
        drained = await worker.run_once()

    assert drained["outbox"] == 1
    stdout_logs = "\n".join(lines)

    assert "Claimed outbox event" in stdout_logs
    assert "tenant_token_degraded" in stdout_logs
    assert "Outbox event moved to dead_letter" in stdout_logs
    assert tenant.id in stdout_logs
    assert f'"correlation_id": "ob:{outbox_id}"' in stdout_logs
    assert secret_token not in stdout_logs
    assert "919800099001" not in stdout_logs


@pytest.mark.asyncio
async def test_worker_logs_accepted_with_wa_message_id_and_promotes_health(
    db_manager: DatabaseManager,
    test_settings: Settings,
) -> None:
    secret_token = "EAASUPERSECRETTOKEN_ACCEPTED_9876543210"
    tenant = await create_test_tenant(
        db_manager,
        slug="accepted-obs",
        phone_number_id="1541592675705140",
        access_token=secret_token,
        token_health_status="unknown",
    )
    msg_id, outbox_id = await _seed_pending_text(
        db_manager,
        tenant_id=tenant.id,
        wa_id="919800099002",
        idem_key="obs:accepted:1",
    )

    def ok_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"messages": [{"id": "wamid.OBS_OK_42"}]})

    with _capture_json_logs() as lines:
        async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as hc:
            worker = DurableWorker(
                db=db_manager,
                settings=test_settings,
                meta_client=MetaCloudClient(test_settings, hc),
            )
            await worker.run_once()

    stdout_logs = "\n".join(lines)
    assert "Claimed outbox event" in stdout_logs
    assert "Meta outbound message accepted" in stdout_logs
    assert "Outbox event processed" in stdout_logs
    assert "wamid.OBS_OK_42" in stdout_logs
    assert tenant.id in stdout_logs
    assert f'"correlation_id": "ob:{outbox_id}"' in stdout_logs
    assert secret_token not in stdout_logs

    async with db_manager.session_factory() as session:
        t_after = (await session.execute(select(Tenant).where(Tenant.id == tenant.id))).scalar_one()
        m_after = (await session.execute(select(Message).where(Message.id == msg_id))).scalar_one()
        assert t_after.token_health_status == CREDENTIAL_STATE_HEALTHY
        assert m_after.wa_message_id == "wamid.OBS_OK_42"


@pytest.mark.asyncio
async def test_worker_logs_retry_and_dead_letter_transitions(
    db_manager: DatabaseManager,
    test_settings: Settings,
) -> None:
    test_settings.worker_max_attempts = 2
    tenant = await create_test_tenant(
        db_manager,
        slug="retry-obs",
        phone_number_id="1541592675705141",
    )
    _, outbox_id = await _seed_pending_text(
        db_manager,
        tenant_id=tenant.id,
        wa_id="919800099003",
        idem_key="obs:retry:1",
    )

    def fail_connect(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=req)

    with _capture_json_logs() as lines:
        async with httpx.AsyncClient(transport=httpx.MockTransport(fail_connect)) as hc:
            worker = DurableWorker(
                db=db_manager,
                settings=test_settings,
                meta_client=MetaCloudClient(test_settings, hc),
            )
            await worker.run_once()
            async with db_manager.session_factory() as session:
                ob = (
                    await session.execute(select(OutboxEvent).where(OutboxEvent.id == outbox_id))
                ).scalar_one()
                ob.next_retry_at = utc_now() - timedelta(seconds=1)
                await session.commit()
            await worker.run_once()

    stdout_logs = "\n".join(lines)
    assert "Outbox event scheduled for retry" in stdout_logs
    assert "Outbox event moved to dead_letter" in stdout_logs
    assert tenant.id in stdout_logs
    assert f'"correlation_id": "ob:{outbox_id}"' in stdout_logs


def test_smoke_replay_script_exists() -> None:
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "smoke_replay.ps1"
    assert script_path.is_file()
    assert os.path.getsize(script_path) > 500


def test_reset_tenant_health_strictly_gated_outside_local_and_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("K_SERVICE", raising=False)
    for bad_env in ("staging", "prod"):
        with pytest.raises(ResetNotAllowedError, match="Refusing"):
            ensure_local_only(Settings(app_env=bad_env))

    monkeypatch.setenv("K_SERVICE", "ziva-api")
    with pytest.raises(ResetNotAllowedError, match="Cloud Run"):
        ensure_local_only(Settings(app_env="local"))
    monkeypatch.delenv("K_SERVICE", raising=False)


@pytest.mark.asyncio
async def test_reset_tenant_health_clears_degraded_and_paused_with_audit(
    db_manager: DatabaseManager,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("K_SERVICE", raising=False)
    tenant = await create_test_tenant(
        db_manager,
        slug="ziva-demo-reset",
        phone_number_id="1541592675705142",
        token_health_status=CREDENTIAL_STATE_DEGRADED,
        outbound_paused_reason="meta_131031",
    )

    dry = await reset_tenant_health(
        db_manager,
        settings=test_settings,
        slug=tenant.slug,
        dry_run=True,
    )
    assert dry["status"] == "dry_run"
    assert dry["before"]["token_health_status"] == CREDENTIAL_STATE_DEGRADED
    assert dry["before"]["outbound_paused_reason"] == "meta_131031"

    # Dry run leaves DB unchanged
    async with db_manager.session_factory() as session:
        t_dry = (await session.execute(select(Tenant).where(Tenant.id == tenant.id))).scalar_one()
        assert t_dry.token_health_status == CREDENTIAL_STATE_DEGRADED
        assert t_dry.outbound_paused_reason == "meta_131031"

    res = await reset_tenant_health(
        db_manager,
        settings=test_settings,
        tenant_id=tenant.id,
        target_status="unknown",
    )
    assert res["status"] == "reset"
    assert res["after"] == {"token_health_status": "unknown", "outbound_paused_reason": None}

    async with db_manager.session_factory() as session:
        t_after = (await session.execute(select(Tenant).where(Tenant.id == tenant.id))).scalar_one()
        assert t_after.token_health_status == "unknown"
        assert t_after.outbound_paused_reason is None
        audits: list[Any] = list(
            (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.tenant_id == tenant.id,
                        AuditLog.action == "tenant_health_reset_local",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(audits) == 1
