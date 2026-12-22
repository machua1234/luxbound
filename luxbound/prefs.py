"""Who gets which notices by email. Everything always appears in the portal."""
from .db import all_, run, tx

# Always emailed: they carry a deadline or a commitment, or they're how someone signs in.
MANDATORY = {
    "overdue": "Overdue notices",
    "revision": "Revision requests (missing deliverables and the resubmission deadline)",
    "plan_proposed": "Catch-up plans from your tutor",
    "account": "Invites and password reset links",
}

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
    return CHOICES["student" if role == "student" else "staff"]


def mandatory_for(role: str):
    keys = ("overdue", "revision", "plan_proposed", "account") if role == "student" else ("account",)
    return [(k, MANDATORY[k]) for k in keys]


def email_prefs(user_id: int) -> dict:
    return {r["kind"]: bool(r["email"]) for r in all_("SELECT kind, email FROM notification_prefs WHERE user_id = ?", user_id)}


def wants_email(user_id: int, kind: str) -> bool:
    if kind in MANDATORY:
        return True
    return email_prefs(user_id).get(kind, True)


def save_prefs(user_id: int, role: str, emailed: set[str]):
    with tx():
        for kind, _ in choices_for(role):
            run("""INSERT INTO notification_prefs (user_id, kind, email) VALUES (?, ?, ?)
                   ON CONFLICT (user_id, kind) DO UPDATE SET email = excluded.email""",
                user_id, kind, 1 if kind in emailed else 0)
