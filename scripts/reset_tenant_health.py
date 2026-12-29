"""Local/dev-only CLI to reset tenant token_health_status and outbound_paused_reason.

Strictly refused in staging, prod, and Cloud Run (K_SERVICE set).
Usage (PowerShell 5.1):
  python -m scripts.reset_tenant_health --slug ziva-demo
  python -m scripts.reset_tenant_health --tenant-id <uuid> --status unknown
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any

from sqlalchemy import select

from app.core.config import Settings, get_settings
from app.db.models import AuditLog, Tenant
from app.db.session import DatabaseManager

ALLOWED_LOCAL_ENVS = frozenset({"local", "test"})
ALLOWED_RESET_STATUSES = frozenset({"unknown", "healthy"})


class ResetNotAllowedError(RuntimeError):
    """Raised when the local reset helper is invoked outside local/test environments."""


def ensure_local_only(settings: Settings) -> None:
    """Fail closed if invoked in staging, prod, or Cloud Run."""
    if os.getenv("K_SERVICE"):
        raise ResetNotAllowedError(
            "Refusing to run local tenant health reset inside Cloud Run (K_SERVICE is set)."
        )
    if settings.app_env not in ALLOWED_LOCAL_ENVS:
        raise ResetNotAllowedError(
            f"Refusing to run local tenant health reset when APP_ENV={settings.app_env!r}. "
            "Allowed values: local, test."
        )


async def reset_tenant_health(
    db: DatabaseManager,
    *,
    settings: Settings,
    slug: str | None = None,
    tenant_id: str | None = None,
    target_status: str = "unknown",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Reset token_health_status and outbound_paused_reason for one local/dev tenant."""
    ensure_local_only(settings)
    if target_status not in ALLOWED_RESET_STATUSES:
        raise ValueError(f"Unsupported target_status: {target_status!r}")
    if bool(slug) == bool(tenant_id):
        raise ValueError("Specify exactly one of slug or tenant_id.")

    async with db.session_factory() as session:
        if tenant_id:
            stmt = select(Tenant).where(Tenant.id == tenant_id.strip())
        else:
            stmt = select(Tenant).where(Tenant.slug == (slug or "").strip())
        tenant = (await session.execute(stmt)).scalar_one_or_none()
        if tenant is None:
            raise LookupError("Tenant not found.")

        before = {
            "token_health_status": tenant.token_health_status,
            "outbound_paused_reason": tenant.outbound_paused_reason,
        }
        after = {
            "token_health_status": target_status,
            "outbound_paused_reason": None,
        }

        if not dry_run:
            tenant.token_health_status = target_status
            tenant.outbound_paused_reason = None
            session.add(
                AuditLog(
                    tenant_id=tenant.id,
                    actor_type="system",
                    actor_id="local_cli_reset_health",
                    action="tenant_health_reset_local",
                    resource_type="tenant",
                    resource_id=tenant.id,
                    metadata_json={
                        "before": before,
                        "after": after,
                        "app_env": settings.app_env,
                    },
                )
            )
            await session.commit()

        return {
            "status": "dry_run" if dry_run else "reset",
            "tenant_id": tenant.id,
            "slug": tenant.slug,
            "before": before,
            "after": after,
        }


async def _run_cli(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        ensure_local_only(settings)
    except ResetNotAllowedError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2

    db = DatabaseManager(settings)
    try:
        result = await reset_tenant_health(
            db,
            settings=settings,
            slug=args.slug,
            tenant_id=args.tenant_id,
            target_status=args.status,
            dry_run=args.dry_run,
        )
        print(json.dumps(result))
        return 0
    except (LookupError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    finally:
        await db.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Local/dev-only helper to clear tenant token_health_status and pause flags."
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--slug", help="Tenant slug (e.g., ziva-demo).")
    target.add_argument("--tenant-id", help="Tenant UUID.")
    parser.add_argument(
        "--status",
        choices=sorted(ALLOWED_RESET_STATUSES),
        default="unknown",
        help="Target token_health_status (default: unknown; promoted to healthy on accepted send).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect current state without modifying the database.",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run_cli(args)))


if __name__ == "__main__":
    main()
