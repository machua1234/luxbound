"""Self sign-up with join codes.

Nobody can create an account without a code from the cohort lead:
- each cohort has its own student code (cohorts.join_code). A student who signs up with it joins that cohort, gets a
  tutor (the one with the fewest students in the cohort) and is signed in straight away;
- one portal-wide tutor code (settings 'tutor_join_code'). A tutor who signs up with it is created with
  signup_pending = 1 and active = 0, and can't sign in until the lead approves them on Admin → Sign-ups.
The lead can make a new code (the old one stops working) or turn sign-up off. Codes for archived cohorts don't work.
Sign-up attempts are rate-limited per IP, and an email that already has an account can't be signed up again.
"""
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


def create_student(cohort, first, last, email, password_hash) -> int:
    """Create a signed-up student in `cohort`, assign a tutor, log it on their timeline and tell the tutor."""
    from .messages import staff_alert

    tutor_id = pick_tutor(cohort["id"])
    with tx():
        uid = run("""INSERT INTO users (email, first_name, last_name, role, cohort_id, tutor_id, password_hash, created_at)
                     VALUES (?, ?, ?, 'student', ?, ?, ?, ?)""",
                  email, first, last, cohort["id"], tutor_id, password_hash, now_iso()).lastrowid
        log_activity(uid, uid, "signed_up", f"Signed up for {cohort['name']} with the cohort code")
    name = f"{first} {last}".strip()
    if tutor_id:
        staff_alert(tutor_id, f"New student: {name}",
                    f"{name} ({email}) signed up for {cohort['name']} and is assigned to you. "
                    "Check their details, and move them to another tutor if needed.",
                    f"/students/{uid}", dedupe_key=f"signup:{uid}")
    return uid


def create_pending_tutor(first, last, email, password_hash) -> int:
    """Create a tutor who can't sign in yet, and alert every active lead to approve or decline them."""
    from .messages import staff_alert

    uid = run("""INSERT INTO users (email, first_name, last_name, role, password_hash, active, signup_pending, created_at)
                 VALUES (?, ?, ?, 'tutor', ?, 0, 1, ?)""", email, first, last, password_hash, now_iso()).lastrowid
    name = f"{first} {last}".strip()
    for lead in all_("SELECT id FROM users WHERE role = 'lead' AND active = 1"):
        staff_alert(lead["id"], f"Tutor sign-up waiting: {name}",
                    f"{name} ({email}) signed up as a tutor with the tutor code. They can’t sign in until you approve them.",
                    "/admin/signups", dedupe_key=f"tutor-signup:{uid}:{lead['id']}")
    return uid


def pending_tutors():
    """Tutors waiting for approval, oldest first."""
    return all_("SELECT * FROM users WHERE signup_pending = 1 ORDER BY created_at")


def approve(user_id: int) -> bool:
    """Let a pending tutor sign in, and tell them. Returns False if they weren't pending."""
    from .notify import notify

    if not run("UPDATE users SET active = 1, signup_pending = 0 WHERE id = ? AND signup_pending = 1", user_id).rowcount:
        return False
    notify(user_id, "account", "Your tutor account is approved",
           "The cohort lead approved your account. You can sign in to LuxDevHQ Progress & Support now.", link="/login")
    return True


def decline(user_id: int) -> bool:
    """Refuse a pending tutor. The account stays switched off (so the email can't sign up again without the lead)."""
    return run("UPDATE users SET signup_pending = 0, active = 0 WHERE id = ? AND signup_pending = 1",
               user_id).rowcount > 0
