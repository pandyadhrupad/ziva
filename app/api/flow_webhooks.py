"""Tenant-scoped Flow commerce & payment webhook ingress."""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.adapters.commerce_verifiers import FlowWebhookError, verify_flow_webhook
from app.api.webhooks import _read_bounded_body
from app.core.config import get_settings
from app.core.crypto import EncryptionError, TokenCipher
from app.core.rate_limit import edge_rate_limiter
from app.db.models import FlowEvent, Tenant, WebhookEvent
from app.db.session import get_db_manager

logger = logging.getLogger(__name__)
router = APIRouter(tags=["flow_webhooks"])

FlowSource = Literal["razorpay", "shopify", "stripe", "custom"]


def _get_encrypted_secret_for_source(tenant: Tenant, source: str) -> str | None:
    if source == "razorpay":
        return tenant.razorpay_webhook_secret_encrypted
    if source == "shopify":
        return tenant.shopify_webhook_secret_encrypted
    if source == "stripe":
        return tenant.stripe_webhook_secret_encrypted
    if source == "custom":
        return tenant.custom_webhook_secret_encrypted
    return None


@router.post("/webhooks/flow/{source}/{tenant_slug}")
async def receive_flow_webhook(
    source: FlowSource,
    tenant_slug: str,
    request: Request,
) -> JSONResponse:
    """Verify per-tenant raw-body HMAC signature, dedupe, and commit before 200 OK."""
    settings = getattr(request.app.state, "settings", None) or get_settings()
    client_ip = request.client.host if request.client else "unknown"
    raw_body = await _read_bounded_body(request, settings.max_webhook_body_bytes)

    db = get_db_manager()
    try:
        async with db.session_factory() as session:
            tenant = (
                await session.execute(
                    select(Tenant).where(Tenant.slug == tenant_slug, Tenant.is_active.is_(True))
                )
            ).scalar_one_or_none()
            if tenant is None:
                raise HTTPException(status_code=404, detail="Tenant not found.")
            if not (tenant.enabled_features_json or {}).get("flow", False):
                raise HTTPException(status_code=403, detail="Ziva Flow is disabled for tenant.")

            enc_secret = _get_encrypted_secret_for_source(tenant, source)
            if not enc_secret:
                raise HTTPException(
                    status_code=403, detail="Webhook signing secret not configured for source."
                )

            try:
                secret = TokenCipher(settings.encryption_key_list).decrypt(enc_secret)
            except EncryptionError:
                raise HTTPException(
                    status_code=503, detail="Unable to decrypt tenant webhook secret."
                ) from None

            try:
                verified = verify_flow_webhook(
                    source=source,
                    raw_body=raw_body,
                    headers=dict(request.headers),
                    secret=secret,
                    stripe_tolerance_seconds=settings.stripe_tolerance_seconds,
                    custom_tolerance_seconds=settings.custom_webhook_tolerance_seconds,
                )
            except FlowWebhookError as exc:
                if exc.status_code == 403:
                    allowed = await edge_rate_limiter.allow(
                        f"invalid_flow_sig:{source}:{client_ip}",
                        settings.invalid_sig_rate_limit_per_min,
                    )
                    if not allowed:
                        raise HTTPException(
                            status_code=429, detail="Too many invalid signature attempts."
                        ) from None
                raise HTTPException(status_code=exc.status_code, detail=exc.message) from None

            dedupe_key = f"flow:{tenant.id}:{source}:{verified.external_event_id}"
            existing_fe = (
                await session.execute(
                    select(FlowEvent.id).where(
                        FlowEvent.tenant_id == tenant.id,
                        FlowEvent.source == source,
                        FlowEvent.external_event_id == verified.external_event_id,
                    )
                )
            ).scalar_one_or_none()
            if existing_fe is not None:
                return JSONResponse(
                    status_code=200,
                    content={"status": "accepted", "duplicate": True},
                )

            flow_ev = FlowEvent(
                tenant_id=tenant.id,
                source=source,
                external_event_id=verified.external_event_id,
                event_type=verified.event_type,
                payload_json=verified.payload,
                status="received",
            )
            session.add(flow_ev)
            await session.flush()

            session.add(
                WebhookEvent(
                    tenant_id=tenant.id,
                    provider=source,
                    dedupe_key=dedupe_key,
                    payload_json={"flow_event_id": flow_ev.id},
                    status="pending",
                )
            )
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return JSONResponse(
                    status_code=200,
                    content={"status": "accepted", "duplicate": True},
                )
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to persist Flow webhook event; returning 503")
        return JSONResponse(
            status_code=503,
            content={
                "error": {"code": "db_unavailable", "message": "Temporary persistence error."}
            },
        )

    return JSONResponse(status_code=200, content={"status": "accepted", "duplicate": False})
