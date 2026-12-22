"""Sign-in rate limiting, the audit log, and a production readiness check."""
import json
import os
from datetime import timedelta

from flask import g, has_request_context, request

from .db import all_, get, run
from .timeutil import iso, now_iso, parse, utcnow

LOGIN_WINDOW_MIN = 15
LOGIN_MAX_PER_EMAIL = 5
LOGIN_MAX_PER_IP = 20
RESET_MAX_PER_EMAIL = 3   # per hour
SENSITIVE = {"password", "current", "new", "confirm", "_csrf", "token"}
TEXT_FIELDS_MAX = 120


def client_ip() -> str:
    return (request.remote_addr or "unknown")[:64] if has_request_context() else "system"


# ── Rate limiting ───────────────────────────────────────────────────────────────────────
def _count(key: str, minutes: int) -> int:
    return get("SELECT COUNT(*) AS n FROM login_attempts WHERE key = ? AND at > ?", key,
               iso(utcnow() - timedelta(minutes=minutes)))["n"]


def login_blocked(email: str) -> int:
    """Minutes until sign-in may be tried again, or 0 when it's allowed."""
    checks = [(f"login:email:{email.lower()}", LOGIN_MAX_PER_EMAIL), (f"login:ip:{client_ip()}", LOGIN_MAX_PER_IP)]
    for key, limit in checks:
        if _count(key, LOGIN_WINDOW_MIN) >= limit:
            oldest = get("""SELECT MIN(at) AS at FROM (SELECT at FROM login_attempts WHERE key = ? AND at > ?
                            ORDER BY at DESC LIMIT ?)""", key, iso(utcnow() - timedelta(minutes=LOGIN_WINDOW_MIN)), limit)["at"]
            wait = parse(oldest) + timedelta(minutes=LOGIN_WINDOW_MIN) - utcnow()
            return max(1, int(wait.total_seconds() // 60) + 1)
    return 0


def record_login_failure(email: str):
    now = now_iso()
    run("INSERT INTO login_attempts (key, at) VALUES (?, ?), (?, ?)",
        f"login:email:{email.lower()}", now, f"login:ip:{client_ip()}", now)


def clear_login_failures(email: str):
    run("DELETE FROM login_attempts WHERE key = ?", f"login:email:{email.lower()}")


def reset_allowed(email: str) -> bool:
    key = f"reset:email:{email.lower()}"
    if _count(key, 60) >= RESET_MAX_PER_EMAIL or _count(f"reset:ip:{client_ip()}", 60) >= 10:
        return False
    now = now_iso()
    run("INSERT INTO login_attempts (key, at) VALUES (?, ?), (?, ?)", key, now, f"reset:ip:{client_ip()}", now)
    return True


# ── Audit log ───────────────────────────────────────────────────────────────────────────
def audit(action: str, target: str | None = None, detail=None, actor_id=None):
    if actor_id is None and has_request_context() and getattr(g, "user", None):
        actor_id = g.user["id"]
    if isinstance(detail, dict):
        detail = json.dumps(detail, ensure_ascii=False) if detail else None
    run("INSERT INTO audit_log (actor_id, action, target, detail, ip, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        actor_id, action[:80], (target or "")[:200] or None, (detail or "")[:2000] or None,
        client_ip(), now_iso())


def _form_summary() -> dict:
    out = {}
    for key in request.form:
        if key in SENSITIVE or key.startswith("_"):
            continue
        values = request.form.getlist(key)
        value = ", ".join(values) if len(values) > 1 else values[0]
        value = " ".join(value.split())
        out[key] = value if len(value) <= TEXT_FIELDS_MAX else value[: TEXT_FIELDS_MAX - 1] + "…"
    for key, f in request.files.items():
        if f and f.filename:
            out[key] = f"file: {f.filename[:80]}"
    return out


def audit_staff_writes(response):
    """after_request: every successful change a tutor or lead makes is recorded, with secrets left out."""
    user = getattr(g, "user", None)
    if (request.method == "POST" and user and user["role"] in ("tutor", "lead") and response.status_code < 400
            and request.endpoint and not request.endpoint.startswith(("auth.", "account."))
            and request.endpoint != "lead.switch_cohort"):  # just a view preference
        try:
            audit(request.endpoint, request.path, _form_summary())
        except Exception:  # noqa: BLE001 — never break a request because auditing failed
            pass
    return response


def prune(days: int | None = None):
    days = days or int(os.environ.get("AUDIT_KEEP_DAYS") or 365)
    run("DELETE FROM audit_log WHERE created_at < ?", iso(utcnow() - timedelta(days=days)))
    run("DELETE FROM login_attempts WHERE at < ?", iso(utcnow() - timedelta(days=1)))


# ── Production readiness ────────────────────────────────────────────────────────────────
def readiness(check_demo_passwords=True) -> list[tuple[str, str, str]]:
    """(level, title, advice) with level in ok / warn / fail."""
    from .auth import verify_password
    from .backup import latest_backup
    from .mailer import transport_name

    env = os.environ
    out = []

    def add(ok, title, advice, level_if_bad="warn"):
        out.append(("ok" if ok else level_if_bad, title, "" if ok else advice))

    secret = env.get("SESSION_SECRET", "")
    add(len(secret) >= 32, "SESSION_SECRET is set (32+ characters)",
        "Set SESSION_SECRET to a long random string, or forms break and people are signed out on every restart.", "fail")
    url = env.get("PORTAL_URL") or env.get("RENDER_EXTERNAL_URL") or ""
    https = url.startswith("https://")
    add(https, "The portal has an https:// address (PORTAL_URL)",
        "Serve the portal over HTTPS and set PORTAL_URL, so email links work and passwords aren’t sent in the clear.", "fail")
    add(env.get("COOKIE_SECURE", "").lower() == "true", "Cookies are HTTPS-only (COOKIE_SECURE=true)",
        "Set COOKIE_SECURE=true once the portal is on HTTPS.", "fail" if https else "warn")
    add(env.get("FLASK_ENV", env.get("NODE_ENV", "")) == "production", "Demo sign-ins hidden (FLASK_ENV=production)",
        "Set FLASK_ENV=production so the login page doesn’t list the demo accounts.")
    add(transport_name() == "smtp", "Email is sent (SMTP configured)",
        "Set SMTP_HOST, SMTP_USER, SMTP_PASS and MAIL_FROM. Without them, emails are only recorded in the outbox.", "fail")
    demo = get("SELECT COUNT(*) AS n FROM users WHERE email LIKE '%@luxdevhq.test' OR email LIKE '%@students.test'")["n"]
    add(demo == 0, "No demo accounts in the database",
        f"{demo} demo accounts (…@luxdevhq.test / …@students.test) exist. Start from an empty database for real use, "
        "and don’t set SEED_DEMO_IF_EMPTY.", "fail")
    if check_demo_passwords:
        weak = [u["email"] for u in all_("SELECT email, password_hash FROM users WHERE active = 1 AND password_hash IS NOT NULL")
                if verify_password("luxdev123", u["password_hash"])]
        add(not weak, "Nobody uses the demo password",
            f"{len(weak)} active account(s) still use the demo password, e.g. {', '.join(weak[:3])}.", "fail")
    add(env.get("SEED_DEMO_IF_EMPTY", "").lower() != "true", "Demo data won’t be loaded automatically",
        "Remove SEED_DEMO_IF_EMPTY, or an empty database will be filled with demo accounts.", "fail")
    last = latest_backup()
    fresh = bool(last) and (utcnow() - last["at"]) < timedelta(hours=26)
    add(fresh, "A backup was taken in the last day",
        "No recent backup. Backups run nightly at 02:00 EAT while the portal is running; use Back up now or "
        "`python -m luxbound backup`. Copy them off the server regularly.")
    add(not os.environ.get("BACKUP_DIR") or os.path.abspath(env["BACKUP_DIR"]) != os.path.dirname(os.path.abspath(env.get("DB_PATH", "data/portal.db"))),
        "Backups are kept apart from the live database", "Point BACKUP_DIR somewhere other than the database folder.")
    host = env.get("HOST", "127.0.0.1")
    add(host in ("127.0.0.1", "localhost") or env.get("TRUST_PROXY", "").lower() == "true",
        "Only reachable through your HTTPS proxy",
        "HOST is open to the network. Run behind an HTTPS reverse proxy and set TRUST_PROXY=true so rate limits see real IPs.")
    return out
