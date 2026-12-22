"""What a submission's status means right now, and what the student should do next.

Pure helpers with no DB access, shared by the views, the rules engine (`rules.py`), the weekly digest and templates:
- the label maps for submission and ticket statuses, and the default skill list for tickets,
- `derive()`, which turns a stored status plus the deadline into display flags (overdue, needs_confirm, tone, labels),
- next-step sentences for students and staff.

Key idea: the portal never accuses a student of missing work on its own. A deadline passing only makes an item
"needs confirm"; it becomes "overdue" only once a tutor (or a reliable Squad export) has set it to `outstanding`.
"""
import re
from datetime import datetime

from .timeutil import HOUR, fmt, parse, utcnow

SUBMISSION_STATUSES = {
    "not_checked": "Not checked yet",
    "student_claimed": "Student says submitted",
    "outstanding": "Confirmed not submitted",
    "awaiting_review": "Awaiting tutor review",
    "revision_requested": "Revision requested",
    "approved": "Approved",
}

TICKET_STATUSES = {
    "awaiting_tutor": "Waiting on tutor",
    "awaiting_student": "Waiting on student",
    "resolved": "Resolved",
}

DEFAULT_SKILLS = [
    "PostgreSQL imports", "CTEs", "Joins", "Window functions", "Python", "pandas",
    "Git & GitHub", "Excel", "Power BI", "Environment setup", "Other",
]

# Statuses where the student still owes something.
OWING = ("not_checked", "outstanding", "revision_requested")
# Statuses that count as "submitted" for completion rates.
SUBMITTED = ("approved", "awaiting_review", "student_claimed")


def effective_due(row) -> str:
    """The deadline used for reminders: an approved extension / resubmission date wins."""
    return row.get("due_override_at") or row["due_at"]


def derive(row, at: datetime | None = None) -> dict:
    """
    overdue: deadline passed AND a tutor (or a reliable export) confirmed no submission.
    needs_confirm: deadline passed but nobody has checked — we ask, we don't accuse.

    Returns a dict with the flags (due, past, soon, overdue, needs_confirm, done, owing) plus `tone` (CSS badge colour),
    `label` (student wording) and `staff` (staff wording). The checks below run in priority order; first match wins.
    """
    at = at or utcnow()
    due = effective_due(row)
    left = parse(due) - at
    past = left.total_seconds() <= 0
    soon = not past and left <= 24 * HOUR
    s = row["status"]
    d = dict(due=due, past=past, soon=soon, overdue=False, needs_confirm=False, done=False, owing=s in OWING)

    def out(tone, label, staff, **extra):
        """The base flags plus display fields; `extra` overrides individual flags (e.g. overdue=True)."""
        return {**d, "tone": tone, "label": label, "staff": staff, **extra}

    if s == "approved":
        return out("good", "Approved", "Approved", done=True, owing=False)
    if s == "awaiting_review":
        return out("info", "Awaiting tutor review", "Awaiting review")
    if s == "student_claimed":
        return out("info", "Submitted — tutor checking", "Student says submitted — verify in Squad")
    if s == "outstanding" and past:
        return out("bad", "Overdue", "Overdue (confirmed)", overdue=True)
    if s == "revision_requested":
        if past:
            return out("warn", "Resubmission deadline passed — confirm", "Revision deadline passed — verify", needs_confirm=True)
        return out("warn", "Revision requested", "Revision requested")
    # Past the deadline but not confirmed by anyone ("not_checked"): ask, don't mark overdue.
    if past:
        return out("warn", "Please confirm your submission", "Past deadline — needs verification", needs_confirm=True)
    if soon:
        return out("warn", "Due within 24 hours", "Due soon")
    return out("neutral", "To do", "Not submitted" if s == "outstanding" else "Not due yet")


def split_items(text: str | None) -> list[str]:
    """Split a deliverables / revision list stored as one string (separated by ';' or newlines) into clean items."""
    return [s.strip() for s in re.split(r"[;\n]", text or "") if s.strip()]


def deliverables_phrase(deliverables: str | None) -> str:
    """Deliverables as readable English for messages: "GitHub link, README and screenshot", or "submission" if none."""
    items = split_items(deliverables)
    if not items:
        return "submission"
    if len(items) == 1:
        return items[0]
    return f"{', '.join(items[:-1])} and {items[-1]}"


def student_next_step(row, d) -> str:
    """The one sentence telling the student what to do now, given a submission row and its `derive()` result."""
    what = deliverables_phrase(row.get("deliverables"))
    status = row["status"]
    if d["done"]:
        return "Nothing to do — this is approved."
    if status == "awaiting_review":
        return "Nothing to do right now — your tutor will review your submission."
    if status == "student_claimed":
        return "Your tutor is checking Squad for your submission. No action needed unless they contact you."
    if status == "revision_requested" and not d["past"]:
        return f"Resubmit in Squad’s Project Lab by {fmt(d['due'])} with: {row.get('revision_items') or what}."
    if d["overdue"]:
        return (f"Submit your {what} in Squad’s Project Lab, then select “I already submitted”. "
                "If something technical is blocking you, report a blocker.")
    if d["needs_confirm"]:
        return (f"The deadline has passed and your tutor hasn’t checked Squad yet. If you submitted, select "
                f"“I already submitted”. If not, submit your {what} in Squad now.")
    return f"Submit your {what} in Squad’s Project Lab by {fmt(d['due'])}."


def staff_next_step(row, d) -> str:
    """The matching sentence for tutors and the lead: what they should do about this submission now."""
    if row["status"] == "student_claimed":
        return "The student says they submitted. Check Squad and mark it Awaiting review, or No submission."
    if d["needs_confirm"]:
        return "Deadline passed and nobody has checked Squad. Verify the submission so the right notice goes out."
    if row["status"] == "awaiting_review":
        return "Review the submission in Squad, then approve it or request a revision."
    if d["overdue"]:
        return "Confirmed overdue. The student has been sent an overdue notice. Consider an extension or a catch-up plan."
    if d["done"]:
        return "Approved. No action needed."
    return "Not due yet. The student gets a reminder 24 hours before the deadline."
