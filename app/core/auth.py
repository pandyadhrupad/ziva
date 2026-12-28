"""API key authentication, constant-time verification, RBAC, and /admin/* rate limiting."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.crypto import constant_time_eq, hash_api_key
from app.core.datetime_utils import ensure_utc, utc_now
from app.core.rate_limit import edge_rate_limiter
from app.db.models import ApiKey
from app.db.session import get_db_session

ApiScope = Literal["platform_admin", "tenant_admin", "tenant_read"]


@dataclass(slots=True)
class AuthenticatedPrincipal:
    actor_id: str
    scope: ApiScope
    tenant_id: str | None
    is_bootstrap: bool = False

    def can_access_tenant(self, tenant_id: str) -> bool:
        if self.scope == "platform_admin":
            return True
        return self.tenant_id == tenant_id

    def can_write_tenant(self, tenant_id: str) -> bool:
        if self.scope == "platform_admin":
            return True
        return self.scope == "tenant_admin" and self.tenant_id == tenant_id


def _extract_raw_api_key(request: Request) -> str | None:
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            return token
    x_key = request.headers.get("X-API-Key")
    if x_key and x_key.strip():
        return x_key.strip()
    return None


async def require_api_key(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> AuthenticatedPrincipal:
    """Authenticate admin requests with HTTP 429 rate limiting and constant-time checks."""
    settings = getattr(request.app.state, "settings", None) or get_settings()
    client_ip = request.client.host if request.client else "unknown"
    raw_key = _extract_raw_api_key(request)

    rate_bucket = f"admin:{raw_key[:12] if raw_key else client_ip}"
    if not await edge_rate_limiter.allow(rate_bucket, settings.admin_rate_limit_per_min):
        raise HTTPException(status_code=429, detail="Admin API rate limit exceeded.")

    if not raw_key:
        raise HTTPException(status_code=401, detail="Missing API key.")

    # Bootstrap platform key (from env ADMIN_API_KEY) checked in constant time.
    if settings.admin_api_key and constant_time_eq(raw_key, settings.admin_api_key):
        return AuthenticatedPrincipal(
            actor_id="bootstrap_admin",
            scope="platform_admin",
            tenant_id=None,
            is_bootstrap=True,
        )

    candidate_hash = hash_api_key(raw_key)
    api_key = (
        await session.execute(select(ApiKey).where(ApiKey.key_hash == candidate_hash))
    ).scalar_one_or_none()
    if api_key is None or not constant_time_eq(api_key.key_hash, candidate_hash):
        raise HTTPException(status_code=401, detail="Invalid API key.")

    if api_key.revoked_at is not None:
        raise HTTPException(status_code=401, detail="API key has been revoked.")

    now = utc_now()
    expires = ensure_utc(api_key.expires_at)
    if expires is not None and expires <= now:
        raise HTTPException(status_code=401, detail="API key has expired.")

    api_key.last_used_at = now
    await session.commit()

    return AuthenticatedPrincipal(
        actor_id=f"key:{api_key.key_prefix}",
        scope=api_key.scope,  # type: ignore[arg-type]
        tenant_id=api_key.tenant_id,
    )


def require_platform_admin(
    principal: AuthenticatedPrincipal = Depends(require_api_key),
) -> AuthenticatedPrincipal:
    if principal.scope != "platform_admin":
        raise HTTPException(status_code=403, detail="Platform admin scope required.")
    return principal


def ensure_tenant_read(principal: AuthenticatedPrincipal, tenant_id: str) -> None:
    if not principal.can_access_tenant(tenant_id):
        raise HTTPException(status_code=403, detail="Forbidden for this tenant.")


def ensure_tenant_write(principal: AuthenticatedPrincipal, tenant_id: str) -> None:
    if not principal.can_write_tenant(tenant_id):
        raise HTTPException(status_code=403, detail="Tenant write permission required.")
