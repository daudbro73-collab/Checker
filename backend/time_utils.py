"""UTC time helpers.

Why this module exists
----------------------
`datetime.utcnow()` is deprecated (Python 3.12+) and returns a *naive* datetime,
which is not comparable with aware datetimes. The obvious "fix" — switching every
call to `datetime.now(timezone.utc)` — breaks this codebase, because every
DateTime column is stored timezone-naive (SQLite cannot persist an offset; the
SQLAlchemy DateTime type reads values back as naive). Comparing an aware `now`
against a naive value from the DB raises `TypeError: can't compare offset-naive
and offset-aware datetimes`.

So the invariant is: **database values are naive UTC**. Use `utcnow()` for
anything that is stored, and `iso_utc()` for anything that leaves the process
(API/JSON), which appends an explicit offset so clients cannot misread the value
as local time.
"""
from datetime import datetime, timezone
from typing import Optional

__all__ = ["utcnow", "iso_utc", "to_naive_utc"]


def utcnow() -> datetime:
    """Current UTC time as a naive datetime (matches the DB column type)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_naive_utc(value: datetime) -> datetime:
    """Normalise a datetime to naive UTC so it can be compared with DB values."""
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def iso_utc(value: Optional[datetime]) -> Optional[str]:
    """Serialize a (naive-UTC) datetime for API output with an explicit offset.

    Without the offset, a client parsing `2026-01-01T12:00:00` treats it as local
    time — a real bug for values like a share link's `expires_at`.
    """
    if value is None:
        return None
    return to_naive_utc(value).replace(tzinfo=timezone.utc).isoformat()
