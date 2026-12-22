"""Self sign-up with join codes.

Nobody can create an account without a code from the cohort lead:
- each cohort has its own student code (cohorts.join_code). A student who signs up with it joins that cohort, gets a
  tutor (the one with the fewest students in the cohort) and is signed in straight away;
- one portal-wide tutor code (settings 'tutor_join_code'). A tutor who signs up with it is created with
  signup_pending = 1 and active = 0, and can't sign in until the lead approves them on Admin → Sign-ups.
The lead can make a new code (the old one stops working) or turn sign-up off. Codes for archived cohorts don't work.
Sign-up attempts are rate-limited per IP, and an email that already has an account can't be signed up again.

Email confirmation (`verification_required()`): when it's on, a new account is created switched off with
email_verified = 0, and a link to /verify is emailed. Nothing else happens until it's clicked: no tutor, no reminders,
no alert to the lead. `complete_verification()` then does what an instant sign-up does. An unconfirmed sign-up doesn't
lock the email: signing up again with it replaces the unconfirmed account and sends a new link.
"""
import os
import secrets

from .db import all_, get, log_activity, run, tx
from .timeutil import iso, now_iso, utcnow

# No 0/O or 1/I/L, so a code read out in class or copied by hand can't be misread.
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
TUTOR_KEY = "tutor_join_code"
SIGNUP_MAX_PER_IP = 10  # attempts per hour from one IP, successful or not


