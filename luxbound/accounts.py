"""Invites, reset links and account changes.

Account actions shared by the staff management pages (`views/manage.py`, `views/staff.py`, `views/workload.py`) and the
roster import (`imports.py`):
- invites and password-reset links: a one-time token from `auth.issue_token()`, delivered as a notification (and email)
  that links to /set-password,
- activating / deactivating an account (deactivating also ends their sessions and closes follow-ups about them),
- moving a student to another tutor, carrying over the old tutor's open follow-ups and tickets.
Changes to students are written to their activity timeline with `log_activity()`.
"""
from .auth import issue_token
from .db import get, log_activity, run, tx
from .notify import notify
from .timeutil import now_iso


def send_invite(user_id: int):
    """Email/notify a new user a welcome message with a set-password link (token valid for 14 days)."""
    token = issue_token(user_id, "invite", 14)
    notify(user_id, "account", "Welcome to LuxDevHQ Progress & Support",
           "This portal shows your required assignments and projects, what’s still outstanding, and lets you report "
           "technical blockers to your tutor. You’ll keep submitting your work in Squad as usual.\n\n"
           "Set your password to sign in:",
           link=f"/set-password?token={token}")


def send_reset(user_id: int):
    """Send a password-reset link (token valid for 1 day, matching the "24 hours" in the message)."""
    token = issue_token(user_id, "reset", 1)
    notify(user_id, "account", "Reset your password",
           "Use the link below to choose a new password. It expires in 24 hours.",
           link=f"/set-password?token={token}")


def send_signin_link(user_id: int) -> str:
    """Invite if they've never set a password, otherwise a reset link. Returns which one was sent."""
    user = get("SELECT password_hash FROM users WHERE id = ?", user_id)
    if user and user["password_hash"]:
        send_reset(user_id)
        return "reset"
    send_invite(user_id)
    return "invite"


def set_active(user_id: int, active: bool, note: str, actor_id=None):
    """Deactivating signs the person out everywhere and closes the follow-ups about them."""
    # Switching an account on (or off) also settles a tutor sign-up that was waiting for approval. Switching it on
    # means staff vouch for the person, so an unconfirmed email counts as confirmed.
    run("UPDATE users SET active = ?, signup_pending = 0, email_verified = CASE WHEN ? THEN 1 ELSE email_verified END "
        "WHERE id = ?", 1 if active else 0, 1 if active else 0, user_id)
    # Only students have an activity timeline, so staff changes are not logged there.
    if get("SELECT 1 FROM users WHERE id = ? AND role = 'student'", user_id):
        log_activity(user_id, actor_id, "reactivated" if active else "deactivated",
                     "Account reactivated" if active else "Account deactivated: signed out, no more reminders")
    if not active:
        # Deleting their login sessions signs them out on every device.
        run("DELETE FROM sessions WHERE user_id = ?", user_id)
        run("""UPDATE followups SET status = 'done', done_at = ?, done_note = ?
               WHERE status = 'open' AND student_id = ?""", now_iso(), note, user_id)


def reassign_student(student_id: int, tutor_id, actor) -> bool:
    """Give a student a new tutor. Their open follow-ups and tickets held by the old tutor move too,
    so nothing is left waiting with someone who no longer looks after them. Returns False if unchanged."""
    from .messages import staff_alert

    s = get("SELECT * FROM users WHERE id = ? AND role = 'student'", student_id)
    if not s or s["tutor_id"] == tutor_id:
        return False
    old, new = s["tutor_id"], (get("SELECT * FROM users WHERE id = ?", tutor_id) if tutor_id else None)
    moved_f = moved_t = 0
    with tx():
        run("UPDATE users SET tutor_id = ? WHERE id = ?", tutor_id, student_id)
        # Only hand over work when moving between two tutors; with no new tutor it stays where it is.
        if old and new:
            moved_f = run("UPDATE followups SET owner_id = ? WHERE student_id = ? AND owner_id = ? AND status = 'open'",
                          new["id"], student_id, old).rowcount
            moved_t = run("UPDATE tickets SET assignee_id = ? WHERE student_id = ? AND assignee_id = ? AND status != 'resolved'",
                          new["id"], student_id, old).rowcount
        name = f"{s['first_name']} {s['last_name']}".strip()
        old_name = (get("SELECT first_name, last_name FROM users WHERE id = ?", old) or {}) if old else {}
        was = f"{old_name.get('first_name', '')} {old_name.get('last_name', '')}".strip() or "no one"
        now = f"{new['first_name']} {new['last_name']}".strip() if new else "no one"
        extra = []
        if moved_f:
            extra.append(f"{moved_f} open follow-up{'s' if moved_f != 1 else ''}")
        if moved_t:
            extra.append(f"{moved_t} open ticket{'s' if moved_t != 1 else ''}")
        log_activity(student_id, actor["id"] if actor else None, "tutor_changed",
                     f"Tutor changed from {was} to {now} by {actor['first_name'] if actor else 'the system'}"
                     + (f"; moved {' and '.join(extra)}" if extra else ""))
    if new:
        # Timestamp in the dedupe keys: the same student can be moved to the same tutor again later and still notify.
        staff_alert(new["id"], f"New student: {name}",
                    f"{name} is now assigned to you (previously {was})."
                    + (f" {' and '.join(extra).capitalize()} moved to you." if extra else "")
                    + " Check their record for anything overdue or waiting.",
                    f"/students/{student_id}", dedupe_key=f"assigned:{student_id}:{new['id']}:{now_iso()}")
        notify(student_id, "tutor_change", f"Your tutor is now {new['first_name']} {new['last_name']}".strip(),
               f"{new['first_name']} will follow up on your assignments and support tickets from now on. "
               f"You can reach them at {new['email']}.", link="/progress",
               dedupe_key=f"tutor-change:{student_id}:{new['id']}:{now_iso()}")
    return True
