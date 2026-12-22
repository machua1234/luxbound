"""Time helpers. Timestamps are stored as UTC ISO strings and shown in EAT (UTC+3, no DST).

- Storage: `iso()` / `now_iso()` give the one text format used in every database column, so string comparison
  in SQL (`at > ?`) orders times correctly.
- Display: `fmt`, `fmt_date`, `fmt_time`, `relative` and `waited` turn stored values into EAT text for templates
  (exposed through ui.py).
- Forms and imports: `from_local_input` / `to_local_input` convert datetime-local fields (typed in EAT),
  `parse_import_date` reads dates from CSV imports.
- `add_working_days` is the Mon–Fri clock used for deadlines like "first tutor reply within one working day".
"""
import re
from datetime import datetime, timedelta, timezone

EAT = timezone(timedelta(hours=3), "EAT")
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def utcnow() -> datetime:
    """The current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    """Canonical storage format, e.g. 2026-11-20T07:00:00.000Z (sorts correctly as text)."""
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def now_iso() -> str:
    """The current time in storage format."""
    return iso(utcnow())


def parse(value) -> datetime | None:
    """Turn a stored ISO string (or a datetime) into an aware datetime; None or "" give None.

    Strings without an offset are assumed to be UTC.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fmt(value) -> str:
    """Date and time in EAT, e.g. "Fri 20 Nov, 10:00 EAT"; "—" when empty."""
    if not value:
        return "—"
    d = parse(value).astimezone(EAT)
    return f"{d:%a} {d.day} {d:%b}, {d:%H:%M} EAT"


def fmt_date(value) -> str:
    """Date only in EAT, e.g. "Fri, 20 Nov 2026"; "—" when empty."""
    if not value:
        return "—"
    d = parse(value).astimezone(EAT)
    return f"{d:%a}, {d.day} {d:%b} {d.year}"


def fmt_time(value) -> str:
    """Time only in EAT, e.g. "10:00 EAT"; "—" when empty."""
    if not value:
        return "—"
    return f"{parse(value).astimezone(EAT):%H:%M} EAT"


def from_local_input(value: str | None) -> str | None:
    """'2026-11-12T23:59' from a datetime-local field, interpreted as EAT → UTC ISO."""
    if not value:
        return None
    v = value.strip()
    if len(v) == 10:  # a date with no time means the end of that day
        v += "T23:59"
    try:
        return iso(datetime.strptime(v[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=EAT))
    except ValueError:
        return None


def to_local_input(value) -> str:
    """The reverse of from_local_input: a stored value as "YYYY-MM-DDTHH:MM" in EAT for a datetime-local field."""
    return parse(value).astimezone(EAT).strftime("%Y-%m-%dT%H:%M") if value else ""


def parse_import_date(value: str | None) -> str | None:
    """ISO with an offset, or 'YYYY-MM-DD HH:MM' (treated as EAT)."""
    if not value:
        return None
    v = value.strip()
    if re.search(r"([zZ]|[+-]\d{2}:?\d{2})$", v):  # ends in Z or +03:00 / +0300: it carries its own timezone
        try:
            return iso(parse(v.replace("z", "Z")))
        except ValueError:
            return None
    return from_local_input(v.replace(" ", "T"))


def _is_weekend(d: datetime) -> bool:
    """True if `d` falls on Saturday or Sunday in EAT (not UTC, which differs late on Friday and Sunday nights)."""
    return d.astimezone(EAT).weekday() >= 5


def add_working_days(start, n: int) -> datetime:
    """Add Mon–Fri days in EAT. Something raised at the weekend starts the clock at 08:00 EAT Monday."""
    d = parse(start) if not isinstance(start, datetime) else start
    if _is_weekend(d):
        while _is_weekend(d):
            d += DAY
        d = d.astimezone(EAT).replace(hour=8, minute=0, second=0, microsecond=0)
    # Step one calendar day at a time and count only weekdays, so 1 working day from Friday 15:00 is Monday 15:00.
    added = 0
    while added < n:
        d += DAY
        if not _is_weekend(d):
            added += 1
    return d.astimezone(timezone.utc)


def relative(value, at: datetime | None = None) -> str:
    """Rough distance from `at` (default now), e.g. "in 3 h", "2 days ago", "5 min ago"; "" when empty."""
    if not value:
        return ""
    at = at or utcnow()
    diff = (parse(value) - at).total_seconds()
    a = abs(diff)
    if a < 3600:
        text = f"{max(1, round(a / 60))} min"
    elif a < 86400:
        text = f"{round(a / 3600)} h"
    else:
        days = round(a / 86400)
        text = f"{days} day{'' if days == 1 else 's'}"
    return f"in {text}" if diff >= 0 else f"{text} ago"


def waited(value, at: datetime | None = None) -> str:
    """'3 h' rather than '3 h ago'."""
    return relative(value, at).removesuffix(" ago")
