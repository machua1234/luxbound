"""CSV downloads for tutors (their own students) and the cohort lead (everyone).

Routes (tutor or lead):
- GET /reports/progress.csv   one row per required item per student: deadline, why it changed, status, how it's
                              shown, overdue, revision items, student note and when it was verified
- GET /reports/tickets.csv    one row per ticket the user can see

Both reuse the same scoping as the pages (`scoped_submissions`, `visible_tickets`), so a download never shows more
than the user could see on screen. `csv_response` is also used by the Trends download.
"""
import csv
import io

from flask import Blueprint, Response, g

from ..auth import role_required
from ..status import SUBMISSION_STATUSES, effective_due
from ..timeutil import EAT, fmt, utcnow
from .staff import scoped_submissions
from .support import visible_tickets

bp = Blueprint("reports", __name__)
staff_only = role_required("tutor", "lead")
RISKY = ("=", "+", "-", "@", "\t", "\r")


def cell(value):
    """Stop spreadsheet apps treating text as a formula (CSV injection)."""
    if value is None:
        return ""
    text = str(value)
    return "'" + text if text.startswith(RISKY) else text


def csv_response(name, header, rows):
    """Build a CSV download named `<name>-<today in EAT>.csv`. Every cell goes through `cell()` for CSV-injection safety.
    A UTF-8 byte order mark is added at the start so Excel opens accented names correctly, and the response isn't cached.
    """
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow([cell(v) for v in r])
    stamp = utcnow().astimezone(EAT).strftime("%Y-%m-%d")
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}-{stamp}.csv"',
                             "Cache-Control": "no-store"})


def status_label(status):
    """The readable name of a submission status, or the raw value if unknown."""
    return SUBMISSION_STATUSES.get(status, status)


@bp.get("/reports/progress.csv")
@staff_only
def progress_csv():
    """Download every required submission the user can see, in the switcher's cohorts."""
    at = utcnow()
    rows = []
    for s in scoped_submissions(g.user, at):
        rows.append([
            f"{s['first_name']} {s['last_name']}", s["title"], s["kind"], fmt(effective_due(s)),
            s["override_reason"] or "", status_label(s["status"]), s["d"]["staff"],
            "yes" if s["d"]["overdue"] else "no", s["revision_items"] or "", s["student_note"] or "",
            fmt(s["verified_at"]) if s["verified_at"] else "",
        ])
    return csv_response("progress", ["Student", "Item", "Kind", "Deadline (EAT)", "Deadline changed for",
                                     "Status", "Shown as", "Overdue", "Revision items", "Student note",
                                     "Verified at (EAT)"], rows)


@bp.get("/reports/tickets.csv")
@staff_only
def tickets_csv():
    """Download every ticket the user can see, whatever its status."""
    rows = [[
        t["id"], f"{t['first_name']} {t['last_name']}", t["skill"], t["trying_to_do"], t["status"].replace("_", " "),
        t["assignment_title"] or "", t["assignee_name"] or "", fmt(t["created_at"]),
        fmt(t["first_reply_at"]) if t["first_reply_at"] else "", "yes" if t["escalated_at"] else "no",
    ] for t in visible_tickets(g.user, "all")]
    return csv_response("tickets", ["Ticket", "Student", "Skill", "Trying to do", "Status", "Assignment", "Assigned to",
                                    "Raised (EAT)", "First tutor reply (EAT)", "Flagged to lead"], rows)
