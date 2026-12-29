"""Centralized outbound send policy, credential resolver, and Meta dispatch."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.meta_client import (
    CREDENTIAL_STATE_DEGRADED,
    CREDENTIAL_STATE_HEALTHY,
    META_ERR_ACCOUNT_LOCKED,
    META_ERR_CODE_190,
    META_ERR_PAYMENT_ELIGIBILITY,
    ListMessagePayload,
    MetaCloudClient,
    MetaSendResult,
    ReplyButtonsMessage,
)
from app.core.config import Settings, get_settings
from app.core.crypto import EncryptionError, TokenCipher
from app.core.datetime_utils import is_within_24h_window, utc_now
from app.core.errors import CredentialUnavailableError, PolicyBlockedError
from app.db.models import AuditLog, Contact, Message, MessageTemplate, OutboxEvent, Tenant

logger = logging.getLogger(__name__)


def resolve_tenant_access_token(tenant: Tenant, settings: Settings | None = None) -> str:
    """Resolve and decrypt per-tenant Meta access token (fail closed).

    Env fallback (META_SANDBOX_ACCESS_TOKEN) is permitted ONLY when:
      - APP_ENV in ('local', 'test')
      - ALLOW_DEV_TOKEN_FALLBACK=true
      - tenant.slug == DEV_FALLBACK_TENANT_SLUG
    """
    cfg = settings or get_settings()
    if tenant.access_token_encrypted:
        cipher = TokenCipher(cfg.encryption_key_list)
        try:
            return cipher.decrypt(tenant.access_token_encrypted)
        except EncryptionError as exc:
            raise CredentialUnavailableError(
                "Unable to decrypt tenant WhatsApp access token."
            ) from exc

    if cfg.dev_token_fallback_allowed_for(tenant.slug):
        return cfg.meta_sandbox_access_token.strip()

    raise CredentialUnavailableError("Tenant access token is missing; refusing fail-open fallback.")


async def check_outbound_policy(
    session: AsyncSession,
    *,
    tenant: Tenant,
    contact: Contact | None,
    msg_type: str,
    template_name: str | None = None,
    template_language: str = "en",
    require_consent: bool = False,
    bypass_24h_for_template: bool = True,
    now: datetime | None = None,
) -> MessageTemplate | None:
    """Enforce centralized tenant health, opt-out, 24h UTC window, and template approval.

    Note: 24h eligibility does NOT imply free cost — utility templates are billed
    even inside an open 24h window under current Meta per-message billing.
    """
    current = now or utc_now()

    if not tenant.is_active:
        logger.info(
            "Outbound send blocked by policy",
            extra={"tenant_id": tenant.id, "reason": "tenant_inactive", "msg_type": msg_type},
        )
        raise PolicyBlockedError("Tenant is inactive.", code="tenant_inactive")

    if tenant.outbound_paused_reason:
        logger.info(
            "Outbound send blocked by policy",
            extra={
                "tenant_id": tenant.id,
                "reason": "tenant_outbound_paused",
                "paused_reason": tenant.outbound_paused_reason,
                "msg_type": msg_type,
            },
        )
        raise PolicyBlockedError(
            "Tenant outbound messaging is paused pending operator review.",
            code="tenant_outbound_paused",
        )

    if tenant.token_health_status == CREDENTIAL_STATE_DEGRADED:
        logger.info(
            "Outbound send skipped due to tenant_token_degraded",
            extra={
                "tenant_id": tenant.id,
                "reason": "tenant_token_degraded",
                "msg_type": msg_type,
            },
        )
        raise PolicyBlockedError(
            "Tenant Meta access token is degraded/revoked.",
            code="tenant_token_degraded",
        )

    is_template = msg_type == "template"

    if is_template:
        if not template_name:
            logger.info(
                "Outbound send blocked by policy",
                extra={"tenant_id": tenant.id, "reason": "template_required"},
            )
            raise PolicyBlockedError("Template name is required.", code="template_required")
        stmt = select(MessageTemplate).where(
            MessageTemplate.tenant_id == tenant.id,
            MessageTemplate.name == template_name,
            MessageTemplate.language_code == template_language,
        )
        template = (await session.execute(stmt)).scalar_one_or_none()
        if template is None or template.approval_status != "approved":
            logger.info(
                "Outbound send blocked by policy",
                extra={
                    "tenant_id": tenant.id,
                    "reason": "template_not_approved",
                    "template_name": template_name,
                },
            )
            raise PolicyBlockedError(
                "Template is missing or not approved for this tenant.",
                code="template_not_approved",
            )
        if require_consent and contact is not None and contact.opted_out_at is not None:
            logger.info(
                "Outbound send blocked by policy",
                extra={
                    "tenant_id": tenant.id,
                    "reason": "contact_opted_out",
                    "msg_type": msg_type,
                },
            )
            raise PolicyBlockedError(
                "Contact has opted out of automated/proactive messages.",
                code="contact_opted_out",
            )
        if not bypass_24h_for_template and (
            contact is None or not is_within_24h_window(contact.last_inbound_at, current)
        ):
            logger.info(
                "Outbound send blocked by policy",
                extra={
                    "tenant_id": tenant.id,
                    "reason": "outside_24h_window",
                    "msg_type": msg_type,
                },
            )
            raise PolicyBlockedError(
                "Outside 24-hour customer service window.",
                code="outside_24h_window",
            )
        return template

    # Non-template messages (text, interactive, media, document, AI replies)
    if contact is not None and contact.opted_out_at is not None and require_consent:
        logger.info(
            "Outbound send blocked by policy",
            extra={
                "tenant_id": tenant.id,
                "reason": "contact_opted_out",
                "msg_type": msg_type,
            },
        )
        raise PolicyBlockedError(
            "Contact has opted out of automated messages.",
            code="contact_opted_out",
        )

    if contact is None or not is_within_24h_window(contact.last_inbound_at, current):
        logger.info(
            "Outbound send blocked by policy",
            extra={
                "tenant_id": tenant.id,
                "reason": "outside_24h_window",
                "msg_type": msg_type,
            },
        )
        raise PolicyBlockedError(
            "Outside 24-hour customer service window; approved template required.",
            code="outside_24h_window",
        )
    return None


async def enqueue_outbound_message(
    session: AsyncSession,
    *,
    tenant_id: str,
    conversation_id: str,
    idempotency_key: str,
    msg_type: str,
    body: str | None,
    payload: dict[str, Any],
    sender_type: str = "bot",
    token_usage: dict[str, Any] | None = None,
) -> tuple[Message, OutboxEvent]:
    """Create a pending outbound Message and transactional OutboxEvent idempotently."""
    existing_msg = (
        await session.execute(
            select(Message).where(
                Message.tenant_id == tenant_id,
                Message.internal_idempotency_key == idempotency_key,
            )
        )
    ).scalar_one_or_none()
    existing_outbox = (
        await session.execute(
            select(OutboxEvent).where(OutboxEvent.idempotency_key == idempotency_key)
        )
    ).scalar_one_or_none()
    if existing_msg is not None and existing_outbox is not None:
        return existing_msg, existing_outbox

    message = existing_msg
    if message is None:
        message = Message(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            internal_idempotency_key=idempotency_key,
            direction="outbound",
            sender_type=sender_type,
            msg_type=msg_type,
            body=body,
            delivery_status="pending",
            token_usage_json=token_usage,
        )
        session.add(message)
        await session.flush()

    outbox_payload = {
        **payload,
        "message_id": message.id,
        "conversation_id": conversation_id,
        "msg_type": msg_type,
    }
    outbox = existing_outbox
    if outbox is None:
        outbox = OutboxEvent(
            tenant_id=tenant_id,
            event_type="send_whatsapp_message",
            idempotency_key=idempotency_key,
            payload_json=outbox_payload,
            status="pending",
        )
        session.add(outbox)
        await session.flush()

    return message, outbox


async def apply_meta_send_result(
    session: AsyncSession,
    *,
    tenant: Tenant,
    message: Message,
    result: MetaSendResult,
) -> None:
    """Persist Meta send outcome onto Message and update tenant health on critical errors."""
    now = utc_now()
    message.attempt_count += 1
    message.status_timestamp = now

    if result.outcome == "accepted":
        message.delivery_status = "accepted"
        message.wa_message_id = result.wa_message_id
        message.error_code = None
        message.error_detail = None
        if tenant.token_health_status in ("unknown", "missing"):
            tenant.token_health_status = CREDENTIAL_STATE_HEALTHY
        logger.info(
            "Outbound message accepted by Meta",
            extra={
                "tenant_id": tenant.id,
                "message_id": message.id,
                "wa_message_id": result.wa_message_id,
                "attempt_count": message.attempt_count,
            },
        )
        return

    message.error_code = result.error_code
    message.error_detail = (result.error_detail or "")[:500] or None

    if result.outcome == "outcome_unknown":
        message.delivery_status = "outcome_unknown"
        logger.warning(
            "Outbound message marked outcome_unknown",
            extra={
                "tenant_id": tenant.id,
                "message_id": message.id,
                "error_code": result.error_code,
                "attempt_count": message.attempt_count,
            },
        )
        session.add(
            AuditLog(
                tenant_id=tenant.id,
                actor_type="system",
                actor_id="outbound_dispatcher",
                action="meta_send_outcome_unknown",
                resource_type="message",
                resource_id=message.id,
                metadata_json={"error_code": result.error_code},
            )
        )
        return

    if result.outcome == "auth_error":
        message.delivery_status = "failed"
        tenant.token_health_status = CREDENTIAL_STATE_DEGRADED
        logger.warning(
            "Tenant token health tripped to degraded",
            extra={
                "tenant_id": tenant.id,
                "message_id": message.id,
                "error_code": result.error_code,
                "http_status": result.http_status,
            },
        )
        session.add(
            AuditLog(
                tenant_id=tenant.id,
                actor_type="system",
                actor_id="outbound_dispatcher",
                action=f"meta_error_{META_ERR_CODE_190}",
                resource_type="tenant",
                resource_id=tenant.id,
                metadata_json={"error_code": result.error_code, "http_status": result.http_status},
            )
        )
        return

    if result.outcome == "permanent_error":
        message.delivery_status = "failed"
        if result.error_code == META_ERR_ACCOUNT_LOCKED:
            tenant.outbound_paused_reason = f"meta_{META_ERR_ACCOUNT_LOCKED}"
        logger.info(
            "Outbound message failed permanently",
            extra={
                "tenant_id": tenant.id,
                "message_id": message.id,
                "error_code": result.error_code,
                "http_status": result.http_status,
                "outbound_paused": bool(result.error_code == META_ERR_ACCOUNT_LOCKED),
            },
        )
        if result.error_code in (META_ERR_ACCOUNT_LOCKED, META_ERR_PAYMENT_ELIGIBILITY):
            session.add(
                AuditLog(
                    tenant_id=tenant.id,
                    actor_type="system",
                    actor_id="outbound_dispatcher",
                    action=f"meta_error_{result.error_code}",
                    resource_type="tenant",
                    resource_id=tenant.id,
                    metadata_json={"error_code": result.error_code},
                )
            )
        return

    # Retryable pre-acceptance failure
    message.delivery_status = "pending"
    logger.info(
        "Outbound message scheduled for retry",
        extra={
            "tenant_id": tenant.id,
            "message_id": message.id,
            "error_code": result.error_code,
            "http_status": result.http_status,
            "attempt_count": message.attempt_count,
        },
    )


async def dispatch_meta_payload(
    *,
    meta_client: MetaCloudClient,
    tenant: Tenant,
    access_token: str,
    wa_id: str | None,
    bsuid: str | None,
    msg_type: str,
    payload: dict[str, Any],
) -> MetaSendResult:
    """Dispatch a typed outbound message via MetaCloudClient."""
    if msg_type == "text":
        return await meta_client.send_text(
            phone_number_id=tenant.phone_number_id,
            access_token=access_token,
            body=str(payload.get("body", "")),
            wa_id=wa_id,
            bsuid=bsuid,
            preview_url=bool(payload.get("preview_url", False)),
            tenant_id=tenant.id,
        )
    if msg_type == "interactive_buttons":
        buttons_msg = ReplyButtonsMessage.model_validate(payload["interactive"])
        return await meta_client.send_reply_buttons(
            phone_number_id=tenant.phone_number_id,
            access_token=access_token,
            message=buttons_msg,
            wa_id=wa_id,
            bsuid=bsuid,
            tenant_id=tenant.id,
        )
    if msg_type == "interactive_list":
        list_msg = ListMessagePayload.model_validate(payload["interactive"])
        return await meta_client.send_list_message(
            phone_number_id=tenant.phone_number_id,
            access_token=access_token,
            message=list_msg,
            wa_id=wa_id,
            bsuid=bsuid,
            tenant_id=tenant.id,
        )
    if msg_type == "template":
        return await meta_client.send_template(
            phone_number_id=tenant.phone_number_id,
            access_token=access_token,
            template_name=str(payload["template_name"]),
            language_code=str(payload.get("language_code", "en")),
            body_params=[str(p) for p in payload.get("body_params", [])],
            document_media_id=payload.get("document_media_id"),
            document_filename=payload.get("document_filename"),
            wa_id=wa_id,
            bsuid=bsuid,
            tenant_id=tenant.id,
        )
    if msg_type == "document":
        return await meta_client.send_document(
            phone_number_id=tenant.phone_number_id,
            access_token=access_token,
            media_id=str(payload["media_id"]),
            filename=str(payload["filename"]),
            caption=payload.get("caption"),
            wa_id=wa_id,
            bsuid=bsuid,
            tenant_id=tenant.id,
        )
    raise ValueError(f"Unsupported outbound msg_type: {msg_type}")
