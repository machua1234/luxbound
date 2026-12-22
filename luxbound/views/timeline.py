"""One student's full story: status changes, notices, tickets, plans and follow-ups, newest first.

Route: GET /students/<id>/timeline (tutor or lead who can see the student). `build_timeline` reads every table that
records something about the student (submission events, notifications, tickets and replies, catch-up plans,
follow-ups, attendance, office hours bookings, check-ins, ticket ratings and account activity) and turns each row
into one or more events of the same shape. The page then filters them by group with `?show=`.
Each event is a dict: at (UTC ISO time), group (one of FILTERS), icon, title, detail, link, who (actor) and tone
(good / warn / bad / info, used for the colour).
"""
from flask import Blueprint, render_template, request

from ..db import all_
from ..rules import student_name
from ..status import SUBMISSION_STATUSES
from ..timeutil import fmt, utcnow
from .staff import load_student, staff_only

bp = Blueprint("timeline", __name__)

FILTERS = [("all", "Everything"), ("work", "Submissions"), ("notices", "Notices sent"),
           ("support", "Support"), ("attendance", "Attendance"), ("office", "Office hours"), ("checkins", "Check-ins"), ("plans", "Plans & follow-ups"), ("account", "Account")]


def _label(status):
    """The readable name of a submission status, or the raw value (or a dash) if unknown."""
    return SUBMISSION_STATUSES.get(status, status or "—")


