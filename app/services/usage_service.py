"""Per-contact anti-spam throttling and monthly tenant AI quota enforcement."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import current_period_month, utc_now
from app.db.models import Message, Tenant, TenantUsage

DEFAULT_BURST_PER_MIN = 5
DEFAULT_DAILY_AI_LIMIT = 25
DEFAULT_MONTHLY_AI_LIMIT = 500


@dataclass(slots=True)
class QuotaDecision:
    allowed: bool
    reason: str | None = None  # 'burst' | 'daily_cap' | 'monthly_cap'
    emit_80_alert: bool = False
    send_daily_cap_notice: bool = False


async def get_or_create_monthly_usage(
    session: AsyncSession,
    *,
    tenant_id: str,
    period_month: str | None = None,
) -> TenantUsage:
    period = period_month or current_period_month()
    usage = (
        await session.execute(
            select(TenantUsage).where(
                TenantUsage.tenant_id == tenant_id,
                TenantUsage.period_month == period,
            )
        )
    ).scalar_one_or_none()
    if usage is None:
        usage = TenantUsage(
            tenant_id=tenant_id,
            period_month=period,
            ai_replies_used=0,
            llm_input_tokens=0,
            llm_output_tokens=0,
            outbound_service_messages=0,
            outbound_template_messages=0,
        )
        session.add(usage)
        await session.flush()
    return usage


async def check_ai_limits(
    session: AsyncSession,
    *,
    tenant: Tenant,
    conversation_id: str,
) -> QuotaDecision:
    """Enforce worker-side per-contact burst/daily caps and monthly tenant quota."""
    limits = tenant.usage_limits_json or {}
    burst_limit = int(limits.get("per_contact_burst_per_min", DEFAULT_BURST_PER_MIN))
    daily_limit = int(limits.get("per_contact_daily_ai_limit", DEFAULT_DAILY_AI_LIMIT))
    monthly_limit = int(limits.get("monthly_ai_reply_limit", DEFAULT_MONTHLY_AI_LIMIT))

    now = utc_now()
    one_min_ago = now - timedelta(minutes=1)
    one_day_ago = now - timedelta(hours=24)

    # 1. Per-contact burst check (inbound messages in last 60s, excluding none)
    burst_count = (
        await session.execute(
            select(func.count())
            .select_from(Message)
            .where(
                Message.tenant_id == tenant.id,
                Message.conversation_id == conversation_id,
                Message.direction == "inbound",
                Message.created_at >= one_min_ago,
            )
        )
    ).scalar_one()
    if int(burst_count) > burst_limit:
        return QuotaDecision(allowed=False, reason="burst")

    # 2. Per-contact daily AI replies cap
    daily_ai_count = (
        await session.execute(
            select(func.count())
            .select_from(Message)
            .where(
                Message.tenant_id == tenant.id,
                Message.conversation_id == conversation_id,
                Message.direction == "outbound",
                Message.token_usage_json.is_not(None),
                Message.created_at >= one_day_ago,
            )
        )
    ).scalar_one()
    if int(daily_ai_count) >= daily_limit:
        # Notify once when hitting the cap
        already_notified = (
            await session.execute(
                select(func.count())
                .select_from(Message)
                .where(
                    Message.tenant_id == tenant.id,
                    Message.conversation_id == conversation_id,
                    Message.direction == "outbound",
                    Message.internal_idempotency_key.like("daily_cap:%"),
                    Message.created_at >= one_day_ago,
                )
            )
        ).scalar_one()
        return QuotaDecision(
            allowed=False,
            reason="daily_cap",
            send_daily_cap_notice=int(already_notified) == 0,
        )

    # 3. Monthly tenant quota check
    usage = await get_or_create_monthly_usage(session, tenant_id=tenant.id)
    if monthly_limit > 0 and usage.ai_replies_used >= monthly_limit:
        return QuotaDecision(allowed=False, reason="monthly_cap")

    emit_80 = False
    if (
        monthly_limit > 0
        and usage.quota_80_alert_sent_at is None
        and usage.ai_replies_used >= int(monthly_limit * 0.8)
    ):
        emit_80 = True

    return QuotaDecision(allowed=True, emit_80_alert=emit_80)


async def record_ai_usage(
    session: AsyncSession,
    *,
    tenant_id: str,
    input_tokens: int,
    output_tokens: int,
    monthly_limit: int = DEFAULT_MONTHLY_AI_LIMIT,
) -> bool:
    """Increment monthly tenant AI counters. Returns True if 80% threshold just crossed."""
    usage = await get_or_create_monthly_usage(session, tenant_id=tenant_id)
    usage.ai_replies_used += 1
    usage.llm_input_tokens += max(0, input_tokens)
    usage.llm_output_tokens += max(0, output_tokens)
    usage.outbound_service_messages += 1

    crossed_80 = False
    if (
        monthly_limit > 0
        and usage.quota_80_alert_sent_at is None
        and usage.ai_replies_used >= int(monthly_limit * 0.8)
    ):
        usage.quota_80_alert_sent_at = utc_now()
        crossed_80 = True
    await session.flush()
    return crossed_80