def new_code() -> str:
    """A random code like "K7QM-4TPX" (8 characters, about 40 bits)."""
    raw = "".join(secrets.choice(ALPHABET) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


def normalise(code: str) -> str:
    """Compare codes ignoring case, spaces and dashes, so "k7qm 4tpx" matches "K7QM-4TPX"."""
    return "".join(ch for ch in (code or "").upper() if ch.isalnum())


# ── Codes ─────────────────────────────────────────────────────────────────────────────────
def tutor_code():
    """The current tutor sign-up code, or None when tutor sign-up is off."""
    row = get("SELECT value FROM settings WHERE key = ?", TUTOR_KEY)
    return row["value"] if row and row["value"] else None


def set_tutor_code(code):
    """Save a new tutor code, or None to turn tutor sign-up off."""
    run("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        TUTOR_KEY, code)


def set_cohort_code(cohort_id: int, code):
    """Save a new student code for a cohort, or None to turn sign-up off for it."""
    run("UPDATE cohorts SET join_code = ? WHERE id = ?", code, cohort_id)


def match_code(code: str):
    """What a typed code opens: ("student", cohort row), ("tutor", None), or (None, None) if it matches nothing.
    Only active cohorts accept new students."""
    typed = normalise(code)
    if len(typed) < 6:
        return None, None
    t = tutor_code()
    if t and secrets.compare_digest(normalise(t), typed):
        return "tutor", None
    for c in all_("SELECT * FROM cohorts WHERE status = 'active' AND join_code IS NOT NULL"):
        if secrets.compare_digest(normalise(c["join_code"]), typed):
            return "student", c
    return None, None


# ── Rate limit ────────────────────────────────────────────────────────────────────────────
def signup_allowed(ip: str) -> bool:
    """True if this IP may try another sign-up this hour. Records the attempt either way."""
    from datetime import timedelta
    key = f"signup:ip:{ip}"
    n = get("SELECT COUNT(*) AS n FROM login_attempts WHERE key = ? AND at > ?", key,
            iso(utcnow() - timedelta(hours=1)))["n"]
    run("INSERT INTO login_attempts (key, at) VALUES (?, ?)", key, now_iso())
    return n < SIGNUP_MAX_PER_IP


# ── Creating accounts ─────────────────────────────────────────────────────────────────────
def pick_tutor(cohort_id: int):
    """The active tutor with the fewest active students in this cohort. Tutors who already teach the cohort come first;
    if it has none yet, any active tutor (fewest students overall). None if there are no tutors."""
    row = get("""SELECT t.id FROM users t JOIN users s ON s.tutor_id = t.id AND s.role = 'student' AND s.active = 1
                 WHERE t.role = 'tutor' AND t.active = 1 AND s.cohort_id = ?
                 GROUP BY t.id ORDER BY COUNT(*), t.id LIMIT 1""", cohort_id)
    if not row:
        row = get("""SELECT t.id FROM users t LEFT JOIN users s ON s.tutor_id = t.id AND s.role = 'student' AND s.active = 1
                     WHERE t.role = 'tutor' AND t.active = 1 GROUP BY t.id ORDER BY COUNT(s.id), t.id LIMIT 1""")
    return row["id"] if row else None


def verification_required() -> bool:
    """Must new sign-ups confirm their email? REQUIRE_EMAIL_VERIFICATION=true/false decides; otherwise only when real
    email (Brevo or SMTP) is set up, because without it nobody could ever receive the link."""
    flag = os.environ.get("REQUIRE_EMAIL_VERIFICATION", "").strip().lower()
    if flag in ("true", "1", "yes", "on"):
        return True
    if flag in ("false", "0", "no", "off"):
        return False
    from .mailer import is_live
    return is_live()


def unconfirmed(email: str):
    """The account for this email if it signed up but never confirmed it, else None."""
    return get("SELECT * FROM users WHERE email = ? AND email_verified = 0", email)


def send_verification(user_id: int) -> str:
    """Email a "confirm your email" link (valid 2 days). Earlier links for this person stop working.
    Sent straight through the mailer and recorded in the outbox: the account is switched off, so notify() would skip it."""
    from .auth import issue_token
    from .mailer import send_mail, transport_name
    from .notify import portal_url

    user = get("SELECT * FROM users WHERE id = ?", user_id)
    run("UPDATE tokens SET used_at = ? WHERE user_id = ? AND purpose = 'verify' AND used_at IS NULL", now_iso(), user_id)
    token = issue_token(user_id, "verify", 2)
    subject = "Confirm your email for LuxDevHQ Progress & Support"
    text = (f"Hi {user['first_name']},\n\nYou (or someone using your email) signed up for LuxDevHQ Progress & Support. "
            "Confirm it’s you to finish creating your account:\n\n"
            f"Confirm my email: {portal_url()}/verify?token={token}\n\n"
            "The link works for 2 days. If you didn’t sign up, ignore this email and no account will be made.\n\n"
            "— LuxDevHQ Progress & Support")
    run("INSERT INTO outbox (to_email, subject, text, transport, created_at) VALUES (?, ?, ?, ?, ?)",
        user["email"], subject, text, transport_name(), now_iso())
    try:
        send_mail(user["email"], subject, text)
    except Exception:  # noqa: BLE001 — the outbox keeps a copy; the person can ask for a new link
        pass
    return token


def _welcome_student(uid: int):
    """A student's account is ready: switch it on, give them a tutor, log it and tell the tutor."""
    from .messages import staff_alert

    u = get("SELECT * FROM users WHERE id = ?", uid)
    cohort = get("SELECT * FROM cohorts WHERE id = ?", u["cohort_id"])
    tutor_id = u["tutor_id"] or pick_tutor(cohort["id"])
    with tx():
        run("UPDATE users SET active = 1, email_verified = 1, tutor_id = ? WHERE id = ?", tutor_id, uid)
        log_activity(uid, uid, "signed_up", f"Signed up for {cohort['name']} with the cohort code")
    name = f"{u['first_name']} {u['last_name']}".strip()
    if tutor_id:
        staff_alert(tutor_id, f"New student: {name}",
                    f"{name} ({u['email']}) signed up for {cohort['name']} and is assigned to you. "
                    "Check their details, and move them to another tutor if needed.",
                    f"/students/{uid}", dedupe_key=f"signup:{uid}")


def _alert_leads(uid: int):
    """Tell every active lead a tutor sign-up is waiting for approval."""
    from .messages import staff_alert

    u = get("SELECT * FROM users WHERE id = ?", uid)
    name = f"{u['first_name']} {u['last_name']}".strip()
    for lead in all_("SELECT id FROM users WHERE role = 'lead' AND active = 1"):
        staff_alert(lead["id"], f"Tutor sign-up waiting: {name}",
                    f"{name} ({u['email']}) signed up as a tutor with the tutor code. They can’t sign in until you approve them.",
                    "/admin/signups", dedupe_key=f"tutor-signup:{uid}:{lead['id']}")


def _save(role, cohort, first, last, email, password_hash, verified: bool) -> int:
    """Insert the account, or replace an unconfirmed one for the same email. Always starts switched off."""
    old = unconfirmed(email)
    cols = dict(first_name=first, last_name=last, role=role, cohort_id=cohort["id"] if cohort else None,
                password_hash=password_hash, signup_pending=1 if role == "tutor" else 0,
                email_verified=1 if verified else 0)
    if old:
        run("DELETE FROM sessions WHERE user_id = ?", old["id"])
        run(f"UPDATE users SET {', '.join(f'{k} = ?' for k in cols)}, tutor_id = NULL, active = 0, created_at = ? "
            "WHERE id = ?", *cols.values(), now_iso(), old["id"])
        return old["id"]
    return run(f"INSERT INTO users (email, {', '.join(cols)}, active, created_at) VALUES (?, {', '.join('?' * len(cols))}, 0, ?)",
               email, *cols.values(), now_iso()).lastrowid


def create_student(cohort, first, last, email, password_hash, verified=True) -> int:
    """Create a signed-up student in `cohort`. Already verified (confirmation off): switched on with a tutor now.
    Otherwise switched off until they click the emailed link."""
    uid = _save("student", cohort, first, last, email, password_hash, verified)
    if verified:
        _welcome_student(uid)
    else:
        send_verification(uid)
    return uid


def create_pending_tutor(first, last, email, password_hash, verified=True) -> int:
    """Create a tutor who can't sign in until the lead approves. Leads are alerted once the email is confirmed."""
    uid = _save("tutor", None, first, last, email, password_hash, verified)
    if verified:
        _alert_leads(uid)
    else:
        send_verification(uid)
    return uid


def complete_verification(uid: int):
    """The person clicked their link (or the lead confirmed them). Returns "student" (now active, can sign in),
    "tutor" (now waiting for approval), or None if there was nothing to confirm."""
    u = get("SELECT * FROM users WHERE id = ? AND email_verified = 0", uid)
    if not u:
        return None
    run("UPDATE tokens SET used_at = ? WHERE user_id = ? AND purpose = 'verify' AND used_at IS NULL", now_iso(), uid)
    if u["role"] == "student":
        _welcome_student(uid)
        return "student"
    run("UPDATE users SET email_verified = 1 WHERE id = ?", uid)
    _alert_leads(uid)
    return "tutor"


def pending_tutors():
    """Tutors with a confirmed email waiting for approval, oldest first."""
    return all_("SELECT * FROM users WHERE signup_pending = 1 AND email_verified = 1 ORDER BY created_at")


def unconfirmed_signups():
    """Sign-ups still waiting for the person to click their confirmation link, newest first."""
    return all_("""SELECT u.*, c.name AS cohort FROM users u LEFT JOIN cohorts c ON c.id = u.cohort_id
                   WHERE u.email_verified = 0 ORDER BY u.created_at DESC""")


def approve(user_id: int) -> bool:
    """Let a pending tutor sign in, and tell them. Returns False if they weren't pending."""
    from .notify import notify

    if not run("UPDATE users SET active = 1, signup_pending = 0 WHERE id = ? AND signup_pending = 1 AND email_verified = 1",
               user_id).rowcount:
        return False
    notify(user_id, "account", "Your tutor account is approved",
           "The cohort lead approved your account. You can sign in to LuxDevHQ Progress & Support now.", link="/login")
    return True


def decline(user_id: int) -> bool:
    """Refuse a pending tutor. The account stays switched off (so the email can't sign up again without the lead)."""
    return run("UPDATE users SET signup_pending = 0, active = 0 WHERE id = ? AND signup_pending = 1",
               user_id).rowcount > 0
