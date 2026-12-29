"""Separately executable durable inbox/outbox worker (SQLite & PostgreSQL)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import timedelta
from typing import Any, cast

from sqlalchemy import and_, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.llm_client import LLMClient
from app.adapters.meta_client import MetaCloudClient
from app.adapters.sheets_client import GoogleSheetsClient, sync_lead_to_sheets
from app.core.config import Settings, get_settings
from app.core.datetime_utils import utc_now
from app.core.errors import CredentialUnavailableError, PolicyBlockedError
from app.core.logging import correlation_id_var, redact_string
from app.db.models import Contact, Conversation, Message, OutboxEvent, Tenant, WebhookEvent
from app.db.session import DatabaseManager, get_db_manager
from app.services.flow_service import process_flow_webhook_event
from app.services.inbound_router import process_meta_webhook_event
from app.services.outbound_policy import (
    apply_meta_send_result,
    check_outbound_policy,
    dispatch_meta_payload,
    resolve_tenant_access_token,
)

logger = logging.getLogger(__name__)


def _backoff_seconds(attempt_count: int, base_seconds: int) -> int:
    return int(base_seconds * (2 ** min(max(attempt_count - 1, 0), 6)))


async def _claim_webhook_event(
    db: DatabaseManager,
    settings: Settings,
) -> tuple[str, str, dict[str, Any], int] | None:
    """Claim one due webhook_events row with dialect-aware locking."""
    now = utc_now()
    lease_until = now + timedelta(seconds=settings.worker_lease_seconds)

    async with db.session_factory() as session:
        due_clause = or_(
            and_(
                WebhookEvent.status.in_(["pending", "failed"]),
                or_(WebhookEvent.next_retry_at.is_(None), WebhookEvent.next_retry_at <= now),
            ),
            and_(
                WebhookEvent.status == "processing",
                WebhookEvent.lease_until.is_not(None),
                WebhookEvent.lease_until < now,
            ),
        )

        if db.dialect_name == "postgresql":
            stmt = (
                select(WebhookEvent)
                .where(due_clause)
                .order_by(WebhookEvent.created_at.asc())
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            row.status = "processing"
            row.lease_until = lease_until
            row.attempt_count += 1
            await session.commit()
            return row.id, row.provider, dict(row.payload_json), row.attempt_count

        # SQLite atomic conditional claim
        candidate_ids = (
            (
                await session.execute(
                    select(WebhookEvent.id)
                    .where(due_clause)
                    .order_by(WebhookEvent.created_at.asc())
                    .limit(settings.worker_batch_size)
                )
            )
            .scalars()
            .all()
        )
        for cid in candidate_ids:
            upd = (
                update(WebhookEvent)
                .where(WebhookEvent.id == cid, due_clause)
                .values(
                    status="processing",
                    lease_until=lease_until,
                    attempt_count=WebhookEvent.attempt_count + 1,
                )
            )
            res = cast(CursorResult[Any], await session.execute(upd))
            if res.rowcount == 1:
                await session.commit()
                claimed = (
                    await session.execute(select(WebhookEvent).where(WebhookEvent.id == cid))
                ).scalar_one()
                return (
                    claimed.id,
                    claimed.provider,
                    dict(claimed.payload_json),
                    claimed.attempt_count,
                )
        await session.rollback()
        return None


async def _claim_outbox_event(
    db: DatabaseManager,
    settings: Settings,
) -> tuple[str, str, str, dict[str, Any], int] | None:
    """Claim one due outbox_events row with dialect-aware locking."""
    now = utc_now()
    lease_until = now + timedelta(seconds=settings.worker_lease_seconds)

    async with db.session_factory() as session:
        due_clause = or_(
            and_(
                OutboxEvent.status.in_(["pending", "failed"]),
                or_(OutboxEvent.next_retry_at.is_(None), OutboxEvent.next_retry_at <= now),
            ),
            and_(
                OutboxEvent.status == "processing",
                OutboxEvent.lease_until.is_not(None),
                OutboxEvent.lease_until < now,
            ),
        )

        if db.dialect_name == "postgresql":
            stmt = (
                select(OutboxEvent)
                .where(due_clause)
                .order_by(OutboxEvent.created_at.asc())
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            row.status = "processing"
            row.lease_until = lease_until
            row.attempt_count += 1
            await session.commit()
            return row.id, row.tenant_id, row.event_type, dict(row.payload_json), row.attempt_count

        candidate_ids = (
            (
                await session.execute(
                    select(OutboxEvent.id)
                    .where(due_clause)
                    .order_by(OutboxEvent.created_at.asc())
                    .limit(settings.worker_batch_size)
                )
            )
            .scalars()
            .all()
        )
        for cid in candidate_ids:
            upd = (
                update(OutboxEvent)
                .where(OutboxEvent.id == cid, due_clause)
                .values(
                    status="processing",
                    lease_until=lease_until,
                    attempt_count=OutboxEvent.attempt_count + 1,
                )
            )
            res = cast(CursorResult[Any], await session.execute(upd))
            if res.rowcount == 1:
                await session.commit()
                claimed = (
                    await session.execute(select(OutboxEvent).where(OutboxEvent.id == cid))
                ).scalar_one()
                return (
                    claimed.id,
                    claimed.tenant_id,
                    claimed.event_type,
                    dict(claimed.payload_json),
                    claimed.attempt_count,
                )
        await session.rollback()
        return None


async def _handle_send_whatsapp_outbox(
    session: AsyncSession,
    *,
    settings: Settings,
    meta_client: MetaCloudClient,
    tenant_id: str,
    payload: dict[str, Any],
) -> tuple[str, str | None, str | None]:
    """Dispatch a send_whatsapp_message outbox row.

    Returns (final_outbox_status, error_message, wa_message_id).
    """
    message_id = payload.get("message_id")
    msg_type = str(payload.get("msg_type", "text"))

    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        logger.info(
            "Outbox message moved to dead_letter (tenant_not_found)",
            extra={"tenant_id": tenant_id, "message_id": message_id},
        )
        return "dead_letter", "tenant_not_found", None

    message = (
        await session.execute(select(Message).where(Message.id == message_id))
    ).scalar_one_or_none()
    if message is None:
        logger.info(
            "Skipped outbox message (message deleted)",
            extra={"tenant_id": tenant_id, "message_id": message_id},
        )
        return "processed", None, None  # Deleted (e.g. DPDP erasure); do not resend.

    if message.delivery_status in ("accepted", "delivered", "read", "outcome_unknown"):
        logger.info(
            "Skipped outbox message (already finalized)",
            extra={
                "tenant_id": tenant_id,
                "message_id": message.id,
                "delivery_status": message.delivery_status,
                "wa_message_id": message.wa_message_id,
            },
        )
        return "processed", None, message.wa_message_id

    conversation = (
        await session.execute(
            select(Conversation).where(Conversation.id == message.conversation_id)
        )
    ).scalar_one_or_none()
    contact: Contact | None = None
    if conversation is not None:
        contact = (
            await session.execute(select(Contact).where(Contact.id == conversation.contact_id))
        ).scalar_one_or_none()

    # Re-check ai_paused immediately before emitting automated replies (Phase 3 Pause Lock).
    if (
        conversation is not None
        and conversation.ai_paused
        and message.sender_type == "bot"
        and not payload.get("allow_when_paused", False)
    ):
        message.delivery_status = "failed"
        message.error_code = "ai_paused"
        message.error_detail = "Suppressed because conversation AI Pause Lock is active."
        logger.info(
            "Skipped outbox message due to ai_paused",
            extra={
                "tenant_id": tenant_id,
                "message_id": message.id,
                "conversation_id": conversation.id,
                "reason": "ai_paused",
            },
        )
        return "processed", "suppressed_ai_paused", None

    try:
        await check_outbound_policy(
            session,
            tenant=tenant,
            contact=contact,
            msg_type=msg_type,
            template_name=payload.get("template_name"),
            template_language=str(payload.get("language_code", "en")),
            require_consent=bool(payload.get("require_consent", False)),
        )
        access_token = resolve_tenant_access_token(tenant, settings)
    except (PolicyBlockedError, CredentialUnavailableError) as exc:
        message.delivery_status = "failed"
        message.error_code = exc.code
        message.error_detail = exc.message
        logger.info(
            "Skipped outbox message",
            extra={
                "tenant_id": tenant_id,
                "message_id": message.id,
                "reason": exc.code,
            },
        )
        return "dead_letter", exc.code, None

    wa_id = contact.wa_id if contact else payload.get("wa_id")
    bsuid = contact.bsuid if contact else payload.get("bsuid")
    if not wa_id and not bsuid:
        message.delivery_status = "failed"
        message.error_code = "missing_recipient"
        logger.info(
            "Outbox message moved to dead_letter (missing_recipient)",
            extra={"tenant_id": tenant_id, "message_id": message.id},
        )
        return "dead_letter", "missing_recipient", None

    message.delivery_status = "sending"
    await session.flush()

    result = await dispatch_meta_payload(
        meta_client=meta_client,
        tenant=tenant,
        access_token=access_token,
        wa_id=wa_id,
        bsuid=bsuid,
        msg_type=msg_type,
        payload=payload,
    )
    await apply_meta_send_result(session, tenant=tenant, message=message, result=result)

    if result.outcome == "accepted":
        return "processed", None, result.wa_message_id
    if result.outcome == "outcome_unknown":
        return "outcome_unknown", result.error_code or "uncertain_transport", None
    if result.outcome in ("auth_error", "permanent_error"):
        return "dead_letter", result.error_code or result.outcome, None
    return "retry", result.error_detail or "retryable_error", None


class DurableWorker:
    """Processes durable webhook_events and outbox_events in isolated DB sessions."""

    def __init__(
        self,
        *,
        db: DatabaseManager | None = None,
        settings: Settings | None = None,
        meta_client: MetaCloudClient | None = None,
        sheets_client: GoogleSheetsClient | None = None,
        llm_client: LLMClient | None = None,
    ) -> None:
        self.db = db or get_db_manager()
        self.settings = settings or get_settings()
        self.meta_client = meta_client or MetaCloudClient(self.settings)
        self.sheets_client = sheets_client or GoogleSheetsClient(self.settings)
        self.llm_client = llm_client

    async def process_one_webhook(self) -> bool:
        claimed = await _claim_webhook_event(self.db, self.settings)
        if claimed is None:
            return False
        event_id, provider, payload, attempts = claimed
        token = correlation_id_var.set(f"wh:{event_id}")
        try:
            logger.info(
                "Claimed webhook event",
                extra={"event_id": event_id, "provider": provider, "attempt_count": attempts},
            )
            if payload.get("scrubbed") is True:
                logger.info(
                    "Skipped scrubbed webhook event",
                    extra={"event_id": event_id, "provider": provider},
                )
                await self._finalize_webhook(event_id, "processed", None, attempts)
                return True

            async with self.db.session_factory() as session:
                if provider == "meta":
                    await process_meta_webhook_event(
                        session,
                        payload,
                        settings=self.settings,
                        llm_client=self.llm_client,
                        meta_client=self.meta_client,
                        dialect_name=self.db.dialect_name,
                    )
                elif provider in ("razorpay", "shopify", "stripe", "custom"):
                    await process_flow_webhook_event(
                        session,
                        payload=payload,
                        settings=self.settings,
                        meta_client=self.meta_client,
                    )
                else:
                    logger.info(
                        "Skipping unhandled webhook provider",
                        extra={"provider": provider},
                    )
                await session.commit()
            await self._finalize_webhook(event_id, "processed", None, attempts)
            logger.info(
                "Processed webhook event",
                extra={
                    "event_id": event_id,
                    "provider": provider,
                    "status": "processed",
                    "attempt_count": attempts,
                },
            )
        except Exception as exc:
            logger.exception("Webhook event processing failed", extra={"event_id": event_id})
            status = "dead_letter" if attempts >= self.settings.worker_max_attempts else "failed"
            await self._finalize_webhook(event_id, status, redact_string(str(exc))[:500], attempts)
            logger.info(
                "Webhook event transitioned after failure",
                extra={
                    "event_id": event_id,
                    "provider": provider,
                    "status": status,
                    "attempt_count": attempts,
                },
            )
        finally:
            correlation_id_var.reset(token)
        return True

    async def _finalize_webhook(
        self, event_id: str, status: str, error: str | None, attempts: int
    ) -> None:
        now = utc_now()
        next_retry = None
        processed_at = None
        if status == "processed":
            processed_at = now
        elif status == "failed":
            next_retry = now + timedelta(
                seconds=_backoff_seconds(attempts, self.settings.worker_retry_base_seconds)
            )
        async with self.db.session_factory() as session:
            await session.execute(
                update(WebhookEvent)
                .where(WebhookEvent.id == event_id)
                .values(
                    status=status,
                    lease_until=None,
                    next_retry_at=next_retry,
                    last_error=error,
                    processed_at=processed_at,
                )
            )
            await session.commit()

    async def process_one_outbox(self) -> bool:
        claimed = await _claim_outbox_event(self.db, self.settings)
        if claimed is None:
            return False
        event_id, tenant_id, event_type, payload, attempts = claimed
        token = correlation_id_var.set(f"ob:{event_id}")
        try:
            logger.info(
                "Claimed outbox event",
                extra={
                    "event_id": event_id,
                    "tenant_id": tenant_id,
                    "event_type": event_type,
                    "attempt_count": attempts,
                },
            )
            if payload.get("scrubbed") is True:
                logger.info(
                    "Skipped scrubbed outbox event",
                    extra={
                        "event_id": event_id,
                        "tenant_id": tenant_id,
                        "event_type": event_type,
                    },
                )
                await self._finalize_outbox(event_id, "processed", None, attempts)
                return True

            wa_message_id: str | None = None
            async with self.db.session_factory() as session:
                if event_type == "send_whatsapp_message":
                    outcome, err, wa_message_id = await _handle_send_whatsapp_outbox(
                        session,
                        settings=self.settings,
                        meta_client=self.meta_client,
                        tenant_id=tenant_id,
                        payload=payload,
                    )
                elif event_type == "sync_lead_to_sheets":
                    outcome, err = await sync_lead_to_sheets(
                        session,
                        lead_id=str(payload["lead_id"]),
                        sheets_client=self.sheets_client,
                        retry_base_seconds=self.settings.worker_retry_base_seconds,
                    )
                else:
                    outcome, err = "dead_letter", f"unsupported_event_type:{event_type}"
                await session.commit()

            if outcome == "retry":
                final_status = (
                    "dead_letter" if attempts >= self.settings.worker_max_attempts else "failed"
                )
                await self._finalize_outbox(event_id, final_status, err, attempts)
                if final_status == "dead_letter":
                    logger.info(
                        "Outbox event moved to dead_letter",
                        extra={
                            "event_id": event_id,
                            "tenant_id": tenant_id,
                            "event_type": event_type,
                            "attempt_count": attempts,
                            "reason": err,
                        },
                    )
                else:
                    delay = _backoff_seconds(attempts, self.settings.worker_retry_base_seconds)
                    logger.info(
                        "Outbox event scheduled for retry",
                        extra={
                            "event_id": event_id,
                            "tenant_id": tenant_id,
                            "event_type": event_type,
                            "attempt_count": attempts,
                            "retry_in_seconds": delay,
                            "reason": err,
                        },
                    )
            else:
                await self._finalize_outbox(event_id, outcome, err, attempts)
                if outcome == "processed":
                    logger.info(
                        "Outbox event processed",
                        extra={
                            "event_id": event_id,
                            "tenant_id": tenant_id,
                            "event_type": event_type,
                            "wa_message_id": wa_message_id,
                            "detail": err,
                        },
                    )
                elif outcome == "dead_letter":
                    logger.info(
                        "Outbox event moved to dead_letter",
                        extra={
                            "event_id": event_id,
                            "tenant_id": tenant_id,
                            "event_type": event_type,
                            "attempt_count": attempts,
                            "reason": err,
                        },
                    )
                else:
                    logger.info(
                        "Outbox event finalized",
                        extra={
                            "event_id": event_id,
                            "tenant_id": tenant_id,
                            "event_type": event_type,
                            "status": outcome,
                            "reason": err,
                        },
                    )
        except Exception as exc:
            logger.exception("Outbox event processing failed", extra={"event_id": event_id})
            status = "dead_letter" if attempts >= self.settings.worker_max_attempts else "failed"
            await self._finalize_outbox(event_id, status, redact_string(str(exc))[:500], attempts)
            logger.info(
                "Outbox event transitioned after exception",
                extra={
                    "event_id": event_id,
                    "tenant_id": tenant_id,
                    "event_type": event_type,
                    "status": status,
                    "attempt_count": attempts,
                },
            )
        finally:
            correlation_id_var.reset(token)
        return True

    async def _finalize_outbox(
        self, event_id: str, status: str, error: str | None, attempts: int
    ) -> None:
        now = utc_now()
        next_retry = None
        processed_at = None
        if status == "processed":
            processed_at = now
        elif status == "failed":
            next_retry = now + timedelta(
                seconds=_backoff_seconds(attempts, self.settings.worker_retry_base_seconds)
            )
        async with self.db.session_factory() as session:
            await session.execute(
                update(OutboxEvent)
                .where(OutboxEvent.id == event_id)
                .values(
                    status=status,
                    lease_until=None,
                    next_retry_at=next_retry,
                    last_error=error,
                    processed_at=processed_at,
                )
            )
            await session.commit()

    async def run_once(self) -> dict[str, int]:
        """Drain currently due webhook and outbox events once and return counts."""
        webhooks = 0
        outbox = 0
        while await self.process_one_webhook():
            webhooks += 1
        while await self.process_one_outbox():
            outbox += 1
        return {"webhooks": webhooks, "outbox": outbox}

    async def run_loop(self, stop_event: asyncio.Event | None = None) -> None:
        """Continuously poll durable inbox/outbox tables until stopped."""
        logger.info(
            "Durable worker loop started",
            extra={
                "dialect": self.db.dialect_name,
                "poll_interval_seconds": self.settings.worker_poll_interval_seconds,
            },
        )
        while stop_event is None or not stop_event.is_set():
            did_work = False
            try:
                if await self.process_one_webhook():
                    did_work = True
                if await self.process_one_outbox():
                    did_work = True
            except Exception:
                logger.exception("Unexpected error in worker loop iteration")
            if not did_work:
                if stop_event is None:
                    await asyncio.sleep(self.settings.worker_poll_interval_seconds)
                else:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            stop_event.wait(),
                            timeout=self.settings.worker_poll_interval_seconds,
                        )
        logger.info("Durable worker loop stopped")
