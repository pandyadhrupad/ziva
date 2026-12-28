"""Retry-safe Google Sheets v4 REST adapter (zero synchronous requests)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.datetime_utils import utc_now
from app.core.logging import redact_string
from app.db.models import Lead, Tenant

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class SheetsSyncResult:
    status: str  # 'synced' | 'failed' | 'skipped'
    error: str | None = None


class GoogleSheetsClient:
    """Async REST client for appending deduplicated lead rows to Google Sheets v4."""

    def __init__(
        self,
        settings: Settings | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._external_client = http_client

    @property
    def is_configured(self) -> bool:
        return bool(self._settings.google_sheets_access_token.strip())

    async def append_lead_row(
        self,
        *,
        sheet_id: str | None,
        lead: Lead,
        contact_ref: str,
    ) -> SheetsSyncResult:
        """Append one lead row containing a stable lead_id column for dedupe.

        Runs cleanly in 'skipped' mode when sheet_id or credentials are unconfigured.
        """
        if not sheet_id or not sheet_id.strip():
            return SheetsSyncResult(status="skipped", error="google_sheet_id_not_configured")
        token = self._settings.google_sheets_access_token.strip()
        if not token:
            return SheetsSyncResult(status="skipped", error="google_sheets_token_not_configured")

        row_values = [
            lead.id,
            lead.created_at.isoformat() if lead.created_at else utc_now().isoformat(),
            lead.name or "",
            lead.phone or contact_ref,
            lead.company or "",
            lead.intent or "",
            lead.notes or "",
        ]
        url = f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id.strip()}/values/A:G:append"
        params = {"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"}
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        body: dict[str, Any] = {"values": [row_values]}

        try:
            if self._external_client is not None:
                resp = await self._external_client.post(
                    url, params=params, headers=headers, json=body, timeout=15.0
                )
            else:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.post(url, params=params, headers=headers, json=body)
        except httpx.HTTPError as exc:
            return SheetsSyncResult(status="failed", error=redact_string(type(exc).__name__))

        if 200 <= resp.status_code < 300:
            return SheetsSyncResult(status="synced")
        return SheetsSyncResult(
            status="failed",
            error=f"sheets_http_{resp.status_code}",
        )


async def sync_lead_to_sheets(
    session: AsyncSession,
    *,
    lead_id: str,
    sheets_client: GoogleSheetsClient,
    retry_base_seconds: int = 10,
) -> tuple[str, str | None]:
    """Execute retry-safe Sheets sync and persist status/attempts/backoff on Lead."""
    lead = (await session.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
    if lead is None:
        return "processed", None  # Deleted (e.g. DPDP erasure).
    if lead.sheets_sync_status == "synced":
        return "processed", None

    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == lead.tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        return "dead_letter", "tenant_not_found"

    contact_ref = lead.phone or f"contact:{lead.contact_id[:8]}"
    res = await sheets_client.append_lead_row(
        sheet_id=tenant.google_sheet_id,
        lead=lead,
        contact_ref=contact_ref,
    )
    lead.sheets_attempts += 1
    lead.sheets_sync_status = res.status
    lead.sheets_last_error = res.error

    if res.status == "synced":
        lead.sheets_next_retry_at = None
        return "processed", None
    if res.status == "skipped":
        lead.sheets_next_retry_at = None
        return "processed", res.error

    delay = retry_base_seconds * (2 ** min(max(lead.sheets_attempts - 1, 0), 6))
    lead.sheets_next_retry_at = utc_now() + timedelta(seconds=delay)
    return "retry", res.error or "sheets_sync_failed"
