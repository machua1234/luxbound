"""Cohort lead: how much each tutor is carrying, how fast they reply, and moving students between them.

Routes (lead only):
- GET  /workload        one row per active tutor: students, overdue work, items to verify and review, tickets waiting
                        (and flagged), open and late follow-ups, first-reply times and ticket ratings over the last
                        30 days, plus every student in view so they can be moved
- POST /workload/move   move the ticked students to another tutor (open follow-ups and tickets move with them)

Everything is limited to the cohorts picked in the header's cohort switcher.
"""
from datetime import timedelta
from statistics import median

from flask import Blueprint, flash, g, redirect, render_template, request

from ..accounts import reassign_student
from ..auth import role_required
from ..cohorts import in_view_sql
from ..db import all_, get
from ..status import derive
from ..timeutil import add_working_days, iso, parse, utcnow

bp = Blueprint("workload", __name__)
lead_only = role_required("lead")
REPLY_WINDOW_DAYS = 30


def tutor_load(at):
    """Work out the workload table at time `at`. Returns (rows, students, tutors): one row of figures per active tutor,
    the students in view (each with an `overdue` count added), and the tutor list.

    A tutor is "stretched" if they have late follow-ups, much more open work than average, or noticeably more students
    than average. This flag only makes sense with more than one tutor.
    """
    tutors = all_("SELECT * FROM users WHERE role = 'tutor' AND active = 1 ORDER BY first_name")
    c_sql, c_ids = in_view_sql("u.cohort_id")
    students = all_(f"SELECT * FROM users u WHERE role = 'student' AND active = 1 AND {c_sql} ORDER BY first_name, last_name", *c_ids)
    subs = all_(f"""SELECT s.*, a.title, a.kind, a.due_at, u.tutor_id FROM submissions s
                   JOIN assignments a ON a.id = s.assignment_id JOIN users u ON u.id = s.student_id
                   WHERE a.required = 1 AND u.role = 'student' AND u.active = 1 AND {c_sql}""", *c_ids)
    for s in subs:
        s["d"] = derive(s, at)
    waiting = all_(f"""SELECT t.*, u.tutor_id FROM tickets t JOIN users u ON u.id = t.student_id
                      WHERE t.status = 'awaiting_tutor' AND {c_sql}""", *c_ids)
    replied = all_(f"""SELECT t.*, u.tutor_id, fb.rating FROM tickets t JOIN users u ON u.id = t.student_id
                      LEFT JOIN ticket_feedback fb ON fb.ticket_id = t.id
                      WHERE t.first_reply_at IS NOT NULL AND t.created_at >= ? AND {c_sql}""",
                   iso(at - timedelta(days=REPLY_WINDOW_DAYS)), *c_ids)
    followups = all_("SELECT * FROM followups WHERE status = 'open'")

    def handler(t):  # the assignee if there is one, otherwise the student's tutor
        """Who is answerable for a ticket: the assignee if there is one, otherwise the student's tutor."""
        return t["assignee_id"] or t["tutor_id"]

    rows = []
    for t in tutors:
        mine = [s for s in subs if s["tutor_id"] == t["id"]]
        # Hours from a ticket being raised to the first tutor reply, for tickets this tutor handled.
        hours = [(parse(x["first_reply_at"]) - parse(x["created_at"])).total_seconds() / 3600
                 for x in replied if handler(x) == t["id"]]
        # Replies that came within one working day (Mon–Fri, EAT), the same target the rules engine uses.
        in_sla = sum(1 for x in replied if handler(x) == t["id"]
                     and parse(x["first_reply_at"]) <= add_working_days(x["created_at"], 1))
        my_waiting = [x for x in waiting if handler(x) == t["id"]]
        my_follow = [f for f in followups if f["owner_id"] == t["id"]]
        ratings = [x["rating"] for x in replied if handler(x) == t["id"] and x["rating"]]
        rows.append(dict(
            t=t,
            students=sum(1 for s in students if s["tutor_id"] == t["id"]),
            overdue=sum(1 for s in mine if s["d"]["overdue"]),
            verify=sum(1 for s in mine if s["status"] == "student_claimed" or s["d"]["needs_confirm"]),
            review=sum(1 for s in mine if s["status"] == "awaiting_review"),
            waiting=len(my_waiting),
            flagged=sum(1 for x in my_waiting if x["escalated_at"]),
            oldest=min((x["awaiting_since"] for x in my_waiting), default=None),
            followups=len(my_follow),
            late=sum(1 for f in my_follow if parse(f["due_at"]) < at),
            replies=len(hours),
            median_h=round(median(hours), 1) if hours else None,
            in_sla=round(in_sla / len(hours) * 100) if hours else None,
            rating=round(sum(ratings) / len(ratings), 1) if ratings else None, ratings=len(ratings),
        ))
    for r in rows:
        # Open work a tutor has to act on; used only to point out who is stretched.
        r["load"] = r["verify"] + r["review"] + r["waiting"] + r["followups"]
    avg_students = sum(r["students"] for r in rows) / len(rows) if rows else 0
    avg_load = sum(r["load"] for r in rows) / len(rows) if rows else 0
    for r in rows:
        r["stretched"] = bool(rows) and len(rows) > 1 and (
            (r["late"] > 0) or (r["load"] > max(avg_load * 1.5, avg_load + 3)) or (r["students"] > avg_students + 2))
    by_student = {}
    for s in subs:
        by_student.setdefault(s["student_id"], 0)
        if s["d"]["overdue"]:
            by_student[s["student_id"]] += 1
    for s in students:
        s["overdue"] = by_student.get(s["id"], 0)
    return rows, students, tutors


@bp.get("/workload")
@lead_only
def workload():
    """The workload page. Students without a current active tutor are listed separately as unassigned."""
    at = utcnow()
    rows, students, tutors = tutor_load(at)
    names = {t["id"]: t["first_name"] for t in tutors}
    return render_template("workload.html", active="/workload", at=at, rows=rows, students=students, tutors=tutors,
                           names=names, unassigned=[s for s in students if not s["tutor_id"] or s["tutor_id"] not in names],
                           window=REPLY_WINDOW_DAYS)


@bp.post("/workload/move")
@lead_only
def move():
    """Move the ticked students to the chosen active tutor via `accounts.reassign_student`, which also moves follow-ups and
    tickets and notifies everyone. Students already with that tutor are skipped and not counted.
    """
    tutor_id = request.form.get("tutor_id", type=int)
    tutor = get("SELECT * FROM users WHERE id = ? AND role = 'tutor' AND active = 1", tutor_id) if tutor_id else None
    ids = [int(x) for x in request.form.getlist("ids") if x.isdigit()]
    if not tutor:
        flash("Choose the tutor to move the students to.", "error")
        return redirect("/workload")
    if not ids:
        flash("Tick at least one student to move.", "error")
        return redirect("/workload")
    moved = sum(1 for sid in ids if reassign_student(sid, tutor["id"], g.user))
    flash(f"Moved {moved} student{'s' if moved != 1 else ''} to {tutor['first_name']}. "
          "Their open follow-ups and tickets moved too, and everyone involved has been told."
          if moved else f"Those students are already with {tutor['first_name']}.", "ok")
    return redirect("/workload")
