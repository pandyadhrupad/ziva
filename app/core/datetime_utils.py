"""UTC-safe datetime helpers and Indian financial year utilities."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta


def utc_now() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(UTC)


def ensure_utc(value: datetime | None) -> datetime | None:
    """Normalize a datetime to timezone-aware UTC.

    SQLite returns naive datetime objects for stored UTC timestamps; attaching
    UTC prevents naive-vs-aware TypeError during 24h window and lease checks.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def parse_unix_timestamp(raw: str | int | float | None) -> datetime | None:
    """Convert a Meta Unix timestamp (seconds string or int) to UTC datetime."""
    if raw is None or raw == "":
        return None
    try:
        return datetime.fromtimestamp(float(raw), tz=UTC)
    except (TypeError, ValueError, OSError):
        return None


def current_period_month(now: datetime | None = None) -> str:
    """Return UTC billing/usage period key as YYYY-MM."""
    dt = ensure_utc(now) or utc_now()
    return f"{dt.year:04d}-{dt.month:02d}"


def indian_financial_year(now: datetime | None = None) -> str:
    """Return Indian financial year code (resets April 1), e.g., '2026-27'.

    Uses IST (UTC+05:30) boundary so March 31 23:59 IST stays in the closing FY.
    """
    dt = ensure_utc(now) or utc_now()
    ist = dt + timedelta(hours=5, minutes=30)
    start_year = ist.year if ist.month >= 4 else ist.year - 1
    end_short = (start_year + 1) % 100
    return f"{start_year:04d}-{end_short:02d}"


def is_within_24h_window(last_inbound_at: datetime | None, now: datetime | None = None) -> bool:
    """Return True strictly when inbound occurred within the last 24 hours in UTC.

    Permits up to 5 minutes of minor forward clock skew between Meta and host;
    enforces exact 24h00m00s upper bound.
    """
    inbound = ensure_utc(last_inbound_at)
    if inbound is None:
        return False
    current = ensure_utc(now) or utc_now()
    delta = current - inbound
    return timedelta(minutes=-5) <= delta <= timedelta(hours=24)
