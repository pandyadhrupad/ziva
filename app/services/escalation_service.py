"""Serialized AI Pause Lock and fault-isolated 3-bullet staff brief dispatcher."""

from __future__ import annotations

import asyncio
import logging
import smtplib
from email.message import EmailMessage
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.meta_client import MetaCloudClient, sanitize_template_param
from app.core.config import Settings, get_settings
from app.core.datetime_utils import is_within_24h_window, utc_now
from app.core.errors import CredentialUnavailableError, SSRFBlockedError
from app.core.logging import mask_identifier, redact_string
from app.core.ssrf import validate_webhook_url_safe
from app.db.models import (
    AuditLog,
    Contact,
    Conversation,
    MessageTemplate,
    NotificationAttempt,
    Tenant,
)
from app.services.outbound_policy import resolve_tenant_access_token

logger = logging.getLogger(__name__)


def build_deterministic_brief(
    *,
    contact: Contact,
    customer_text: str,
    reason: str,
) -> list[str]:
    """Produce a safe, PII-minimized deterministic 3-bullet fallback staff brief."""
    who_ref = mask_identifier(contact.wa_id or contact.bsuid)
    clean_req = sanitize_template_param(redact_string(customer_text), max_len=140)
    clean_reason = sanitize_template_param(reason, max_len=120)
    return [
        f"Who & Intent: Contact {who_ref} asked: {clean_req}",
        f"Key Details: Preferred lang={contact.preferred_language or 'en'}; manual review needed.",
        f"Reason & Next Step: AI paused ({clean_reason}). Reply and /resume when resolved.",
    ]


def sanitize_brief_bullets(bullets: list[str], fallback: list[str]) -> list[str]:
    """Ensure exactly 3 sanitized single-line bullets preventing Meta Error 132018."""
    source = bullets if len(bullets) == 3 else fallback
    return [sanitize_template_param(redact_string(str(b)), max_len=240) for b in source[:3]]


