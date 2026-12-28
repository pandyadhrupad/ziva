"""Phase 1 tests: schema, Alembic round-trip, SQLite PRAGMAs, composite FKs, UTC types."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import Result, select, text
from sqlalchemy.exc import IntegrityError

from app.db.models import Contact, Conversation, Tenant
from app.db.session import DatabaseManager
from tests.conftest import create_test_tenant, get_sqlite_pragma


def test_alembic_round_trip(tmp_path: Path) -> None:
    """Verify Alembic upgrade head -> downgrade base -> upgrade head cleanly."""
    db_url = (
        os.getenv("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{(tmp_path / 'mig.db').as_posix()}"
    )
    env = os.environ.copy()
    env["DATABASE_URL"] = db_url
    env["APP_ENV"] = "test"

    project_root = Path(__file__).resolve().parents[1]
    for cmd in (
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        [sys.executable, "-m", "alembic", "downgrade", "base"],
        [sys.executable, "-m", "alembic", "upgrade", "head"],
    ):
        proc = subprocess.run(
            cmd,
            cwd=str(project_root),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, (
            f"{cmd} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )


@pytest.mark.asyncio
async def test_sqlite_pragmas_enabled(db_manager: DatabaseManager) -> None:
    if db_manager.dialect_name != "sqlite":
        pytest.skip("SQLite pragma check only applies to SQLite.")
    assert await get_sqlite_pragma(db_manager, "foreign_keys") == 1
    assert str(await get_sqlite_pragma(db_manager, "journal_mode")).lower() == "wal"
    assert int(await get_sqlite_pragma(db_manager, "busy_timeout")) >= 5000


@pytest.mark.asyncio
async def test_composite_fk_blocks_cross_tenant_conversation(db_manager: DatabaseManager) -> None:
    t1 = await create_test_tenant(db_manager, slug="t1", phone_number_id="111")
    t2 = await create_test_tenant(db_manager, slug="t2", phone_number_id="222")

    async with db_manager.session_factory() as session:
        contact_t2 = Contact(tenant_id=t2.id, wa_id="919900000001")
        session.add(contact_t2)
        await session.commit()
        await session.refresh(contact_t2)

    async with db_manager.session_factory() as session:
        bad_conv = Conversation(tenant_id=t1.id, contact_id=contact_t2.id, state="menu")
        session.add(bad_conv)
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()


@pytest.mark.asyncio
async def test_contact_check_requires_wa_id_or_bsuid(db_manager: DatabaseManager) -> None:
    tenant = await create_test_tenant(db_manager, slug="t-check", phone_number_id="333")
    async with db_manager.session_factory() as session:
        bad = Contact(tenant_id=tenant.id, wa_id=None, bsuid=None, profile_name="Ghost")
        session.add(bad)
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()


@pytest.mark.asyncio
async def test_utc_datetime_round_trip_is_tz_aware(db_manager: DatabaseManager) -> None:
    tenant = await create_test_tenant(db_manager, slug="t-utc", phone_number_id="444")
    ist = timezone(timedelta(hours=5, minutes=30))
    ts_ist = datetime(2026, 12, 28, 12, 30, 0, tzinfo=ist)
    expected_utc = ts_ist.astimezone(UTC)

    async with db_manager.session_factory() as session:
        contact = Contact(
            tenant_id=tenant.id,
            wa_id="919900000002",
            last_inbound_at=ts_ist,
        )
        session.add(contact)
        await session.commit()
        cid = contact.id

    async with db_manager.session_factory() as session:
        fetched = (await session.execute(select(Contact).where(Contact.id == cid))).scalar_one()
        assert fetched.last_inbound_at is not None
        assert fetched.last_inbound_at.tzinfo == UTC
        assert fetched.last_inbound_at == expected_utc
        # Also verify raw table count of all 17 tables exists
        t_res = await session.execute(select(Tenant).where(Tenant.id == tenant.id))
        assert t_res.scalar_one().slug == "t-utc"
        if db_manager.dialect_name == "sqlite":
            raw_tables: Result[tuple[str]] = await session.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            )
            tables = raw_tables.scalars().all()
            assert len(tables) >= 17
