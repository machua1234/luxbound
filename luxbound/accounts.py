"""Invites, reset links and account changes."""
from .auth import issue_token
from .db import get, run
from .notify import notify
from .timeutil import now_iso


def send_invite(user_id: int):
    token = issue_token(user_id, "invite", 14)
    notify(user_id, "account", "Welcome to LuxDevHQ Progress & Support",
           "This portal shows your required assignments and projects, what’s still outstanding, and lets you report "
           "technical blockers to your tutor. You’ll keep submitting your work in Squad as usual.\n\n"
           "Set your password to sign in:",
           link=f"/set-password?token={token}")


def send_reset(user_id: int):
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


def set_active(user_id: int, active: bool, note: str):
    """Deactivating signs the person out everywhere and closes the follow-ups about them."""
    run("UPDATE users SET active = ? WHERE id = ?", 1 if active else 0, user_id)
    if not active:
        run("DELETE FROM sessions WHERE user_id = ?", user_id)
        run("""UPDATE followups SET status = 'done', done_at = ?, done_note = ?
               WHERE status = 'open' AND student_id = ?""", now_iso(), note, user_id)
