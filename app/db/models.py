"""SQLAlchemy 2.0 ORM models for all 17 ziva-api tables with composite FKs."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.datetime_utils import utc_now
from app.db.base import Base
from app.db.types import UTCDateTime

JSONType = JSON().with_variant(JSONB(), "postgresql")


def _uuid() -> str:
    return str(uuid.uuid4())


class Tenant(Base):
    __tablename__ = "tenants"
    __table_args__ = (
        CheckConstraint(
            "plan_code IN ('desk', 'ai', 'flow', 'custom')",
            name="tenant_plan_code",
        ),
        CheckConstraint(
            "subscription_status IN ('active', 'trialing', 'suspended', 'canceled')",
            name="tenant_subscription_status",
        ),
        CheckConstraint(
            "token_health_status IN ('unknown', 'healthy', 'degraded', 'missing')",
            name="tenant_token_health_status",
        ),
        CheckConstraint(
            "escalation_fallback_threshold >= 1",
            name="tenant_fallback_threshold_pos",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    slug: Mapped[str] = mapped_column(String(80), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    plan_code: Mapped[str] = mapped_column(String(20), nullable=False, default="desk")
    enabled_features_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=lambda: {"desk": True, "ai": False, "flow": False}
    )
    usage_limits_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType,
        nullable=False,
        default=lambda: {
            "monthly_ai_reply_limit": 500,
            "per_contact_daily_ai_limit": 25,
            "per_contact_burst_per_min": 5,
        },
    )
    subscription_status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    phone_number_id: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, index=True
    )
    waba_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    access_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_health_status: Mapped[str] = mapped_column(String(20), nullable=False, default="unknown")
    outbound_paused_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)

    razorpay_webhook_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    shopify_webhook_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    stripe_webhook_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    custom_webhook_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)

    menu_config_json: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)
    system_prompt_rules: Mapped[str | None] = mapped_column(Text, nullable=True)
    languages_json: Mapped[list[str]] = mapped_column(
        JSONType, nullable=False, default=lambda: ["en", "hinglish", "gu"]
    )

    staff_notify_whatsapp: Mapped[str | None] = mapped_column(String(32), nullable=True)
    staff_notify_bsuid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    staff_notify_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    staff_notify_webhook_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    google_sheet_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    template_map_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict
    )

    gstin: Mapped[str | None] = mapped_column(String(20), nullable=True)
    legal_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    legal_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    state_code: Mapped[str | None] = mapped_column(String(4), nullable=True)
    invoice_prefix: Mapped[str] = mapped_column(String(8), nullable=False, default="ZIV")
    escalation_fallback_threshold: Mapped[int] = mapped_column(Integer, nullable=False, default=2)

    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now, onupdate=utc_now
    )


class ApiKey(Base):
    __tablename__ = "api_keys"
    __table_args__ = (
        CheckConstraint(
            "scope IN ('platform_admin', 'tenant_admin', 'tenant_read')",
            name="api_key_scope",
        ),
        Index("ix_api_keys_tenant_scope", "tenant_id", "scope"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    scope: Mapped[str] = mapped_column(String(24), nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(24), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)


class Contact(Base):
    __tablename__ = "contacts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_contacts_tenant_id_id"),
        UniqueConstraint("tenant_id", "wa_id", name="uq_contacts_tenant_wa_id"),
        UniqueConstraint("tenant_id", "bsuid", name="uq_contacts_tenant_bsuid"),
        CheckConstraint("wa_id IS NOT NULL OR bsuid IS NOT NULL", name="contact_identity_required"),
        CheckConstraint(
            "consent_status IN ('unknown', 'opted_in', 'opted_out')",
            name="contact_consent_status",
        ),
        Index("ix_contacts_tenant_last_inbound", "tenant_id", "last_inbound_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    wa_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    bsuid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    parent_user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    profile_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    preferred_language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    last_inbound_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    consent_status: Mapped[str] = mapped_column(String(20), nullable=False, default="unknown")
    opted_out_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)


class ConsentRecord(Base):
    __tablename__ = "consent_records"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "contact_id"],
            ["contacts.tenant_id", "contacts.id"],
            ondelete="CASCADE",
            name="fk_consent_records_tenant_contact",
        ),
        CheckConstraint("purpose IN ('service', 'utility', 'marketing')", name="consent_purpose"),
        CheckConstraint("status IN ('opted_in', 'opted_out')", name="consent_status"),
        Index("ix_consent_records_lookup", "tenant_id", "contact_id", "recorded_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    contact_id: Mapped[str] = mapped_column(String(36), nullable=False)
    purpose: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_conversations_tenant_id_id"),
        UniqueConstraint("tenant_id", "contact_id", name="uq_conversations_tenant_contact"),
        ForeignKeyConstraint(
            ["tenant_id", "contact_id"],
            ["contacts.tenant_id", "contacts.id"],
            ondelete="CASCADE",
            name="fk_conversations_tenant_contact",
        ),
        CheckConstraint(
            "state IN ('menu', 'collecting_lead', 'ai_active', 'paused')",
            name="conversation_state",
        ),
        Index("ix_conversations_tenant_paused", "tenant_id", "ai_paused"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    contact_id: Mapped[str] = mapped_column(String(36), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="menu")
    state_data_json: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)
    ai_paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    paused_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    paused_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    consecutive_fallbacks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now, onupdate=utc_now
    )


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "conversation_id"],
            ["conversations.tenant_id", "conversations.id"],
            ondelete="CASCADE",
            name="fk_messages_tenant_conversation",
        ),
        UniqueConstraint("wa_message_id", name="uq_messages_wa_message_id"),
        UniqueConstraint(
            "tenant_id",
            "internal_idempotency_key",
            name="uq_messages_tenant_idempotency_key",
        ),
        CheckConstraint("direction IN ('inbound', 'outbound')", name="message_direction"),
        CheckConstraint(
            "sender_type IN ('customer', 'bot', 'staff', 'system')",
            name="message_sender_type",
        ),
        CheckConstraint(
            "delivery_status IN ("
            "'pending', 'sending', 'accepted', 'outcome_unknown', 'delivered', 'read', 'failed'"
            ")",
            name="message_delivery_status",
        ),
        Index("ix_messages_tenant_conv_created", "tenant_id", "conversation_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    conversation_id: Mapped[str] = mapped_column(String(36), nullable=False)
    wa_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    internal_idempotency_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    direction: Mapped[str] = mapped_column(String(16), nullable=False)
    sender_type: Mapped[str] = mapped_column(String(16), nullable=False)
    msg_type: Mapped[str] = mapped_column(String(32), nullable=False)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    delivery_status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    status_timestamp: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    token_usage_json: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)


class Lead(Base):
    __tablename__ = "leads"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "contact_id"],
            ["contacts.tenant_id", "contacts.id"],
            ondelete="CASCADE",
            name="fk_leads_tenant_contact",
        ),
        CheckConstraint(
            "sheets_sync_status IN ('pending', 'synced', 'failed', 'skipped')",
            name="lead_sheets_sync_status",
        ),
        Index("ix_leads_tenant_sheets_status", "tenant_id", "sheets_sync_status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    contact_id: Mapped[str] = mapped_column(String(36), nullable=False)
    conversation_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True
    )
    name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    company: Mapped[str | None] = mapped_column(String(160), nullable=True)
    intent: Mapped[str | None] = mapped_column(String(160), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    sheets_sync_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    sheets_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sheets_last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    sheets_next_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)


class KnowledgeDocument(Base):
    __tablename__ = "knowledge_documents"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_knowledge_documents_tenant_id_id"),
        Index("ix_knowledge_documents_tenant_updated", "tenant_id", "updated_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    sha256_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    raw_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    structured_items_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONType, nullable=False, default=list
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now, onupdate=utc_now
    )


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["knowledge_documents.tenant_id", "knowledge_documents.id"],
            ondelete="CASCADE",
            name="fk_knowledge_chunks_tenant_doc",
        ),
        Index("ix_knowledge_chunks_tenant_doc_idx", "tenant_id", "document_id", "chunk_index"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    document_id: Mapped[str] = mapped_column(String(36), nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    source_ref: Mapped[str] = mapped_column(String(120), nullable=False)
    chunk_text: Mapped[str] = mapped_column(Text, nullable=False)
    keywords_json: Mapped[list[str]] = mapped_column(JSONType, nullable=False, default=list)
    token_estimate: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now, onupdate=utc_now
    )


class MessageTemplate(Base):
    __tablename__ = "message_templates"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "name",
            "language_code",
            name="uq_message_templates_tenant_name_lang",
        ),
        CheckConstraint(
            "category IN ('UTILITY', 'AUTHENTICATION', 'MARKETING')",
            name="template_category",
        ),
        CheckConstraint(
            "approval_status IN ('pending', 'approved', 'rejected', 'paused')",
            name="template_approval_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    language_code: Mapped[str] = mapped_column(String(16), nullable=False, default="en")
    category: Mapped[str] = mapped_column(String(20), nullable=False, default="UTILITY")
    approval_status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    param_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now, onupdate=utc_now
    )


class FlowEvent(Base):
    __tablename__ = "flow_events"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_flow_events_tenant_id_id"),
        UniqueConstraint(
            "tenant_id",
            "source",
            "external_event_id",
            name="uq_flow_events_tenant_source_ext",
        ),
        CheckConstraint(
            "source IN ('shopify', 'razorpay', 'stripe', 'custom')",
            name="flow_event_source",
        ),
        CheckConstraint(
            "status IN ('received', 'processed', 'failed', 'scrubbed')",
            name="flow_event_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source: Mapped[str] = mapped_column(String(24), nullable=False)
    external_event_id: Mapped[str] = mapped_column(String(160), nullable=False)
    event_type: Mapped[str] = mapped_column(String(120), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="received")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)


class Invoice(Base):
    __tablename__ = "invoices"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "financial_year",
            "invoice_number",
            name="uq_invoices_tenant_fy_number",
        ),
        UniqueConstraint("flow_event_id", name="uq_invoices_flow_event_id"),
        CheckConstraint("status IN ('issued', 'cancelled')", name="invoice_status"),
        CheckConstraint("length(invoice_number) <= 16", name="invoice_number_max_len"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    flow_event_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("flow_events.id", ondelete="SET NULL"), nullable=True
    )
    # Single-column nullable FK; tenant match validated strictly in service layer.
    contact_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("contacts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    financial_year: Mapped[str] = mapped_column(String(7), nullable=False)
    invoice_number: Mapped[str] = mapped_column(String(16), nullable=False)
    seller_snapshot_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict
    )
    buyer_name: Mapped[str] = mapped_column(String(200), nullable=False)
    buyer_gstin: Mapped[str | None] = mapped_column(String(20), nullable=True)
    buyer_address: Mapped[str] = mapped_column(Text, nullable=False)
    place_of_supply_code: Mapped[str] = mapped_column(String(4), nullable=False)
    is_interstate: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reverse_charge: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    line_items_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONType, nullable=False, default=list
    )
    taxable_value: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    cgst_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    sgst_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    igst_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    rounding_adjustment: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    total_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    pdf_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    meta_media_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="issued")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)


class WebhookEvent(Base):
    __tablename__ = "webhook_events"
    __table_args__ = (
        CheckConstraint(
            "provider IN ('meta', 'razorpay', 'shopify', 'stripe', 'custom')",
            name="webhook_event_provider",
        ),
        CheckConstraint(
            "status IN ('pending', 'processing', 'processed', 'failed', 'dead_letter')",
            name="webhook_event_status",
        ),
        Index("ix_webhook_events_claim", "status", "next_retry_at", "lease_until"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="SET NULL"), nullable=True, index=True
    )
    provider: Mapped[str] = mapped_column(String(24), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(192), unique=True, nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
    processed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        CheckConstraint(
            "status IN ("
            "'pending', 'processing', 'processed', 'outcome_unknown', 'failed', 'dead_letter'"
            ")",
            name="outbox_event_status",
        ),
        Index("ix_outbox_events_claim", "status", "next_retry_at", "lease_until"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(192), unique=True, nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
    processed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class NotificationAttempt(Base):
    __tablename__ = "notification_attempts"
    __table_args__ = (
        CheckConstraint(
            "channel IN ('whatsapp', 'whatsapp_template', 'email', 'webhook')",
            name="notification_channel",
        ),
        Index("ix_notification_attempts_lookup", "tenant_id", "conversation_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    conversation_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    channel: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)


class TenantUsage(Base):
    __tablename__ = "tenant_usage"
    __table_args__ = (
        UniqueConstraint("tenant_id", "period_month", name="uq_tenant_usage_tenant_period"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    period_month: Mapped[str] = mapped_column(String(7), nullable=False)
    ai_replies_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    quota_80_alert_sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    llm_input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    llm_output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    outbound_service_messages: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    outbound_template_messages: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now, onupdate=utc_now
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        CheckConstraint(
            "actor_type IN ('api_key', 'staff_whatsapp', 'system')",
            name="audit_log_actor_type",
        ),
        Index("ix_audit_logs_tenant_created", "tenant_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="SET NULL"), nullable=True
    )
    actor_type: Mapped[str] = mapped_column(String(24), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(128), nullable=False)
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
