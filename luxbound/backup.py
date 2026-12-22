"""SQLite backups: nightly while the portal runs, on demand from Admin or `python -m luxbound backup`."""
import os
import re
import sqlite3
from datetime import datetime, timezone

from .db import conn, db_path
from .timeutil import EAT, utcnow

NAME = re.compile(r"^portal-(\d{8})-(\d{6})\.db$")
NIGHTLY_HOUR = 2  # EAT


def backup_dir() -> str:
    return os.path.abspath(os.environ.get("BACKUP_DIR") or os.path.join(os.path.dirname(db_path()), "backups"))


def keep() -> int:
    return max(1, int(os.environ.get("BACKUP_KEEP") or 14))


def list_backups() -> list[dict]:
    d = backup_dir()
    if not os.path.isdir(d):
        return []
    out = []
    for f in os.listdir(d):
        m = NAME.match(f)
        if m:
            at = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
            out.append(dict(name=f, path=os.path.join(d, f), at=at, size=os.path.getsize(os.path.join(d, f))))
    return sorted(out, key=lambda b: b["at"], reverse=True)


def latest_backup():
    items = list_backups()
    return items[0] if items else None


def backup_now() -> dict:
    """Consistent copy using SQLite's online backup API (safe while the portal is running)."""
    d = backup_dir()
    os.makedirs(d, exist_ok=True)
    at = utcnow()
    path = os.path.join(d, f"portal-{at:%Y%m%d-%H%M%S}.db")
    dest = sqlite3.connect(path)
    try:
        conn().backup(dest)
    finally:
        dest.close()
    os.chmod(path, 0o600)  # holds password hashes
    for old in list_backups()[keep():]:
        os.remove(old["path"])
    return next(b for b in list_backups() if b["path"] == path)


def maybe_nightly(at=None):
    """Called by the scheduler: one backup per EAT day, from 02:00."""
    at = at or utcnow()
    local = at.astimezone(EAT)
    if local.hour < NIGHTLY_HOUR:
        return None
    last = latest_backup()
    if last and last["at"].astimezone(EAT).date() == local.date():
        return None
    from .security import prune
    prune()
    return backup_now()
