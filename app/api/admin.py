"""Admin REST API with API key RBAC, rate limiting, secret encryption, and audit logs."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import (
    AuthenticatedPrincipal,
    ensure_tenant_read,
    ensure_tenant_write,
    require_api_key,
    require_platform_admin,
)
from app.core.config import get_settings
from app.core.crypto import TokenCipher, generate_api_key
from app.core.datetime_utils import utc_now
from app.db.models import (
    ApiKey,
    AuditLog,
    Contact,
    Conversation,
    FlowEvent,
    Invoice,
    KnowledgeChunk,
    KnowledgeDocument,
    Lead,
    Message,
    MessageTemplate,
    Tenant,
    TenantUsage,
)
from app.db.session import get_db_session
from app.services.deletion_service import delete_tenant_contact_data
from app.services.desk_service import validate_menu_config
from app.services.knowledge_service import ingest_pdf_document
from app.services.outbound_policy import (
    check_outbound_policy,
    enqueue_outbound_message,
)

router = APIRouter(prefix="/admin", tags=["admin"])


def _encrypt_optional(raw: str | None) -> str | None:
    if raw is None or not raw.strip():
        return None
    settings = get_settings()
    return TokenCipher(settings.encryption_key_list).encrypt(raw.strip())


def _digits_only(value: str | None) -> str | None:
    if not value:
        return None
    digits = "".join(ch for ch in value if ch.isdigit())
    return digits or None


def _tenant_to_dict(t: Tenant) -> dict[str, Any]:
    return {
        "id": t.id,
        "slug": t.slug,
        "name": t.name,
        "plan_code": t.plan_code,
        "enabled_features_json": t.enabled_features_json,
        "usage_limits_json": t.usage_limits_json,
        "subscription_status": t.subscription_status,
        "phone_number_id": t.phone_number_id,
        "waba_id": t.waba_id,
        "token_health_status": t.token_health_status,
        "outbound_paused_reason": t.outbound_paused_reason,
        "has_access_token": bool(t.access_token_encrypted),
        "has_razorpay_secret": bool(t.razorpay_webhook_secret_encrypted),
        "has_shopify_secret": bool(t.shopify_webhook_secret_encrypted),
        "has_stripe_secret": bool(t.stripe_webhook_secret_encrypted),
        "has_custom_secret": bool(t.custom_webhook_secret_encrypted),
        "menu_config_json": t.menu_config_json,
        "system_prompt_rules": t.system_prompt_rules,
        "languages_json": t.languages_json,
        "staff_notify_whatsapp": t.staff_notify_whatsapp,
        "staff_notify_bsuid": t.staff_notify_bsuid,
        "staff_notify_email": t.staff_notify_email,
        "staff_notify_webhook_url": t.staff_notify_webhook_url,
        "google_sheet_id": t.google_sheet_id,
        "template_map_json": t.template_map_json,
        "gstin": t.gstin,
        "legal_name": t.legal_name,
        "legal_address": t.legal_address,
        "state_code": t.state_code,
        "invoice_prefix": t.invoice_prefix,
        "escalation_fallback_threshold": t.escalation_fallback_threshold,
        "is_active": t.is_active,
        "created_at": t.created_at.isoformat() if t.created_at else None,
        "updated_at": t.updated_at.isoformat() if t.updated_at else None,
    }


def _audit(
    session: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    tenant_id: str | None,
    action: str,
    resource_type: str,
    resource_id: str | None,
    metadata: dict[str, Any] | None = None,
) -> None:
    session.add(
        AuditLog(
            tenant_id=tenant_id,
            actor_type="api_key",
            actor_id=principal.actor_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            metadata_json=metadata or {},
        )
    )


class TenantCreateRequest(BaseModel):
    slug: str = Field(min_length=2, max_length=80, pattern=r"^[a-z0-9-]+$")
    name: str = Field(min_length=1, max_length=160)
    plan_code: Literal["desk", "ai", "flow", "custom"] = "desk"
    enabled_features_json: dict[str, bool] = Field(
        default_factory=lambda: {"desk": True, "ai": False, "flow": False}
    )
    usage_limits_json: dict[str, int] = Field(
        default_factory=lambda: {
            "monthly_ai_reply_limit": 500,
            "per_contact_daily_ai_limit": 25,
            "per_contact_burst_per_min": 5,
        }
    )
    subscription_status: Literal["active", "trialing", "suspended", "canceled"] = "active"
    phone_number_id: str = Field(min_length=3, max_length=64)
    waba_id: str | None = Field(default=None, max_length=64)
    access_token: str | None = None
    razorpay_webhook_secret: str | None = None
    shopify_webhook_secret: str | None = None
    stripe_webhook_secret: str | None = None
    custom_webhook_secret: str | None = None
    menu_config_json: dict[str, Any] = Field(default_factory=dict)
    system_prompt_rules: str | None = None
    languages_json: list[str] = Field(default_factory=lambda: ["en", "hinglish", "gu"])
    staff_notify_whatsapp: str | None = None
    staff_notify_bsuid: str | None = None
    staff_notify_email: str | None = None
    staff_notify_webhook_url: str | None = None
    google_sheet_id: str | None = None
    template_map_json: dict[str, Any] = Field(default_factory=dict)
    gstin: str | None = None
    legal_name: str | None = None
    legal_address: str | None = None
    state_code: str | None = None
    invoice_prefix: str = Field(default="ZIV", min_length=1, max_length=8)
    escalation_fallback_threshold: int = Field(default=2, ge=1, le=10)

    @model_validator(mode="after")
    def _validate_menu(self) -> TenantCreateRequest:
        if self.menu_config_json:
            validate_menu_config(self.menu_config_json)
        return self


class TenantUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    plan_code: Literal["desk", "ai", "flow", "custom"] | None = None
    enabled_features_json: dict[str, bool] | None = None
    usage_limits_json: dict[str, int] | None = None
    subscription_status: Literal["active", "trialing", "suspended", "canceled"] | None = None
    phone_number_id: str | None = Field(default=None, min_length=3, max_length=64)
    waba_id: str | None = None
    access_token: str | None = None
    razorpay_webhook_secret: str | None = None
    shopify_webhook_secret: str | None = None
    stripe_webhook_secret: str | None = None
    custom_webhook_secret: str | None = None
    menu_config_json: dict[str, Any] | None = None
    system_prompt_rules: str | None = None
    languages_json: list[str] | None = None
    staff_notify_whatsapp: str | None = None
    staff_notify_bsuid: str | None = None
    staff_notify_email: str | None = None
    staff_notify_webhook_url: str | None = None
    google_sheet_id: str | None = None
    template_map_json: dict[str, Any] | None = None
    gstin: str | None = None
    legal_name: str | None = None
    legal_address: str | None = None
    state_code: str | None = None
    invoice_prefix: str | None = Field(default=None, min_length=1, max_length=8)
    escalation_fallback_threshold: int | None = Field(default=None, ge=1, le=10)
    outbound_paused_reason: str | None = None
    token_health_status: Literal["unknown", "healthy", "degraded", "missing"] | None = None
    is_active: bool | None = None

    @model_validator(mode="after")
    def _validate_menu(self) -> TenantUpdateRequest:
        if self.menu_config_json is not None:
            validate_menu_config(self.menu_config_json)
        return self


class ApiKeyCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    scope: Literal["platform_admin", "tenant_admin", "tenant_read"] = "tenant_read"
    expires_at: datetime | None = None


class TemplateUpsertRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    language_code: str = Field(default="en", min_length=2, max_length=16)
    category: Literal["UTILITY", "AUTHENTICATION", "MARKETING"] = "UTILITY"
    approval_status: Literal["pending", "approved", "rejected", "paused"] = "pending"
    param_count: int = Field(default=0, ge=0, le=20)


class TemplateUpdateRequest(BaseModel):
    category: Literal["UTILITY", "AUTHENTICATION", "MARKETING"] | None = None
    approval_status: Literal["pending", "approved", "rejected", "paused"] | None = None
    param_count: int | None = Field(default=None, ge=0, le=20)


@router.post("/tenants", status_code=201)
async def create_tenant(
    body: TenantCreateRequest,
    principal: AuthenticatedPrincipal = Depends(require_platform_admin),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    tenant = Tenant(
        slug=body.slug,
        name=body.name,
        plan_code=body.plan_code,
        enabled_features_json=body.enabled_features_json,
        usage_limits_json=body.usage_limits_json,
        subscription_status=body.subscription_status,
        phone_number_id=body.phone_number_id,
        waba_id=body.waba_id,
        access_token_encrypted=_encrypt_optional(body.access_token),
        token_health_status="unknown" if body.access_token else "missing",
        razorpay_webhook_secret_encrypted=_encrypt_optional(body.razorpay_webhook_secret),
        shopify_webhook_secret_encrypted=_encrypt_optional(body.shopify_webhook_secret),
        stripe_webhook_secret_encrypted=_encrypt_optional(body.stripe_webhook_secret),
        custom_webhook_secret_encrypted=_encrypt_optional(body.custom_webhook_secret),
        menu_config_json=body.menu_config_json,
        system_prompt_rules=body.system_prompt_rules,
        languages_json=body.languages_json,
        staff_notify_whatsapp=_digits_only(body.staff_notify_whatsapp),
        staff_notify_bsuid=body.staff_notify_bsuid,
        staff_notify_email=body.staff_notify_email,
        staff_notify_webhook_url=body.staff_notify_webhook_url,
        google_sheet_id=body.google_sheet_id,
        template_map_json=body.template_map_json,
        gstin=body.gstin,
        legal_name=body.legal_name,
        legal_address=body.legal_address,
        state_code=body.state_code,
        invoice_prefix=body.invoice_prefix,
        escalation_fallback_threshold=body.escalation_fallback_threshold,
    )
    session.add(tenant)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail="Tenant slug or phone_number_id already exists.",
        ) from None

    _audit(
        session,
        principal=principal,
        tenant_id=tenant.id,
        action="tenant_created",
        resource_type="tenant",
        resource_id=tenant.id,
        metadata={"slug": tenant.slug, "plan_code": tenant.plan_code},
    )
    await session.commit()
    await session.refresh(tenant)
    return _tenant_to_dict(tenant)


@router.get("/tenants")
async def list_tenants(
    _principal: AuthenticatedPrincipal = Depends(require_platform_admin),
    session: AsyncSession = Depends(get_db_session),
) -> list[dict[str, Any]]:
    rows = (await session.execute(select(Tenant).order_by(Tenant.created_at.asc()))).scalars().all()
    return [_tenant_to_dict(t) for t in rows]


@router.get("/tenants/{tenant_id}")
async def get_tenant(
    tenant_id: str,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    ensure_tenant_read(principal, tenant_id)
    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    return _tenant_to_dict(tenant)


@router.patch("/tenants/{tenant_id}")
async def update_tenant(
    tenant_id: str,
    body: TenantUpdateRequest,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    ensure_tenant_write(principal, tenant_id)
    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")

    updates = body.model_dump(exclude_unset=True)
    changed_fields: list[str] = []
    if "access_token" in updates:
        raw_tok = updates.pop("access_token")
        tenant.access_token_encrypted = _encrypt_optional(raw_tok)
        tenant.token_health_status = "unknown" if raw_tok else "missing"
        changed_fields.append("access_token")
    if "razorpay_webhook_secret" in updates:
        tenant.razorpay_webhook_secret_encrypted = _encrypt_optional(
            updates.pop("razorpay_webhook_secret")
        )
        changed_fields.append("razorpay_webhook_secret")
    if "shopify_webhook_secret" in updates:
        tenant.shopify_webhook_secret_encrypted = _encrypt_optional(
            updates.pop("shopify_webhook_secret")
        )
        changed_fields.append("shopify_webhook_secret")
    if "stripe_webhook_secret" in updates:
        tenant.stripe_webhook_secret_encrypted = _encrypt_optional(
            updates.pop("stripe_webhook_secret")
        )
        changed_fields.append("stripe_webhook_secret")
    if "custom_webhook_secret" in updates:
        tenant.custom_webhook_secret_encrypted = _encrypt_optional(
            updates.pop("custom_webhook_secret")
        )
        changed_fields.append("custom_webhook_secret")

    for field_name, value in updates.items():
        if field_name == "staff_notify_whatsapp":
            tenant.staff_notify_whatsapp = _digits_only(value)
        else:
            setattr(tenant, field_name, value)
        changed_fields.append(field_name)

    _audit(
        session,
        principal=principal,
        tenant_id=tenant.id,
        action="tenant_updated",
        resource_type="tenant",
        resource_id=tenant.id,
        metadata={"fields": changed_fields},
    )
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="Conflicting unique tenant field.") from None
    await session.refresh(tenant)
    return _tenant_to_dict(tenant)


@router.delete("/tenants/{tenant_id}")
async def delete_tenant(
    tenant_id: str,
    hard: bool = Query(default=False),
    principal: AuthenticatedPrincipal = Depends(require_platform_admin),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    if hard:
        await session.delete(tenant)
        _audit(
            session,
            principal=principal,
            tenant_id=None,
            action="tenant_hard_deleted",
            resource_type="tenant",
            resource_id=tenant_id,
        )
    else:
        tenant.is_active = False
        _audit(
            session,
            principal=principal,
            tenant_id=tenant.id,
            action="tenant_deactivated",
            resource_type="tenant",
            resource_id=tenant.id,
        )
    await session.commit()
    return {"status": "deleted" if hard else "deactivated", "tenant_id": tenant_id}


@router.get("/tenants/{tenant_id}/api-keys")
async def list_api_keys(
    tenant_id: str,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> list[dict[str, Any]]:
    ensure_tenant_write(principal, tenant_id)
    rows = (
        (
            await session.execute(
                select(ApiKey)
                .where(ApiKey.tenant_id == tenant_id)
                .order_by(ApiKey.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": k.id,
            "tenant_id": k.tenant_id,
            "name": k.name,
            "scope": k.scope,
            "key_prefix": k.key_prefix,
            "revoked_at": k.revoked_at.isoformat() if k.revoked_at else None,
            "expires_at": k.expires_at.isoformat() if k.expires_at else None,
            "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
            "created_at": k.created_at.isoformat() if k.created_at else None,
        }
        for k in rows
    ]


@router.post("/tenants/{tenant_id}/api-keys", status_code=201)
async def create_api_key(
    tenant_id: str,
    body: ApiKeyCreateRequest,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    ensure_tenant_write(principal, tenant_id)
    if body.scope == "platform_admin" and principal.scope != "platform_admin":
        raise HTTPException(
            status_code=403, detail="Only platform_admin can create platform_admin keys."
        )
    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")

    raw_key, key_prefix, key_hash = generate_api_key("ziva_live")
    api_key = ApiKey(
        tenant_id=None if body.scope == "platform_admin" else tenant_id,
        name=body.name,
        scope=body.scope,
        key_prefix=key_prefix,
        key_hash=key_hash,
        expires_at=body.expires_at,
    )
    session.add(api_key)
    await session.flush()
    _audit(
        session,
        principal=principal,
        tenant_id=tenant_id,
        action="api_key_created",
        resource_type="api_key",
        resource_id=api_key.id,
        metadata={"scope": body.scope, "key_prefix": key_prefix},
    )
    await session.commit()
    return {
        "id": api_key.id,
        "tenant_id": api_key.tenant_id,
        "name": api_key.name,
        "scope": api_key.scope,
        "key_prefix": key_prefix,
        "api_key": raw_key,  # Returned once only.
    }


@router.delete("/tenants/{tenant_id}/api-keys/{key_id}")
async def revoke_api_key(
    tenant_id: str,
    key_id: str,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    ensure_tenant_write(principal, tenant_id)
    api_key = (
        await session.execute(
            select(ApiKey).where(ApiKey.id == key_id, ApiKey.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()
    if api_key is None:
        raise HTTPException(status_code=404, detail="API key not found.")
    api_key.revoked_at = utc_now()
    _audit(
        session,
        principal=principal,
        tenant_id=tenant_id,
        action="api_key_revoked",
        resource_type="api_key",
        resource_id=api_key.id,
    )
    await session.commit()
    return {"status": "revoked", "id": api_key.id}


@router.get("/tenants/{tenant_id}/templates")
async def list_templates(
    tenant_id: str,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> list[dict[str, Any]]:
    ensure_tenant_read(principal, tenant_id)
    rows = (
        (
            await session.execute(
                select(MessageTemplate)
                .where(MessageTemplate.tenant_id == tenant_id)
                .order_by(MessageTemplate.name.asc())
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": tpl.id,
            "tenant_id": tpl.tenant_id,
            "name": tpl.name,
            "language_code": tpl.language_code,
            "category": tpl.category,
            "approval_status": tpl.approval_status,
            "param_count": tpl.param_count,
            "updated_at": tpl.updated_at.isoformat() if tpl.updated_at else None,
        }
        for tpl in rows
    ]


@router.post("/tenants/{tenant_id}/templates", status_code=201)
async def upsert_template(
    tenant_id: str,
    body: TemplateUpsertRequest,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    ensure_tenant_write(principal, tenant_id)
    existing = (
        await session.execute(
            select(MessageTemplate).where(
                MessageTemplate.tenant_id == tenant_id,
                MessageTemplate.name == body.name,
                MessageTemplate.language_code == body.language_code,
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        tpl = MessageTemplate(
            tenant_id=tenant_id,
            name=body.name,
            language_code=body.language_code,
            category=body.category,
            approval_status=body.approval_status,
            param_count=body.param_count,
        )
        session.add(tpl)
        await session.flush()
    else:
        tpl = existing
        tpl.category = body.category
        tpl.approval_status = body.approval_status
        tpl.param_count = body.param_count
        await session.flush()

    _audit(
        session,
        principal=principal,
        tenant_id=tenant_id,
        action="template_upserted",
        resource_type="message_template",
        resource_id=tpl.id,
        metadata={"name": tpl.name, "approval_status": tpl.approval_status},
    )
    await session.commit()
    return {
        "id": tpl.id,
        "tenant_id": tpl.tenant_id,
        "name": tpl.name,
        "language_code": tpl.language_code,
        "category": tpl.category,
        "approval_status": tpl.approval_status,
        "param_count": tpl.param_count,
    }


@router.patch("/tenants/{tenant_id}/templates/{template_id}")
async def update_template(
    tenant_id: str,
    template_id: str,
    body: TemplateUpdateRequest,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    ensure_tenant_write(principal, tenant_id)
    tpl = (
        await session.execute(
            select(MessageTemplate).where(
                MessageTemplate.id == template_id,
                MessageTemplate.tenant_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if tpl is None:
        raise HTTPException(status_code=404, detail="Template not found.")
    for k, v in body.model_dump(exclude_unset=True).items():
        setattr(tpl, k, v)
    _audit(
        session,
        principal=principal,
        tenant_id=tenant_id,
        action="template_updated",
        resource_type="message_template",
        resource_id=tpl.id,
    )
    await session.commit()
    return {
        "id": tpl.id,
        "name": tpl.name,
        "language_code": tpl.language_code,
        "category": tpl.category,
        "approval_status": tpl.approval_status,
        "param_count": tpl.param_count,
    }


@router.delete("/tenants/{tenant_id}/templates/{template_id}")
async def delete_template(
    tenant_id: str,
    template_id: str,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    ensure_tenant_write(principal, tenant_id)
    tpl = (
        await session.execute(
            select(MessageTemplate).where(
                MessageTemplate.id == template_id,
                MessageTemplate.tenant_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if tpl is None:
        raise HTTPException(status_code=404, detail="Template not found.")
    await session.delete(tpl)
    _audit(
        session,
        principal=principal,
        tenant_id=tenant_id,
        action="template_deleted",
        resource_type="message_template",
        resource_id=template_id,
    )
    await session.commit()
    return {"status": "deleted", "id": template_id}


@router.get("/tenants/{tenant_id}/leads")
async def list_leads(
    tenant_id: str,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> list[dict[str, Any]]:
    ensure_tenant_read(principal, tenant_id)
    rows = (
        (
            await session.execute(
                select(Lead).where(Lead.tenant_id == tenant_id).order_by(Lead.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": ld.id,
            "tenant_id": ld.tenant_id,
            "contact_id": ld.contact_id,
            "conversation_id": ld.conversation_id,
            "name": ld.name,
            "phone": ld.phone,
            "company": ld.company,
            "intent": ld.intent,
            "notes": ld.notes,
            "sheets_sync_status": ld.sheets_sync_status,
            "sheets_attempts": ld.sheets_attempts,
            "sheets_last_error": ld.sheets_last_error,
            "created_at": ld.created_at.isoformat() if ld.created_at else None,
        }
        for ld in rows
    ]


@router.get("/tenants/{tenant_id}/usage")
async def list_usage(
    tenant_id: str,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> list[dict[str, Any]]:
    ensure_tenant_read(principal, tenant_id)
    rows = (
        (
            await session.execute(
                select(TenantUsage)
                .where(TenantUsage.tenant_id == tenant_id)
                .order_by(TenantUsage.period_month.desc())
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "period_month": u.period_month,
            "ai_replies_used": u.ai_replies_used,
            "quota_80_alert_sent_at": (
                u.quota_80_alert_sent_at.isoformat() if u.quota_80_alert_sent_at else None
            ),
            "llm_input_tokens": u.llm_input_tokens,
            "llm_output_tokens": u.llm_output_tokens,
            "outbound_service_messages": u.outbound_service_messages,
            "outbound_template_messages": u.outbound_template_messages,
        }
        for u in rows
    ]


@router.post("/tenants/{tenant_id}/knowledge/upload", status_code=201)
async def upload_knowledge_pdf(
    tenant_id: str,
    request: Request,
    file: UploadFile = File(...),
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    ensure_tenant_write(principal, tenant_id)
    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")

    settings = getattr(request.app.state, "settings", None) or get_settings()
    content = await file.read(settings.max_pdf_upload_bytes + 1)
    doc, chunk_count = await ingest_pdf_document(
        session,
        tenant_id=tenant_id,
        filename=file.filename or "rate_card.pdf",
        content=content,
        max_bytes=settings.max_pdf_upload_bytes,
        max_pages=settings.max_pdf_pages,
    )
    _audit(
        session,
        principal=principal,
        tenant_id=tenant_id,
        action="knowledge_pdf_uploaded",
        resource_type="knowledge_document",
        resource_id=doc.id,
        metadata={"filename": doc.filename, "pages": doc.page_count, "chunks": chunk_count},
    )
    await session.commit()
    return {
        "id": doc.id,
        "tenant_id": doc.tenant_id,
        "filename": doc.filename,
        "sha256_hash": doc.sha256_hash,
        "page_count": doc.page_count,
        "chunk_count": chunk_count,
    }


@router.get("/tenants/{tenant_id}/knowledge")
async def list_knowledge_docs(
    tenant_id: str,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> list[dict[str, Any]]:
    ensure_tenant_read(principal, tenant_id)
    docs = (
        (
            await session.execute(
                select(KnowledgeDocument)
                .where(KnowledgeDocument.tenant_id == tenant_id)
                .order_by(KnowledgeDocument.updated_at.desc())
            )
        )
        .scalars()
        .all()
    )
    results: list[dict[str, Any]] = []
    for doc in docs:
        chunk_count = (
            await session.execute(
                select(func.count())
                .select_from(KnowledgeChunk)
                .where(
                    KnowledgeChunk.tenant_id == tenant_id,
                    KnowledgeChunk.document_id == doc.id,
                )
            )
        ).scalar_one()
        results.append(
            {
                "id": doc.id,
                "filename": doc.filename,
                "sha256_hash": doc.sha256_hash,
                "page_count": doc.page_count,
                "chunk_count": int(chunk_count),
                "updated_at": doc.updated_at.isoformat() if doc.updated_at else None,
            }
        )
    return results


@router.delete("/tenants/{tenant_id}/knowledge/{doc_id}")
async def delete_knowledge_doc(
    tenant_id: str,
    doc_id: str,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    ensure_tenant_write(principal, tenant_id)
    doc = (
        await session.execute(
            select(KnowledgeDocument).where(
                KnowledgeDocument.id == doc_id,
                KnowledgeDocument.tenant_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if doc is None:
        raise HTTPException(status_code=404, detail="Knowledge document not found.")
    await session.delete(doc)
    _audit(
        session,
        principal=principal,
        tenant_id=tenant_id,
        action="knowledge_pdf_deleted",
        resource_type="knowledge_document",
        resource_id=doc_id,
    )
    await session.commit()
    return {"status": "deleted", "id": doc_id}


@router.get("/tenants/{tenant_id}/conversations")
async def list_conversations(
    tenant_id: str,
    paused: bool | None = Query(default=None),
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> list[dict[str, Any]]:
    ensure_tenant_read(principal, tenant_id)
    stmt = select(Conversation).where(Conversation.tenant_id == tenant_id)
    if paused is not None:
        stmt = stmt.where(Conversation.ai_paused.is_(paused))
    rows = (await session.execute(stmt.order_by(Conversation.updated_at.desc()))).scalars().all()
    return [
        {
            "id": c.id,
            "tenant_id": c.tenant_id,
            "contact_id": c.contact_id,
            "state": c.state,
            "ai_paused": c.ai_paused,
            "paused_at": c.paused_at.isoformat() if c.paused_at else None,
            "paused_reason": c.paused_reason,
            "consecutive_fallbacks": c.consecutive_fallbacks,
            "version": c.version,
            "updated_at": c.updated_at.isoformat() if c.updated_at else None,
        }
        for c in rows
    ]


@router.get("/tenants/{tenant_id}/conversations/{conv_id}/messages")
async def list_conversation_messages(
    tenant_id: str,
    conv_id: str,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> list[dict[str, Any]]:
    ensure_tenant_read(principal, tenant_id)
    conv = (
        await session.execute(
            select(Conversation).where(
                Conversation.id == conv_id,
                Conversation.tenant_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    rows = (
        (
            await session.execute(
                select(Message)
                .where(Message.tenant_id == tenant_id, Message.conversation_id == conv_id)
                .order_by(Message.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": m.id,
            "wa_message_id": m.wa_message_id,
            "direction": m.direction,
            "sender_type": m.sender_type,
            "msg_type": m.msg_type,
            "body": m.body,
            "delivery_status": m.delivery_status,
            "error_code": m.error_code,
            "token_usage_json": m.token_usage_json,
            "created_at": m.created_at.isoformat() if m.created_at else None,
        }
        for m in rows
    ]


@router.post("/tenants/{tenant_id}/conversations/{conv_id}/resume")
async def resume_conversation(
    tenant_id: str,
    conv_id: str,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    ensure_tenant_write(principal, tenant_id)
    conv = (
        await session.execute(
            select(Conversation).where(
                Conversation.id == conv_id,
                Conversation.tenant_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    conv.ai_paused = False
    conv.state = "menu"
    conv.paused_at = None
    conv.paused_reason = None
    conv.consecutive_fallbacks = 0
    conv.version += 1
    _audit(
        session,
        principal=principal,
        tenant_id=tenant_id,
        action="conversation_resumed",
        resource_type="conversation",
        resource_id=conv.id,
        metadata={"via": "rest_admin"},
    )
    await session.commit()
    return {"status": "resumed", "conversation_id": conv.id, "ai_paused": False}


class ManualTemplateSendRequest(BaseModel):
    wa_id: str | None = None
    bsuid: str | None = None
    template_name: str = Field(min_length=1, max_length=128)
    language_code: str = Field(default="en", min_length=2, max_length=16)
    body_params: list[str] = Field(default_factory=list)
    document_media_id: str | None = None
    document_filename: str | None = None
    require_consent: bool = False


@router.post("/tenants/{tenant_id}/messages/template", status_code=202)
async def send_manual_template(
    tenant_id: str,
    body: ManualTemplateSendRequest,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    ensure_tenant_write(principal, tenant_id)
    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")

    wa_digits = _digits_only(body.wa_id)
    bsuid = (body.bsuid or "").strip() or None
    if not wa_digits and not bsuid:
        raise HTTPException(status_code=422, detail="Provide wa_id or bsuid.")

    contact: Contact | None = None
    if wa_digits:
        contact = (
            await session.execute(
                select(Contact).where(Contact.tenant_id == tenant_id, Contact.wa_id == wa_digits)
            )
        ).scalar_one_or_none()
    if contact is None and bsuid:
        contact = (
            await session.execute(
                select(Contact).where(Contact.tenant_id == tenant_id, Contact.bsuid == bsuid)
            )
        ).scalar_one_or_none()
    if contact is None:
        contact = Contact(tenant_id=tenant_id, wa_id=wa_digits, bsuid=bsuid)
        session.add(contact)
        await session.flush()

    await check_outbound_policy(
        session,
        tenant=tenant,
        contact=contact,
        msg_type="template",
        template_name=body.template_name,
        template_language=body.language_code,
        require_consent=body.require_consent,
    )

    conv = (
        await session.execute(
            select(Conversation).where(
                Conversation.tenant_id == tenant_id, Conversation.contact_id == contact.id
            )
        )
    ).scalar_one_or_none()
    if conv is None:
        conv = Conversation(tenant_id=tenant_id, contact_id=contact.id, state="menu")
        session.add(conv)
        await session.flush()

    ts_ms = int(utc_now().timestamp() * 1000)
    idem_key = f"manual_tpl:{tenant_id}:{contact.id}:{body.template_name}:{ts_ms}"
    msg, outbox = await enqueue_outbound_message(
        session,
        tenant_id=tenant_id,
        conversation_id=conv.id,
        idempotency_key=idem_key,
        msg_type="template",
        body=f"Template {body.template_name}",
        payload={
            "template_name": body.template_name,
            "language_code": body.language_code,
            "body_params": body.body_params,
            "document_media_id": body.document_media_id,
            "document_filename": body.document_filename,
            "require_consent": body.require_consent,
            "allow_when_paused": True,
        },
        sender_type="staff",
    )
    _audit(
        session,
        principal=principal,
        tenant_id=tenant_id,
        action="manual_template_enqueued",
        resource_type="message",
        resource_id=msg.id,
        metadata={"template_name": body.template_name},
    )
    await session.commit()
    return {"status": "queued", "message_id": msg.id, "outbox_event_id": outbox.id}


@router.get("/tenants/{tenant_id}/flow-events")
async def list_flow_events(
    tenant_id: str,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> list[dict[str, Any]]:
    ensure_tenant_read(principal, tenant_id)
    rows = (
        (
            await session.execute(
                select(FlowEvent)
                .where(FlowEvent.tenant_id == tenant_id)
                .order_by(FlowEvent.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": ev.id,
            "source": ev.source,
            "external_event_id": ev.external_event_id,
            "event_type": ev.event_type,
            "status": ev.status,
            "created_at": ev.created_at.isoformat() if ev.created_at else None,
        }
        for ev in rows
    ]


@router.get("/tenants/{tenant_id}/invoices")
async def list_invoices(
    tenant_id: str,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> list[dict[str, Any]]:
    ensure_tenant_read(principal, tenant_id)
    rows = (
        (
            await session.execute(
                select(Invoice)
                .where(Invoice.tenant_id == tenant_id)
                .order_by(Invoice.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": inv.id,
            "invoice_number": inv.invoice_number,
            "financial_year": inv.financial_year,
            "buyer_name": inv.buyer_name,
            "place_of_supply_code": inv.place_of_supply_code,
            "is_interstate": inv.is_interstate,
            "taxable_value": str(inv.taxable_value),
            "cgst_amount": str(inv.cgst_amount),
            "sgst_amount": str(inv.sgst_amount),
            "igst_amount": str(inv.igst_amount),
            "rounding_adjustment": str(inv.rounding_adjustment),
            "total_amount": str(inv.total_amount),
            "pdf_sha256": inv.pdf_sha256,
            "meta_media_id": inv.meta_media_id,
            "status": inv.status,
            "created_at": inv.created_at.isoformat() if inv.created_at else None,
        }
        for inv in rows
    ]


@router.delete("/tenants/{tenant_id}/contacts/{wa_id_or_bsuid}")
async def delete_contact_data(
    tenant_id: str,
    wa_id_or_bsuid: str,
    principal: AuthenticatedPrincipal = Depends(require_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    ensure_tenant_write(principal, tenant_id)
    receipt = await delete_tenant_contact_data(
        session,
        tenant_id=tenant_id,
        wa_id_or_bsuid=wa_id_or_bsuid,
        actor_id=principal.actor_id,
    )
    if receipt is None:
        raise HTTPException(status_code=404, detail="Contact not found in this tenant.")
    await session.commit()
    return receipt
