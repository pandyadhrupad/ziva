"""Inbound Meta webhook processor (Phase 1 spine + clean Phase 2/3 hooks)."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.llm_client import LLMClient
from app.adapters.meta_client import MetaCloudClient
from app.core.config import Settings
from app.core.datetime_utils import utc_now
from app.db.models import AuditLog, Contact, Conversation, Message, Tenant
from app.services.ai_service import handle_ai_turn
from app.services.consent_service import (
    is_opt_in_message,
    is_opt_out_message,
    record_opt_in,
    record_opt_out,
)
from app.services.desk_service import detect_language, try_handle_desk_message
from app.services.inbound_parser import (
    ParsedInboundMessage,
    clean_str,
    parse_meta_webhook_payload,
)
from app.services.outbound_policy import enqueue_outbound_message
from app.services.status_handler import process_status_update

logger = logging.getLogger(__name__)


async def _upsert_contact_strict(
    session: AsyncSession,
    *,
    tenant_id: str,
    parsed: ParsedInboundMessage,
) -> Contact:
    """Upsert contact with blank-to-None normalization and paired-ID-only linking.

    Never merges contacts by profile_name. Links wa_id <-> bsuid ONLY when Meta
    supplies both reliable identifiers in the same webhook payload.
    """
    wa_id = clean_str(parsed.wa_id)
    bsuid = clean_str(parsed.bsuid)
    if not wa_id and not bsuid:
        raise ValueError("Contact requires wa_id or bsuid.")

    by_wa: Contact | None = None
    by_bsuid: Contact | None = None
    if wa_id:
        by_wa = (
            await session.execute(
                select(Contact).where(Contact.tenant_id == tenant_id, Contact.wa_id == wa_id)
            )
        ).scalar_one_or_none()
    if bsuid:
        by_bsuid = (
            await session.execute(
                select(Contact).where(Contact.tenant_id == tenant_id, Contact.bsuid == bsuid)
            )
        ).scalar_one_or_none()

    contact: Contact | None = None
    if by_wa is not None and by_bsuid is not None:
        # Both rows already exist separately; keep wa_id row as primary without destructive merge.
        contact = by_wa
    elif by_wa is not None:
        contact = by_wa
        # Only attach bsuid when both wa_id and bsuid arrived in the SAME payload.
        if wa_id and bsuid and not contact.bsuid:
            contact.bsuid = bsuid
    elif by_bsuid is not None:
        contact = by_bsuid
        # Only attach wa_id when both wa_id and bsuid arrived in the SAME payload.
        if wa_id and bsuid and not contact.wa_id:
            contact.wa_id = wa_id

    if contact is None:
        contact = Contact(
            tenant_id=tenant_id,
            wa_id=wa_id,
            bsuid=bsuid,
            parent_user_id=clean_str(parsed.parent_user_id),
            username=clean_str(parsed.username),
            profile_name=clean_str(parsed.profile_name),
            last_inbound_at=parsed.timestamp or utc_now(),
        )
        session.add(contact)
        await session.flush()
        return contact

    if parsed.parent_user_id:
        contact.parent_user_id = clean_str(parsed.parent_user_id)
    if parsed.username:
        contact.username = clean_str(parsed.username)
    if parsed.profile_name:
        contact.profile_name = clean_str(parsed.profile_name)
    # Update last_inbound_at strictly on valid inbound customer messages.
    inbound_ts = parsed.timestamp or utc_now()
    if contact.last_inbound_at is None or inbound_ts > contact.last_inbound_at:
        contact.last_inbound_at = inbound_ts
    await session.flush()
    return contact


async def _get_or_create_conversation(
    session: AsyncSession,
    *,
    tenant_id: str,
    contact_id: str,
) -> Conversation:
    conv = (
        await session.execute(
            select(Conversation).where(
                Conversation.tenant_id == tenant_id,
                Conversation.contact_id == contact_id,
            )
        )
    ).scalar_one_or_none()
    if conv is None:
        conv = Conversation(
            tenant_id=tenant_id,
            contact_id=contact_id,
            state="menu",
            state_data_json={},
            ai_paused=False,
            consecutive_fallbacks=0,
            version=1,
        )
        session.add(conv)
        await session.flush()
    return conv


def _unsupported_media_reply(lang: str | None) -> str:
    if lang == "gu":
        return (
            "માફ કરશો, હું હાલમાં ફક્ત ટેક્સ્ટ સંદેશા અને બટન પસંદગી વાંચી શકું છું. "
            "કૃપા કરીને તમારો પ્રશ્ન લખીને મોકલો."
        )
    if lang == "hinglish":
        return (
            "Maaf kijiye, main abhi sirf text messages aur button/list replies samajh sakta hoon. "
            "Kripya apna sawal likhkar bhejein."
        )
    return (
        "Sorry, I can currently read text messages and button/list selections only. "
        "Please type your question and I will be glad to help."
    )


def _digits_only(value: str | None) -> str:
    if not value:
        return ""
    return "".join(ch for ch in value if ch.isdigit())


async def _try_handle_staff_resume_command(
    session: AsyncSession,
    *,
    tenant: Tenant,
    parsed: ParsedInboundMessage,
) -> bool:
    """Intercept ONLY '/resume <wa_id_or_bsuid>' commands from authorized staff.

    Non-command messages from the owner's phone continue normal customer flows.
    Unauthorized senders are silently ignored + logged without revealing whether
    a target customer exists.
    """
    raw = (parsed.text_body or "").strip()
    if not raw.lower().startswith("/resume"):
        return False

    parts = raw.split(maxsplit=1)
    target = parts[1].strip() if len(parts) > 1 else ""

    staff_wa = _digits_only(tenant.staff_notify_whatsapp)
    sender_wa = _digits_only(parsed.wa_id)
    staff_bsuid = (tenant.staff_notify_bsuid or "").strip()
    sender_bsuid = (parsed.bsuid or "").strip()

    authorized = bool(
        (staff_wa and sender_wa and sender_wa == staff_wa)
        or (staff_bsuid and sender_bsuid and sender_bsuid == staff_bsuid)
    )
    if not authorized:
        logger.warning(
            "Ignored unauthorized /resume command attempt",
            extra={"tenant_slug": tenant.slug},
        )
        session.add(
            AuditLog(
                tenant_id=tenant.id,
                actor_type="staff_whatsapp",
                actor_id="unauthorized",
                action="resume_command_rejected",
                resource_type="conversation",
                resource_id=None,
                metadata_json={"reason": "sender_not_authorized"},
            )
        )
        return True

    if not target:
        return True

    target_digits = _digits_only(target)
    contact: Contact | None = None
    if target_digits:
        contact = (
            await session.execute(
                select(Contact).where(
                    Contact.tenant_id == tenant.id,
                    Contact.wa_id == target_digits,
                )
            )
        ).scalar_one_or_none()
    if contact is None:
        contact = (
            await session.execute(
                select(Contact).where(
                    Contact.tenant_id == tenant.id,
                    Contact.bsuid == target,
                )
            )
        ).scalar_one_or_none()

    if contact is None:
        return True

    conv = (
        await session.execute(
            select(Conversation).where(
                Conversation.tenant_id == tenant.id,
                Conversation.contact_id == contact.id,
            )
        )
    ).scalar_one_or_none()
    if conv is None:
        return True

    conv.ai_paused = False
    conv.state = "menu"
    conv.paused_at = None
    conv.paused_reason = None
    conv.consecutive_fallbacks = 0
    conv.version += 1
    session.add(
        AuditLog(
            tenant_id=tenant.id,
            actor_type="staff_whatsapp",
            actor_id="authorized_staff",
            action="conversation_resumed",
            resource_type="conversation",
            resource_id=conv.id,
            metadata_json={"via": "whatsapp_command"},
        )
    )
    await session.flush()
    return True


async def process_meta_webhook_event(
    session: AsyncSession,
    payload: dict[str, Any],
    *,
    settings: Settings | None = None,
    llm_client: LLMClient | None = None,
    meta_client: MetaCloudClient | None = None,
    dialect_name: str = "sqlite",
) -> dict[str, int]:
    """Process one durable Meta webhook payload inside an isolated DB session."""
    stats = {
        "messages_processed": 0,
        "messages_deduped": 0,
        "messages_ignored_tenant": 0,
        "statuses_processed": 0,
    }
    batch = parse_meta_webhook_payload(payload)

    for status in batch.statuses:
        await process_status_update(session, status)
        stats["statuses_processed"] += 1

    for parsed in batch.messages:
        tenant = (
            await session.execute(
                select(Tenant).where(
                    Tenant.phone_number_id == parsed.phone_number_id,
                    Tenant.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()
        if tenant is None:
            logger.info("Ignoring inbound message for unknown or inactive phone_number_id")
            stats["messages_ignored_tenant"] += 1
            continue

        # Check inbound idempotency before creating contact/conversation state changes.
        existing = (
            await session.execute(
                select(Message.id).where(Message.wa_message_id == parsed.wa_message_id)
            )
        ).scalar_one_or_none()
        if existing is not None:
            stats["messages_deduped"] += 1
            continue

        # Intercept ONLY /resume command-prefixed messages before normal flows.
        if await _try_handle_staff_resume_command(session, tenant=tenant, parsed=parsed):
            stats["messages_processed"] += 1
            continue

        contact = await _upsert_contact_strict(session, tenant_id=tenant.id, parsed=parsed)
        conversation = await _get_or_create_conversation(
            session, tenant_id=tenant.id, contact_id=contact.id
        )

        inbound_msg = Message(
            tenant_id=tenant.id,
            conversation_id=conversation.id,
            wa_message_id=parsed.wa_message_id,
            direction="inbound",
            sender_type="customer",
            msg_type=parsed.msg_type,
            body=parsed.effective_text or None,
            media_id=parsed.media_id,
            delivery_status="delivered",
            status_timestamp=parsed.timestamp or utc_now(),
        )
        try:
            async with session.begin_nested():
                session.add(inbound_msg)
                await session.flush()
        except IntegrityError:
            # Concurrent replay hit UNIQUE(wa_message_id)
            stats["messages_deduped"] += 1
            continue

        if conversation.ai_paused:
            stats["messages_processed"] += 1
            continue

        # Consent lifecycle: STOP / UNSUBSCRIBE opt-out and START opt-in.
        if is_opt_out_message(parsed.text_body):
            await record_opt_out(session, tenant_id=tenant.id, contact=contact)
            lang = detect_language(parsed.text_body, contact.preferred_language)
            opt_msg = {
                "en": "You have been unsubscribed from automated alerts. Reply START anytime.",
                "hinglish": (
                    "Aap automated alerts se unsubscribe ho gaye hain. "
                    "START likhkar wapas chalu karein."
                ),
                "gu": "તમે ઓટોમેટેડ એલર્ટ્સમાંથી અનસબ્સ્ક્રાઇબ થઈ ગયા છો. ફરી ચાલુ કરવા START લખો.",
            }[lang]
            await enqueue_outbound_message(
                session,
                tenant_id=tenant.id,
                conversation_id=conversation.id,
                idempotency_key=f"optout:{tenant.id}:{parsed.wa_message_id}",
                msg_type="text",
                body=opt_msg,
                payload={"body": opt_msg, "require_consent": False},
                sender_type="bot",
            )
            stats["messages_processed"] += 1
            continue

        if is_opt_in_message(parsed.text_body) and contact.opted_out_at is not None:
            await record_opt_in(session, tenant_id=tenant.id, contact=contact)

        if parsed.is_unsupported:
            reply_text = _unsupported_media_reply(contact.preferred_language)
            await enqueue_outbound_message(
                session,
                tenant_id=tenant.id,
                conversation_id=conversation.id,
                idempotency_key=f"unsupported:{tenant.id}:{parsed.wa_message_id}",
                msg_type="text",
                body=reply_text,
                payload={"body": reply_text},
                sender_type="bot",
            )
            stats["messages_processed"] += 1
            continue

        handled = await try_handle_desk_message(
            session,
            tenant=tenant,
            contact=contact,
            conversation=conversation,
            parsed=parsed,
        )
        if not handled and (tenant.enabled_features_json or {}).get("ai", False):
            await handle_ai_turn(
                session,
                tenant=tenant,
                contact=contact,
                conversation=conversation,
                parsed=parsed,
                settings=settings,
                llm_client=llm_client,
                meta_client=meta_client,
                dialect_name=dialect_name,
            )

        stats["messages_processed"] += 1

    return stats