async def acquire_pause_lock(
    session: AsyncSession,
    *,
    conversation_id: str,
    reason: str,
    dialect_name: str,
) -> bool:
    """Atomically transition ai_paused: False -> True.

    Returns True ONLY for the single caller that tripped the transition, so
    concurrent inbound messages during escalation emit ZERO duplicate briefs.
    """
    now = utc_now()
    if dialect_name == "postgresql":
        row = (
            await session.execute(
                select(Conversation).where(Conversation.id == conversation_id).with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or row.ai_paused:
            return False
        row.ai_paused = True
        row.state = "paused"
        row.paused_at = now
        row.paused_reason = reason[:255]
        row.version += 1
        await session.flush()
        return True

    # SQLite atomic conditional update on ai_paused=False
    res = await session.execute(
        update(Conversation)
        .where(Conversation.id == conversation_id, Conversation.ai_paused.is_(False))
        .values(
            ai_paused=True,
            state="paused",
            paused_at=now,
            paused_reason=reason[:255],
            version=Conversation.version + 1,
        )
    )
    await session.flush()
    return bool(getattr(res, "rowcount", 0) == 1)


def _record_attempt(
    session: AsyncSession,
    *,
    tenant_id: str,
    conversation_id: str,
    channel: str,
    status: str,
    error_detail: str | None = None,
) -> None:
    session.add(
        NotificationAttempt(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            channel=channel,
            status=status,
            error_detail=(redact_string(error_detail)[:400] if error_detail else None),
            attempt_number=1,
        )
    )


def _send_smtp_sync(
    *,
    host: str,
    port: int,
    username: str,
    password: str,
    use_tls: bool,
    from_addr: str,
    to_addr: str,
    subject: str,
    body: str,
) -> None:
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP(host, port, timeout=15) as server:
        if use_tls:
            server.starttls()
        if username and password:
            server.login(username, password)
        server.send_message(msg)


async def dispatch_staff_brief(
    session: AsyncSession,
    *,
    tenant: Tenant,
    conversation_id: str,
    bullets: list[str],
    settings: Settings | None = None,
    meta_client: MetaCloudClient | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, str]:
    """Dispatch the 3-bullet staff brief across fault-isolated channels.

    Failure on any channel NEVER rolls back ai_paused=True and proceeds directly
    to remaining configured channels (WhatsApp -> Email -> SSRF-checked Webhook).
    """
    cfg = settings or get_settings()
    mc = meta_client or MetaCloudClient(cfg)
    outcomes: dict[str, str] = {}
    safe_bullets = [sanitize_template_param(b, max_len=240) for b in bullets[:3]]
    while len(safe_bullets) < 3:
        safe_bullets.append("-")
    brief_text = (
        f"[Ziva Escalation — {tenant.slug}]\n"
        f"• {safe_bullets[0]}\n"
        f"• {safe_bullets[1]}\n"
        f"• {safe_bullets[2]}"
    )

    # 1. Staff WhatsApp channel (24h window check + Utility template fallback)
    if tenant.staff_notify_whatsapp or tenant.staff_notify_bsuid:
        staff_wa = "".join(c for c in (tenant.staff_notify_whatsapp or "") if c.isdigit()) or None
        staff_bsuid = (tenant.staff_notify_bsuid or "").strip() or None
        try:
            access_token = resolve_tenant_access_token(tenant, cfg)
            staff_contact: Contact | None = None
            if staff_wa:
                staff_contact = (
                    await session.execute(
                        select(Contact).where(
                            Contact.tenant_id == tenant.id,
                            Contact.wa_id == staff_wa,
                        )
                    )
                ).scalar_one_or_none()
            elif staff_bsuid:
                staff_contact = (
                    await session.execute(
                        select(Contact).where(
                            Contact.tenant_id == tenant.id,
                            Contact.bsuid == staff_bsuid,
                        )
                    )
                ).scalar_one_or_none()

            inside_24h = staff_contact is not None and is_within_24h_window(
                staff_contact.last_inbound_at
            )
            if inside_24h:
                res = await mc.send_text(
                    phone_number_id=tenant.phone_number_id,
                    access_token=access_token,
                    body=brief_text,
                    wa_id=staff_wa,
                    bsuid=staff_bsuid,
                )
                status = "sent" if res.accepted else "failed"
                _record_attempt(
                    session,
                    tenant_id=tenant.id,
                    conversation_id=conversation_id,
                    channel="whatsapp",
                    status=status,
                    error_detail=res.error_detail,
                )
                outcomes["whatsapp"] = status
            else:
                tpl_name = str(
                    (tenant.template_map_json or {}).get(
                        "escalation_brief", "staff_escalation_brief"
                    )
                )
                tpl = (
                    await session.execute(
                        select(MessageTemplate).where(
                            MessageTemplate.tenant_id == tenant.id,
                            MessageTemplate.name == tpl_name,
                            MessageTemplate.approval_status == "approved",
                        )
                    )
                ).scalar_one_or_none()
                if tpl is None:
                    _record_attempt(
                        session,
                        tenant_id=tenant.id,
                        conversation_id=conversation_id,
                        channel="whatsapp_template",
                        status="skipped",
                        error_detail="outside_24h_no_approved_template",
                    )
                    outcomes["whatsapp_template"] = "skipped"
                else:
                    res = await mc.send_template(
                        phone_number_id=tenant.phone_number_id,
                        access_token=access_token,
                        template_name=tpl.name,
                        language_code=tpl.language_code,
                        body_params=safe_bullets,
                        wa_id=staff_wa,
                        bsuid=staff_bsuid,
                    )
                    status = "sent" if res.accepted else "failed"
                    _record_attempt(
                        session,
                        tenant_id=tenant.id,
                        conversation_id=conversation_id,
                        channel="whatsapp_template",
                        status=status,
                        error_detail=res.error_detail,
                    )
                    outcomes["whatsapp_template"] = status
        except (CredentialUnavailableError, Exception) as exc:
            _record_attempt(
                session,
                tenant_id=tenant.id,
                conversation_id=conversation_id,
                channel="whatsapp",
                status="failed",
                error_detail=type(exc).__name__,
            )
            outcomes["whatsapp"] = "failed"

    # 2. Staff Email channel (Resend async httpx or asyncio.to_thread(smtplib))
    if tenant.staff_notify_email:
        if cfg.resend_api_key.strip():
            try:
                payload = {
                    "from": cfg.email_from_address,
                    "to": [tenant.staff_notify_email],
                    "subject": f"Ziva Escalation Brief ({tenant.slug})",
                    "text": brief_text,
                }
                headers = {
                    "Authorization": f"Bearer {cfg.resend_api_key.strip()}",
                    "Content-Type": "application/json",
                }
                if http_client is not None:
                    resp = await http_client.post(
                        "https://api.resend.com/emails", headers=headers, json=payload, timeout=15.0
                    )
                else:
                    async with httpx.AsyncClient(timeout=15.0) as client:
                        resp = await client.post(
                            "https://api.resend.com/emails", headers=headers, json=payload
                        )
                status = "sent" if 200 <= resp.status_code < 300 else "failed"
                _record_attempt(
                    session,
                    tenant_id=tenant.id,
                    conversation_id=conversation_id,
                    channel="email",
                    status=status,
                    error_detail=None if status == "sent" else f"resend_http_{resp.status_code}",
                )
                outcomes["email"] = status
            except httpx.HTTPError as exc:
                _record_attempt(
                    session,
                    tenant_id=tenant.id,
                    conversation_id=conversation_id,
                    channel="email",
                    status="failed",
                    error_detail=type(exc).__name__,
                )
                outcomes["email"] = "failed"
        elif cfg.smtp_host.strip():
            try:
                await asyncio.to_thread(
                    _send_smtp_sync,
                    host=cfg.smtp_host,
                    port=cfg.smtp_port,
                    username=cfg.smtp_username,
                    password=cfg.smtp_password,
                    use_tls=cfg.smtp_use_tls,
                    from_addr=cfg.email_from_address,
                    to_addr=tenant.staff_notify_email,
                    subject=f"Ziva Escalation Brief ({tenant.slug})",
                    body=brief_text,
                )
                _record_attempt(
                    session,
                    tenant_id=tenant.id,
                    conversation_id=conversation_id,
                    channel="email",
                    status="sent",
                )
                outcomes["email"] = "sent"
            except Exception as exc:
                _record_attempt(
                    session,
                    tenant_id=tenant.id,
                    conversation_id=conversation_id,
                    channel="email",
                    status="failed",
                    error_detail=type(exc).__name__,
                )
                outcomes["email"] = "failed"
        else:
            _record_attempt(
                session,
                tenant_id=tenant.id,
                conversation_id=conversation_id,
                channel="email",
                status="skipped",
                error_detail="email_provider_not_configured",
            )
            outcomes["email"] = "skipped"

    # 3. Staff Webhook channel (strictly SSRF-guarded, redirects disabled)
    if tenant.staff_notify_webhook_url:
        try:
            await validate_webhook_url_safe(
                tenant.staff_notify_webhook_url,
                require_https=cfg.is_prod,
            )
            body: dict[str, Any] = {
                "event": "ziva.escalation_brief",
                "tenant_slug": tenant.slug,
                "conversation_id": conversation_id,
                "brief_bullets": safe_bullets,
            }
            if http_client is not None:
                resp = await http_client.post(
                    tenant.staff_notify_webhook_url,
                    json=body,
                    timeout=10.0,
                    follow_redirects=False,
                )
            else:
                async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                    resp = await client.post(tenant.staff_notify_webhook_url, json=body)
            status = "sent" if 200 <= resp.status_code < 300 else "failed"
            _record_attempt(
                session,
                tenant_id=tenant.id,
                conversation_id=conversation_id,
                channel="webhook",
                status=status,
                error_detail=None if status == "sent" else f"webhook_http_{resp.status_code}",
            )
            outcomes["webhook"] = status
        except SSRFBlockedError as exc:
            _record_attempt(
                session,
                tenant_id=tenant.id,
                conversation_id=conversation_id,
                channel="webhook",
                status="blocked",
                error_detail=exc.message,
            )
            outcomes["webhook"] = "blocked"
        except httpx.HTTPError as exc:
            _record_attempt(
                session,
                tenant_id=tenant.id,
                conversation_id=conversation_id,
                channel="webhook",
                status="failed",
                error_detail=type(exc).__name__,
            )
            outcomes["webhook"] = "failed"

    session.add(
        AuditLog(
            tenant_id=tenant.id,
            actor_type="system",
            actor_id="escalation_service",
            action="ai_pause_lock_brief_dispatched",
            resource_type="conversation",
            resource_id=conversation_id,
            metadata_json={"channels": outcomes},
        )
    )
    await session.flush()
    return outcomes
