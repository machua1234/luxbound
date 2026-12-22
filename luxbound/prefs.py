"""Who gets which notices by email. Everything always appears in the portal.

Each notification has a `kind` (e.g. "reminder_24h", "ticket_reply"). A few kinds are MANDATORY and always emailed.
The rest are listed in CHOICES per audience and can be switched off on the account settings page; the choices are
stored in `notification_prefs` (one row per user and kind). A kind with no saved row is emailed (opt-out, not opt-in).
notify.py asks `wants_email()` before sending each email.
"""
from .db import all_, run, tx

# Always emailed: they carry a deadline or a commitment, or they're how someone signs in.
MANDATORY = {
    "overdue": "Overdue notices",
    "revision": "Revision requests (missing deliverables and the resubmission deadline)",
    "plan_proposed": "Catch-up plans from your tutor",
    "account": "Invites and password reset links",
}

# The switches shown on the settings page, as (kind, label), for students and for staff (tutors and the lead).
CHOICES = {
    "student": [
        ("reminder_24h", "Deadline reminders, 24 hours before"),
        ("confirm_submission", "Requests to confirm you submitted in Squad"),
        ("extension", "Extensions and new deadlines"),
        ("ticket_reply", "Replies to your support tickets"),
        ("issue_fix", "Fixes shared for an issue several students reported"),
        ("tutor_change", "Changes to your assigned tutor"),
        ("attendance", "Check-ins after missing live classes"),
        ("office_hours", "Office hours bookings, reminders and cancellations"),
        ("checkin", "Thursday reminder to do your weekly check-in"),
    ],
    "staff": [
        ("staff_alert", "Alerts: catch-ups needed, unanswered tickets, recurring issues, new students"),
        ("ticket_reply", "Student replies on tickets"),
        ("office_hours", "Office hours bookings and cancellations"),
        ("staff_digest", "Monday weekly summary"),
    ],
}


def choices_for(role: str):
    """The (kind, label) switches a user with this role can turn on or off."""
    return CHOICES["student" if role == "student" else "staff"]


def mandatory_for(role: str):
    """The always-emailed kinds to list on this role's settings page. Staff only get account emails."""
    keys = ("overdue", "revision", "plan_proposed", "account") if role == "student" else ("account",)
    return [(k, MANDATORY[k]) for k in keys]


def email_prefs(user_id: int) -> dict:
    """The user's saved choices as {kind: True/False}. Kinds they never changed are missing from the dict."""
    return {r["kind"]: bool(r["email"]) for r in all_("SELECT kind, email FROM notification_prefs WHERE user_id = ?", user_id)}


def wants_email(user_id: int, kind: str) -> bool:
    """Should a notification of this kind also be emailed? Mandatory kinds always; others unless switched off."""
    if kind in MANDATORY:
        return True
    return email_prefs(user_id).get(kind, True)


def save_prefs(user_id: int, role: str, emailed: set[str]):
    """Save the settings form: every switchable kind for the role is stored, on if it's in `emailed`, off otherwise.

    Runs in one transaction and upserts, so saving twice just updates the rows.
    """
    with tx():
        for kind, _ in choices_for(role):
            run("""INSERT INTO notification_prefs (user_id, kind, email) VALUES (?, ?, ?)
                   ON CONFLICT (user_id, kind) DO UPDATE SET email = excluded.email""",
                user_id, kind, 1 if kind in emailed else 0)
