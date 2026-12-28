"""Consent and opt-out lifecycle (STOP / UNSUBSCRIBE / opt-in provenance)."""

from __future__ import annotations

import re

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.db.models import ConsentRecord, Contact

_OPT_OUT_RE = re.compile(
    r"^\s*(stop|unsubscribe|opt\s*out|cancel\s+alerts|રોકો|બંધ\s+કરો)\s*[!.]?\s*$",
    re.IGNORECASE,
)
_OPT_IN_RE = re.compile(r"^\s*(start|subscribe|unstop|opt\s*in)\s*[!.]?\s*$", re.IGNORECASE)


def is_opt_out_message(text: str | None) -> bool:
    if not text:
        return False
    return bool(_OPT_OUT_RE.match(text))


def is_opt_in_message(text: str | None) -> bool:
    if not text:
        return False
    return bool(_OPT_IN_RE.match(text))


async def record_opt_out(
    session: AsyncSession,
    *,
    tenant_id: str,
    contact: Contact,
    source: str = "whatsapp_inbound",
    reason: str = "customer_stop_keyword",
) -> None:
    now = utc_now()
    contact.consent_status = "opted_out"
    contact.opted_out_at = now
    for purpose in ("marketing", "utility"):
        session.add(
            ConsentRecord(
                tenant_id=tenant_id,
                contact_id=contact.id,
                purpose=purpose,
                status="opted_out",
                source=source,
                reason=reason,
                recorded_at=now,
            )
        )
    await session.flush()


async def record_opt_in(
    session: AsyncSession,
    *,
    tenant_id: str,
    contact: Contact,
    source: str = "whatsapp_inbound",
    reason: str = "customer_start_keyword",
) -> None:
    now = utc_now()
    contact.consent_status = "opted_in"
    contact.opted_out_at = None
    session.add(
        ConsentRecord(
            tenant_id=tenant_id,
            contact_id=contact.id,
            purpose="marketing",
            status="opted_in",
            source=source,
            reason=reason,
            recorded_at=now,
        )
    )
    await session.flush()