def _short(text, n=180):
    """Collapse whitespace and cut text to `n` characters with an ellipsis, for one-line event details."""
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def build_timeline(student_id: int) -> list[dict]:
    """Every event for a student, newest first. Read-only. A row can produce several events (e.g. a ticket being raised,
    flagged and resolved); events whose time is empty are skipped, so only things that happened appear.
    """
    ev = []

    def add(at, group, icon, title, detail="", link=None, who=None, tone=""):
        """Append one event, unless `at` is empty (the thing hasn't happened yet)."""
        if at:
            ev.append(dict(at=at, group=group, icon=icon, title=title, detail=detail, link=link, who=who, tone=tone))

    for e in all_("""SELECT e.*, a.title, u.first_name AS actor, u.role AS actor_role FROM submission_events e
                     JOIN submissions s ON s.id = e.submission_id JOIN assignments a ON a.id = s.assignment_id
                     LEFT JOIN users u ON u.id = e.actor_id WHERE s.student_id = ?""", student_id):
        change = (f"{_label(e['from_status'])} → {_label(e['to_status'])}"
                  if e["from_status"] != e["to_status"] else _label(e["to_status"]))
        tone = {"approved": "good", "outstanding": "bad", "revision_requested": "warn"}.get(e["to_status"], "info")
        add(e["created_at"], "work", "📄", f"{e['title']}: {change}", _short(e["note"]), f"/progress/{e['submission_id']}",
            e["actor"] or "Import", tone)

    for n in all_("SELECT * FROM notifications WHERE user_id = ?", student_id):
        # Explain what happened to the email copy of this notice (if any).
        mail = {"sent": "emailed", "logged": "email recorded (no SMTP)", "failed": "email failed",
                "portal_only": "portal only (student’s choice)", "skipped": "portal only"}.get(n["email_status"], "")
        tone = "bad" if n["kind"] == "overdue" else "warn" if n["kind"] in ("revision", "confirm_submission") else ""
        add(n["created_at"], "notices", "✉️", f"Notice: {n['title']}",
            f"{mail}{' · read ' if n['read_at'] else ' · not read yet' if mail else ''}".strip(" ·"),
            None, "Portal", tone)

    for t in all_("""SELECT t.*, a.title AS assignment_title FROM tickets t
                     LEFT JOIN assignments a ON a.id = t.assignment_id WHERE t.student_id = ?""", student_id):
        link = f"/support/{t['id']}"
        add(t["created_at"], "support", "🛟", f"Raised ticket #{t['id']} · {t['skill']}",
            _short(t["trying_to_do"]) + (f" (for {t['assignment_title']})" if t["assignment_title"] else ""), link, "Student")
        # These two only show once the ticket was flagged / resolved, because add() skips empty times.
        add(t["escalated_at"], "support", "⚑", f"Ticket #{t['id']} flagged to the cohort lead",
            "No tutor reply within one working day", link, "Rules", "bad")
        add(t["resolved_at"], "support", "✅", f"Ticket #{t['id']} resolved", "", link, None, "good")
        if t["can_proceed"]:
            add(t["resolved_at"] or t["first_reply_at"], "support", "↪", f"Ticket #{t['id']}: can proceed? {t['can_proceed']}",
                "", link, "Student")
    for m in all_("""SELECT m.*, u.first_name, u.role FROM ticket_messages m JOIN tickets t ON t.id = m.ticket_id
                     JOIN users u ON u.id = m.author_id WHERE t.student_id = ?""", student_id):
        add(m["created_at"], "support", "💬", f"Reply on ticket #{m['ticket_id']}", _short(m["body"]),
            f"/support/{m['ticket_id']}", m["first_name"])

    for p in all_("""SELECT p.*, u.first_name AS tutor FROM catchup_plans p JOIN users u ON u.id = p.tutor_id
                     WHERE p.student_id = ?""", student_id):
        link = f"/plans/{p['id']}"
        add(p["created_at"], "plans", "🗓", "Catch-up plan proposed", _short(p["plan"]), link, p["tutor"], "info")
        add(p["agreed_at"], "plans", "🤝", "Catch-up plan agreed", "", link, "Student", "good")
        add(p["completed_at"], "plans", "🏁", "Catch-up plan completed", "", link, p["tutor"], "good")
    for f in all_("""SELECT f.*, u.first_name AS owner FROM followups f JOIN users u ON u.id = f.owner_id
                     WHERE f.student_id = ?""", student_id):
        add(f["created_at"], "plans", "📌", f"Follow-up for {f['owner']}", _short(f["next_action"]), None, "Rules")
        add(f["done_at"], "plans", "☑️", f"Follow-up closed", _short(f["done_note"] or f["next_action"]), None, f["owner"])

    for c in all_("""SELECT cs.title, cs.held_at, cs.id, a.status, a.source, u.first_name FROM attendance a
                     JOIN class_sessions cs ON cs.id = a.session_id LEFT JOIN users u ON u.id = a.recorded_by
                     WHERE a.student_id = ?""", student_id):
        # The "who" shown below is the tutor for marks made in the portal, otherwise "Import" (Squad attendance CSV).
        tone = {"present": "good", "late": "info", "absent": "bad", "excused": ""}[c["status"]]
        add(c["held_at"], "attendance", "🎓", f"{c['title']}: {c['status']}",
            "from Squad import" if c["source"] == "import" else "", f"/attendance/{c['id']}",
            c["first_name"] if c["source"] == "tutor" else "Import", tone)

    for b in all_("""SELECT b.*, sl.starts_at, t.first_name AS tutor, c.first_name AS canceller, m.first_name AS marker
                     FROM bookings b JOIN office_slots sl ON sl.id = b.slot_id JOIN users t ON t.id = sl.tutor_id
                     LEFT JOIN users c ON c.id = b.cancelled_by LEFT JOIN users m ON m.id = b.marked_by
                     WHERE b.student_id = ?""", student_id):
        add(b["created_at"], "office", "🗓", f"Booked office hours with {b['tutor']} for {fmt(b['starts_at'])}",
            _short(b["topic"]), "/office-hours", "Student", "info")
        add(b["cancelled_at"], "office", "✕", "Office hours booking cancelled", _short(b["cancel_reason"]), None, b["canceller"])
        if b["status"] in ("attended", "no_show"):
            add(b["marked_at"], "office", "🧑‍🏫",
                "Came to office hours" if b["status"] == "attended" else "Didn’t come to office hours",
                _short(b["outcome_note"]), None, b["marker"], "good" if b["status"] == "attended" else "bad")

    from ..checkins import CONFIDENCE
    for c in all_("SELECT * FROM checkins WHERE student_id = ?", student_id):
        add(c["created_at"], "checkins", "💬", f"Weekly check-in: {c['confidence']}/5 ({CONFIDENCE[c['confidence']].lower()})"
            + (" · asked for contact" if c["wants_contact"] else ""), _short(" · ".join(x for x in (c["hours"], c["blockers"]) if x)),
            None, "Student", "good" if c["confidence"] >= 4 else "warn" if c["confidence"] == 3 else "bad")
    for r in all_("SELECT * FROM ticket_feedback WHERE student_id = ?", student_id):
        add(r["created_at"], "support", "⭐", f"Rated the help on ticket #{r['ticket_id']} {r['rating']}/5", _short(r["comment"]),
            f"/support/{r['ticket_id']}", "Student", "good" if r["rating"] >= 4 else "warn" if r["rating"] == 3 else "bad")

    for a in all_("""SELECT a.*, u.first_name FROM activity a LEFT JOIN users u ON u.id = a.actor_id
                     WHERE a.student_id = ?""", student_id):
        tone = {"deactivated": "bad", "reactivated": "good"}.get(a["kind"], "info")
        add(a["created_at"], "account", "👤", a["text"], "", None, a["first_name"], tone)

    ev.sort(key=lambda e: e["at"], reverse=True)
    return ev


@bp.get("/students/<int:student_id>/timeline")
@staff_only
def timeline(student_id):
    """The timeline page. `?show=` picks a group (unknown values fall back to everything); counts per group are shown on
    the filter tabs. At most 300 events are rendered.
    """
    s = load_student(student_id)
    show = request.args.get("show", "all")
    if show not in dict(FILTERS):
        show = "all"
    events = build_timeline(student_id)
    counts = {k: (len(events) if k == "all" else sum(1 for e in events if e["group"] == k)) for k, _ in FILTERS}
    shown = events if show == "all" else [e for e in events if e["group"] == show]
    return render_template("timeline.html", active="/students", s=s, name=student_name(s), at=utcnow(),
                           events=shown[:300], total=len(shown), filters=FILTERS, show=show, counts=counts)
