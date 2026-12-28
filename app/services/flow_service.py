"""Ziva Flow event processor: Utility templates, external payment links, GST invoice dispatch."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.meta_client import MetaCloudClient
from app.core.config import Settings, get_settings
from app.core.errors import CredentialUnavailableError, PolicyBlockedError
from app.db.models import Contact, Conversation, FlowEvent, MessageTemplate, Tenant
from app.services.invoice_service import create_or_get_gst_invoice
from app.services.outbound_policy import (
    check_outbound_policy,
    enqueue_outbound_message,
    resolve_tenant_access_token,
)

logger = logging.getLogger(__name__)


def _digits_only(val: Any) -> str | None:
    if not val:
        return None
    digits = "".join(ch for ch in str(val) if ch.isdigit())
    return digits or None


async def _find_or_create_flow_contact(
    session: AsyncSession,
    *,
    tenant_id: str,
    wa_id: str | None,
    bsuid: str | None,
    buyer_name: str | None,
) -> Contact | None:
    if not wa_id and not bsuid:
        return None
    contact: Contact | None = None
    if wa_id:
        contact = (
            await session.execute(
                select(Contact).where(Contact.tenant_id == tenant_id, Contact.wa_id == wa_id)
            )
        ).scalar_one_or_none()
    if contact is None and bsuid:
        contact = (
            await session.execute(
                select(Contact).where(Contact.tenant_id == tenant_id, Contact.bsuid == bsuid)
            )
        ).scalar_one_or_none()
    if contact is None:
        contact = Contact(
            tenant_id=tenant_id,
            wa_id=wa_id,
            bsuid=bsuid,
            profile_name=buyer_name,
        )
        session.add(contact)
        await session.flush()
    return contact


async def _get_or_create_conv(
    session: AsyncSession, *, tenant_id: str, contact_id: str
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
        conv = Conversation(tenant_id=tenant_id, contact_id=contact_id, state="menu")
        session.add(conv)
        await session.flush()
    return conv


async def process_flow_webhook_event(
    session: AsyncSession,
    *,
    payload: dict[str, Any],
    settings: Settings | None = None,
    meta_client: MetaCloudClient | None = None,
) -> str:
    """Process a verified, durably stored Flow webhook event.

    Supports:
    - Externally supplied payment links (v1 dispatches links, does not create them)
    - Order / dispatch Utility template updates
    - Automated GST invoice PDF generation + Meta media upload + WhatsApp delivery
    """
    cfg = settings or get_settings()
    mc = meta_client or MetaCloudClient(cfg)

    flow_event_id = payload.get("flow_event_id")
    if not flow_event_id:
        return "ignored_missing_flow_event_id"

    flow_ev = (
        await session.execute(select(FlowEvent).where(FlowEvent.id == flow_event_id))
    ).scalar_one_or_none()
    if flow_ev is None or flow_ev.status == "scrubbed":
        return "ignored_scrubbed"
    if flow_ev.status == "processed":
        return "already_processed"

    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == flow_ev.tenant_id))
    ).scalar_one_or_none()
    if tenant is None or not tenant.is_active:
        flow_ev.status = "failed"
        return "tenant_inactive"

    if not (tenant.enabled_features_json or {}).get("flow", False):
        flow_ev.status = "failed"
        return "flow_feature_disabled"

    data = flow_ev.payload_json or {}
    wa_id = _digits_only(data.get("customer_phone") or data.get("wa_id"))
    bsuid = str(data.get("customer_bsuid") or data.get("bsuid") or "").strip() or None
    buyer_name = str(data.get("buyer_name") or data.get("customer_name") or "Customer")

    contact = await _find_or_create_flow_contact(
        session, tenant_id=tenant.id, wa_id=wa_id, bsuid=bsuid, buyer_name=buyer_name
    )
    if contact is None:
        flow_ev.status = "failed"
        return "missing_recipient"

    conv = await _get_or_create_conv(session, tenant_id=tenant.id, contact_id=contact.id)
    tpl_map = tenant.template_map_json or {}

    # 1. Invoice generation when line_items provided
    line_items = data.get("line_items")
    if isinstance(line_items, list) and line_items:
        invoice, pdf_bytes = await create_or_get_gst_invoice(
            session,
            tenant=tenant,
            flow_event_id=flow_ev.id,
            contact=contact,
            buyer_name=buyer_name,
            buyer_gstin=data.get("buyer_gstin"),
            buyer_address=str(data.get("buyer_address") or "N/A"),
            place_of_supply_code=str(data.get("place_of_supply_code") or tenant.state_code or "24"),
            line_items_input=line_items,
            reverse_charge=bool(data.get("reverse_charge", False)),
        )
        inv_filename = f"{invoice.invoice_number.replace('/', '_')}.pdf"
        media_id: str | None = invoice.meta_media_id
        if not media_id:
            try:
                access_token = resolve_tenant_access_token(tenant, cfg)
                up_res = await mc.upload_media(
                    phone_number_id=tenant.phone_number_id,
                    access_token=access_token,
                    filename=inv_filename,
                    content=pdf_bytes,
                )
                if up_res.accepted and up_res.media_id:
                    media_id = up_res.media_id
                    invoice.meta_media_id = media_id
            except CredentialUnavailableError:
                logger.warning("Cannot upload invoice PDF; tenant credentials unavailable")

        if media_id:
            inv_tpl = str(tpl_map.get("invoice", "gst_invoice_delivery"))
            tpl_row = (
                await session.execute(
                    select(MessageTemplate).where(
                        MessageTemplate.tenant_id == tenant.id,
                        MessageTemplate.name == inv_tpl,
                        MessageTemplate.approval_status == "approved",
                    )
                )
            ).scalar_one_or_none()
            if tpl_row is not None:
                await enqueue_outbound_message(
                    session,
                    tenant_id=tenant.id,
                    conversation_id=conv.id,
                    idempotency_key=f"flow_inv:{flow_ev.id}",
                    msg_type="template",
                    body=f"GST Invoice {invoice.invoice_number}",
                    payload={
                        "template_name": tpl_row.name,
                        "language_code": tpl_row.language_code,
                        "body_params": [invoice.invoice_number, f"INR {invoice.total_amount}"],
                        "document_media_id": media_id,
                        "document_filename": inv_filename,
                        "allow_when_paused": True,
                    },
                    sender_type="system",
                )
            else:
                try:
                    await check_outbound_policy(
                        session, tenant=tenant, contact=contact, msg_type="document"
                    )
                    await enqueue_outbound_message(
                        session,
                        tenant_id=tenant.id,
                        conversation_id=conv.id,
                        idempotency_key=f"flow_inv:{flow_ev.id}",
                        msg_type="document",
                        body=f"GST Invoice {invoice.invoice_number}",
                        payload={
                            "media_id": media_id,
                            "filename": inv_filename,
                            "caption": f"Tax Invoice {invoice.invoice_number}",
                            "allow_when_paused": True,
                        },
                        sender_type="system",
                    )
                except PolicyBlockedError:
                    logger.info("Outside 24h and no approved invoice template; PDF retained in DB")
        flow_ev.status = "processed"
        return "processed_invoice"

    # 2. Externally supplied payment link or order update Utility template
    if data.get("payment_link"):
        tpl_name = str(tpl_map.get("payment_link", "payment_link_reminder"))
        params = [buyer_name, str(data.get("order_ref") or "-"), str(data["payment_link"])]
    else:
        tpl_name = str(tpl_map.get("order_update", "order_dispatch_update"))
        params = [
            buyer_name,
            str(data.get("order_ref") or flow_ev.external_event_id),
            str(data.get("status") or flow_ev.event_type),
        ]

    tpl_row = (
        await session.execute(
            select(MessageTemplate).where(
                MessageTemplate.tenant_id == tenant.id,
                MessageTemplate.name == tpl_name,
                MessageTemplate.approval_status == "approved",
            )
        )
    ).scalar_one_or_none()
    if tpl_row is not None:
        await enqueue_outbound_message(
            session,
            tenant_id=tenant.id,
            conversation_id=conv.id,
            idempotency_key=f"flow_tpl:{flow_ev.id}",
            msg_type="template",
            body=f"Template {tpl_row.name}",
            payload={
                "template_name": tpl_row.name,
                "language_code": tpl_row.language_code,
                "body_params": params,
                "require_consent": False,
                "allow_when_paused": True,
            },
            sender_type="system",
        )
    flow_ev.status = "processed"
    return "processed_flow_event"
