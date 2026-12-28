"""Meta WhatsApp webhook ingress: verification, raw-body HMAC, durable inbox."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.core.crypto import constant_time_eq, verify_meta_signature
from app.core.rate_limit import edge_rate_limiter
from app.db.models import Tenant, WebhookEvent
from app.db.session import get_db_manager

logger = logging.getLogger(__name__)
router = APIRouter(tags=["webhooks"])


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    """Reject oversized bodies before buffering the full payload into memory."""
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > max_bytes:
                raise HTTPException(status_code=413, detail="Webhook payload exceeds maximum size.")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header.") from None

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail="Webhook payload exceeds maximum size.")
        chunks.append(chunk)
    return b"".join(chunks)


def _compute_meta_dedupe_key(payload: dict[str, Any], raw_body: bytes) -> str:
    """Build a deterministic dedupe key from message/status IDs (or raw body hash)."""
    parts: list[str] = []
    entries = payload.get("entry")
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            changes = entry.get("changes")
            if not isinstance(changes, list):
                continue
            for change in changes:
                if not isinstance(change, dict):
                    continue
                field_name = str(change.get("field") or "")
                value = change.get("value")
                if not isinstance(value, dict):
                    continue
                for msg in value.get("messages") or []:
                    if isinstance(msg, dict) and msg.get("id"):
                        parts.append(f"m:{msg['id']}")
                for st in value.get("statuses") or []:
                    if isinstance(st, dict) and st.get("id"):
                        parts.append(
                            f"s:{st['id']}:{st.get('status', '')}:{st.get('timestamp', '')}"
                        )
                if field_name and field_name != "messages":
                    parts.append(f"f:{field_name}")

    if parts:
        digest = hashlib.sha256("|".join(sorted(parts)).encode("utf-8")).hexdigest()
        return f"meta:{digest}"
    return f"meta:raw:{hashlib.sha256(raw_body).hexdigest()}"


def _extract_first_phone_number_id(payload: dict[str, Any]) -> str | None:
    entries = payload.get("entry")
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        changes = entry.get("changes")
        if not isinstance(changes, list):
            continue
        for change in changes:
            if not isinstance(change, dict):
                continue
            val = change.get("value")
            if not isinstance(val, dict):
                continue
            meta = val.get("metadata")
            if isinstance(meta, dict) and meta.get("phone_number_id"):
                return str(meta["phone_number_id"]).strip() or None
    return None


@router.get("/webhook")
async def verify_meta_webhook(
    hub_mode: str | None = Query(default=None, alias="hub.mode"),
    hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
) -> PlainTextResponse:
    """Respond to Meta webhook subscription verification challenge."""
    settings = get_settings()
    if (
        hub_mode == "subscribe"
        and hub_verify_token is not None
        and settings.meta_verify_token
        and constant_time_eq(hub_verify_token, settings.meta_verify_token)
        and hub_challenge is not None
    ):
        return PlainTextResponse(content=hub_challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Webhook verification failed.")


@router.post("/webhook")
async def receive_meta_webhook(request: Request) -> JSONResponse:
    """Validate raw-body HMAC, persist durably into webhook_events, then return 200 OK.

    CRITICAL:
    - Never return HTTP 429 for valid HMAC-signed Meta deliveries.
    - Apply HTTP 429 strictly to repeated invalid-signature floods.
    - Return HTTP 503 if DB persistence fails so Meta retries.
    """
    settings = get_settings()
    client_ip = request.client.host if request.client else "unknown"

    raw_body = await _read_bounded_body(request, settings.max_webhook_body_bytes)
    signature = request.headers.get("X-Hub-Signature-256")

    if not verify_meta_signature(settings.meta_app_secret, raw_body, signature):
        allowed = await edge_rate_limiter.allow(
            f"invalid_meta_sig:{client_ip}",
            settings.invalid_sig_rate_limit_per_min,
        )
        logger.warning("Rejected Meta webhook with invalid/missing signature")
        if not allowed:
            raise HTTPException(status_code=429, detail="Too many invalid signature attempts.")
        raise HTTPException(status_code=403, detail="Invalid webhook signature.")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="Invalid JSON payload.") from None

    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        logger.info("Ignoring non-whatsapp_business_account webhook object")
        return JSONResponse(status_code=200, content={"status": "ignored"})

    dedupe_key = _compute_meta_dedupe_key(payload, raw_body)
    phone_number_id = _extract_first_phone_number_id(payload)

    try:
        db = get_db_manager()
        async with db.session_factory() as session:
            tenant_id: str | None = None
            if phone_number_id:
                tenant_id = (
                    await session.execute(
                        select(Tenant.id).where(Tenant.phone_number_id == phone_number_id)
                    )
                ).scalar_one_or_none()

            existing = (
                await session.execute(
                    select(WebhookEvent.id).where(WebhookEvent.dedupe_key == dedupe_key)
                )
            ).scalar_one_or_none()
            if existing is not None:
                return JSONResponse(
                    status_code=200, content={"status": "accepted", "duplicate": True}
                )

            event = WebhookEvent(
                tenant_id=tenant_id,
                provider="meta",
                dedupe_key=dedupe_key,
                payload_json=payload,
                status="pending",
            )
            session.add(event)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return JSONResponse(
                    status_code=200, content={"status": "accepted", "duplicate": True}
                )
    except Exception:
        logger.exception("Failed to persist Meta webhook event durably; returning 503")
        return JSONResponse(
            status_code=503,
            content={
                "error": {"code": "db_unavailable", "message": "Temporary persistence error."}
            },
        )

    return JSONResponse(status_code=200, content={"status": "accepted", "duplicate": False})
