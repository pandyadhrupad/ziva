"""Complete tenant-scoped contact data deletion with non-PII tombstones and receipt."""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import anonymize_hash
from app.core.datetime_utils import utc_now
from app.db.models import (
    AuditLog,
    Contact,
    Conversation,
    FlowEvent,
    Invoice,
    NotificationAttempt,
    OutboxEvent,
    WebhookEvent,
)

SCRUBBED_PAYLOAD: dict[str, Any] = {"scrubbed": True}


def _contains_any_identifier(obj: Any, needles: set[str]) -> bool:
    if not needles:
        return False
    blob = json.dumps(obj, ensure_ascii=False)
    return any(n in blob for n in needles)


async def delete_tenant_contact_data(
    session: AsyncSession,
    *,
    tenant_id: str,
    wa_id_or_bsuid: str,
    actor_id: str,
) -> dict[str, Any] | None:
    """Hard-delete contact inside tenant_id, scrub PII across event tables, preserve tombstones."""
    raw_target = wa_id_or_bsuid.strip()
    digits = "".join(ch for ch in raw_target if ch.isdigit())

    contact: Contact | None = None
    if digits:
        contact = (
            await session.execute(
                select(Contact).where(Contact.tenant_id == tenant_id, Contact.wa_id == digits)
            )
        ).scalar_one_or_none()
    if contact is None:
        contact = (
            await session.execute(
                select(Contact).where(Contact.tenant_id == tenant_id, Contact.bsuid == raw_target)
            )
        ).scalar_one_or_none()
    if contact is None:
        return None

    needles: set[str] = set()
    if contact.wa_id:
        needles.add(contact.wa_id)
    if contact.bsuid:
        needles.add(contact.bsuid)
    if contact.username:
        needles.add(contact.username)

    conv_ids = list(
        (
            await session.execute(
                select(Conversation.id).where(
                    Conversation.tenant_id == tenant_id,
                    Conversation.contact_id == contact.id,
                )
            )
        )
        .scalars()
        .all()
    )

    # 1. Detach invoices and scrub buyer PII while retaining statutory tax/number fields.
    invoices = (
        (
            await session.execute(
                select(Invoice).where(
                    Invoice.tenant_id == tenant_id,
                    Invoice.contact_id == contact.id,
                )
            )
        )
        .scalars()
        .all()
    )
    invoices_detached = 0
    for inv in invoices:
        inv.contact_id = None
        inv.buyer_name = "REDACTED"
        inv.buyer_address = "REDACTED"
        invoices_detached += 1

    # 2. Scrub flow_events matching customer identifiers (keep row/unique key tombstone).
    flow_events = (
        (await session.execute(select(FlowEvent).where(FlowEvent.tenant_id == tenant_id)))
        .scalars()
        .all()
    )
    flow_scrubbed = 0
    for fe in flow_events:
        if fe.status != "scrubbed" and _contains_any_identifier(fe.payload_json, needles):
            fe.payload_json = dict(SCRUBBED_PAYLOAD)
            fe.status = "scrubbed"
            flow_scrubbed += 1

    # 3. Scrub webhook_events (keep dedupe_key tombstone to block replay resurrection).
    wh_events = (
        (await session.execute(select(WebhookEvent).where(WebhookEvent.tenant_id == tenant_id)))
        .scalars()
        .all()
    )
    webhook_scrubbed = 0
    for we in wh_events:
        if we.payload_json != SCRUBBED_PAYLOAD and _contains_any_identifier(
            we.payload_json, needles
        ):
            we.payload_json = dict(SCRUBBED_PAYLOAD)
            webhook_scrubbed += 1

    # 4. Scrub outbox_events (keep idempotency_key tombstone).
    ob_events = (
        (await session.execute(select(OutboxEvent).where(OutboxEvent.tenant_id == tenant_id)))
        .scalars()
        .all()
    )
    outbox_scrubbed = 0
    for oe in ob_events:
        if oe.payload_json != SCRUBBED_PAYLOAD and _contains_any_identifier(
            oe.payload_json, needles
        ):
            oe.payload_json = dict(SCRUBBED_PAYLOAD)
            outbox_scrubbed += 1

    # 5. Redact contact metadata in notification_attempts.
    notif_redacted = 0
    if conv_ids:
        notifs = (
            (
                await session.execute(
                    select(NotificationAttempt).where(
                        NotificationAttempt.tenant_id == tenant_id,
                        NotificationAttempt.conversation_id.in_(conv_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        for n in notifs:
            n.error_detail = "[REDACTED_DATA_DELETION]" if n.error_detail else None
            notif_redacted += 1

    # 6. Hard-delete contact (cascades conversations, messages, leads, consent_records).
    await session.delete(contact)
    await session.flush()

    receipt_id = str(uuid.uuid4())
    target_hash = anonymize_hash(raw_target, salt=tenant_id)
    now = utc_now()

    session.add(
        AuditLog(
            tenant_id=tenant_id,
            actor_type="api_key",
            actor_id=actor_id,
            action="contact_data_deleted",
            resource_type="contact",
            resource_id=target_hash,
            metadata_json={
                "receipt_id": receipt_id,
                "invoices_detached": invoices_detached,
                "flow_events_scrubbed": flow_scrubbed,
                "webhook_events_scrubbed": webhook_scrubbed,
                "outbox_events_scrubbed": outbox_scrubbed,
                "notifications_redacted": notif_redacted,
            },
            created_at=now,
        )
    )
    await session.flush()

    return {
        "receipt_id": receipt_id,
        "deleted_at_utc": now.isoformat(),
        "tenant_id": tenant_id,
        "target_hash": target_hash,
        "counts": {
            "contacts_deleted": 1,
            "invoices_detached": invoices_detached,
            "flow_events_scrubbed": flow_scrubbed,
            "webhook_events_scrubbed": webhook_scrubbed,
            "outbox_events_scrubbed": outbox_scrubbed,
            "notifications_redacted": notif_redacted,
        },
        "disclosures": [
            "Non-PII dedupe_key and idempotency_key tombstones are retained to prevent replays.",
            "External Google Sheets rows (if synced) require separate manual/operator deletion.",
            "Point-in-time DB backups expire according to infrastructure backup retention windows.",
            "Statutory GST invoice numbering and tax amounts are retained per Indian tax law.",
        ],
    }
