"""Monotonic WhatsApp delivery status processor and Meta error hygiene."""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.meta_client import (
    CREDENTIAL_STATE_DEGRADED,
    META_ERR_ACCOUNT_LOCKED,
    META_ERR_CODE_190,
    META_ERR_PAYMENT_ELIGIBILITY,
    RECOGNIZED_META_ERRORS,
)
from app.core.datetime_utils import ensure_utc
from app.db.models import AuditLog, Message, Tenant
from app.services.inbound_parser import ParsedStatusUpdate

logger = logging.getLogger(__name__)

_STATUS_NORMALIZE = {
    "sent": "accepted",
    "accepted": "accepted",
    "delivered": "delivered",
    "read": "read",
    "failed": "failed",
}

_STATUS_RANK = {
    "pending": 0,
    "sending": 1,
    "accepted": 2,
    "outcome_unknown": 2,
    "delivered": 3,
    "read": 4,
}


async def process_status_update(
    session: AsyncSession,
    status: ParsedStatusUpdate,
) -> str:
    """Apply a Meta statuses[] update monotonically.

    Returns one of: 'updated', 'ignored_orphaned', 'ignored_regression', 'ignored_unknown'.
    """
    mapped_status = _STATUS_NORMALIZE.get(status.status)
    if mapped_status is None:
        return "ignored_unknown"

    stmt = select(Message).where(Message.wa_message_id == status.wa_message_id)
    message = (await session.execute(stmt)).scalar_one_or_none()
    if message is None:
        # Orphaned status (e.g., arrived before outbound commit); ignore safely.
        logger.info("Ignoring orphaned status update (message not found)")
        return "ignored_orphaned"

    incoming_ts = ensure_utc(status.status_timestamp)
    current_ts = ensure_utc(message.status_timestamp)
    current_status = message.delivery_status

    if mapped_status == "failed":
        # Always preserve failed state and error metadata.
        message.delivery_status = "failed"
        message.error_code = status.error_code or message.error_code
        message.error_detail = status.error_detail or message.error_detail
        if incoming_ts is not None and (current_ts is None or incoming_ts >= current_ts):
            message.status_timestamp = incoming_ts
        await _handle_tenant_error_actions(session, message.tenant_id, status.error_code)
        return "updated"

    # Never overwrite a recorded failed status with a stale sent/delivered event.
    if current_status == "failed":
        return "ignored_regression"

    current_rank = _STATUS_RANK.get(current_status, 0)
    incoming_rank = _STATUS_RANK.get(mapped_status, 0)

    if incoming_rank < current_rank:
        return "ignored_regression"

    if incoming_rank == current_rank and current_ts and incoming_ts and incoming_ts < current_ts:
        return "ignored_regression"

    message.delivery_status = mapped_status
    if incoming_ts is not None:
        message.status_timestamp = incoming_ts
    return "updated"


async def _handle_tenant_error_actions(
    session: AsyncSession,
    tenant_id: str,
    error_code: str | None,
) -> None:
    if not error_code or error_code not in RECOGNIZED_META_ERRORS:
        return

    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        return

    detail = RECOGNIZED_META_ERRORS[error_code]
    if error_code == META_ERR_ACCOUNT_LOCKED:
        tenant.outbound_paused_reason = f"meta_{META_ERR_ACCOUNT_LOCKED}"
    elif error_code == META_ERR_CODE_190:
        tenant.token_health_status = CREDENTIAL_STATE_DEGRADED

    logger.warning(
        "Handled Meta status error code",
        extra={"tenant_slug": tenant.slug, "error_code": error_code},
    )

    if error_code in (META_ERR_ACCOUNT_LOCKED, META_ERR_PAYMENT_ELIGIBILITY, META_ERR_CODE_190):
        session.add(
            AuditLog(
                tenant_id=tenant.id,
                actor_type="system",
                actor_id="meta_status_handler",
                action=f"meta_error_{error_code}",
                resource_type="tenant",
                resource_id=tenant.id,
                metadata_json={"error_code": error_code, "note": detail},
            )
        )
