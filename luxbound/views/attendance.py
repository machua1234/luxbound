"""Live class attendance: sessions from Squad, tutors confirm or correct who attended.

Routes:
- GET  /attendance            tutor/lead: the classes of one cohort with present/late/absent/excused counts for
                              the user's students (the cohort comes from `?cohort=`, the switcher, or the newest active)
- POST /attendance/new        lead only: add a class by hand (most are created by the Squad attendance import)
- GET  /attendance/<id>       tutor/lead: one class with a mark for each of the user's students in that cohort
- POST /attendance/<id>       save those marks (not allowed for archived cohorts), then re-run the rules so the
                              missed-classes check-in follow-up is created or closed

A tutor's mark always wins over a later import (`imports._record_attendance` keeps tutor marks).
`attendance_for` and `rates_by_student` are also used by the student pages and the Students list.
"""
import re

from flask import Blueprint, abort, flash, g, redirect, render_template, request

from ..auth import role_required
from ..cohorts import default_cohort_id, is_archived
from ..db import all_, get, run, tx
from ..imports import _record_attendance
from ..rules import run_rules
from ..timeutil import from_local_input, now_iso, to_local_input
from . import form
from .staff import my_students

bp = Blueprint("attendance", __name__)
staff_only = role_required("tutor", "lead")
lead_only = role_required("lead")
STATUSES = [("present", "Present"), ("late", "Late"), ("absent", "Absent"), ("excused", "Excused")]


def attendance_for(student_id, limit=None):
    """A student's recorded classes, newest first, plus their attendance rate (excused ones don't count)."""
    # Every class held in the student's cohort since they joined; a class with no mark has status None.
    rows = all_(f"""SELECT cs.*, a.status FROM class_sessions cs JOIN users u ON u.cohort_id = cs.cohort_id AND u.id = ?
                    LEFT JOIN attendance a ON a.session_id = cs.id AND a.student_id = u.id
                    WHERE cs.held_at <= ? AND cs.held_at >= u.created_at ORDER BY cs.held_at DESC
                    {'LIMIT ' + str(int(limit)) if limit else ''}""", student_id, now_iso())
    counted = [r for r in rows if r["status"] in ("present", "late", "absent")]
    attended = sum(1 for r in counted if r["status"] in ("present", "late"))
    return rows, (round(attended / len(counted) * 100) if counted else None), attended, len(counted)


def rates_by_student():
    """Attendance % per student over every recorded class: {student_id: percent, or None if only excused}.
    Present and late count as attended; excused classes are left out.
    """
    out = {}
    for r in all_("""SELECT a.student_id, SUM(a.status IN ('present','late')) AS att, SUM(a.status IN ('present','late','absent')) AS n
                     FROM attendance a JOIN class_sessions cs ON cs.id = a.session_id GROUP BY a.student_id"""):
        out[r["student_id"]] = round(r["att"] / r["n"] * 100) if r["n"] else None
    return out


@bp.get("/attendance")
@staff_only
def index():
    """The attendance overview for one cohort, limited to the user's own students (all students for the lead)."""
    cohorts = all_("SELECT * FROM cohorts ORDER BY status = 'archived', id DESC")
    cohort_id = default_cohort_id(request.args.get("cohort", type=int))
    mine = [s["id"] for s in my_students(g.user, in_view=False) if s["cohort_id"] == cohort_id]
    sessions = all_("SELECT * FROM class_sessions WHERE cohort_id = ? ORDER BY held_at DESC", cohort_id)
    # Marks for this cohort's classes, only for the user's students. 'NULL' keeps the SQL valid when the list is empty.
    marks = all_(f"""SELECT a.* FROM attendance a JOIN class_sessions cs ON cs.id = a.session_id
                     WHERE cs.cohort_id = ? AND a.student_id IN ({','.join('?' * len(mine)) or 'NULL'})""", cohort_id, *mine)
    for s in sessions:
        got = [m for m in marks if m["session_id"] == s["id"]]
        s["counts"] = {k: sum(1 for m in got if m["status"] == k) for k, _ in STATUSES}
        # Students with no mark yet for this class.
        s["unrecorded"] = max(0, len(mine) - len(got))
    return render_template("attendance.html", active="/attendance", sessions=sessions, cohorts=cohorts, cohort_id=cohort_id,
                           n_students=len(mine), default_time=to_local_input(now_iso()))


@bp.post("/attendance/new")
@lead_only
def create():
    """Lead only: add a live class. The code is upper-cased with spaces turned into dashes and must be unique within the
    cohort; the Squad link, if given, must be http(s). Archived cohorts can't get new classes. Redirects to the new class.
    """
    cohort = get("SELECT * FROM cohorts WHERE id = ?", request.form.get("cohort_id", type=int))
    code = re.sub(r"\s+", "-", form("code").upper())
    title, held = form("title"), from_local_input(request.form.get("held_at"))
    squad = form("squad_url")
    if cohort and cohort["status"] == "archived":
        flash(f"{cohort['name']} is archived. Reopen it in Admin → Cohorts to add classes.", "error")
        return redirect("/attendance")
    if not cohort or not code or not title or not held:
        flash("Give the class a code, a title and a date and time.", "error")
        return redirect("/attendance")
    if squad and not re.match(r"^https?://", squad):
        flash("The Squad link must start with https://", "error")
        return redirect("/attendance")
    if get("SELECT 1 FROM class_sessions WHERE cohort_id = ? AND code = ?", cohort["id"], code):
        flash(f"Code {code} is already used in this cohort.", "error")
        return redirect("/attendance")
    sid = run("INSERT INTO class_sessions (cohort_id, code, title, held_at, squad_url, created_at) VALUES (?, ?, ?, ?, ?, ?)",
              cohort["id"], code, title, held, squad, now_iso()).lastrowid
    flash(f"Added {title}. Mark who attended below.", "ok")
    return redirect(f"/attendance/{sid}")


def load_session(sid):
    """A class with its cohort name, or 404."""
    s = get("SELECT cs.*, c.name AS cohort_name FROM class_sessions cs JOIN cohorts c ON c.id = cs.cohort_id WHERE cs.id = ?", sid)
    if not s:
        abort(404)
    return s


@bp.get("/attendance/<int:sid>")
@staff_only
def session(sid):
    """One class with each of the user's students in that cohort and their current mark. Students who joined after the
    class are flagged so the page can show it doesn't count against them.
    """
    s = load_session(sid)
    students = [u for u in my_students(g.user, in_view=False) if u["cohort_id"] == s["cohort_id"]]
    marks = {m["student_id"]: m for m in all_("SELECT * FROM attendance WHERE session_id = ?", sid)}
    for u in students:
        u["mark"] = marks.get(u["id"])
        u["joined_after"] = u["created_at"] > s["held_at"]
    return render_template("attendance_session.html", active="/attendance", s=s, students=students, statuses=STATUSES,
                           future=s["held_at"] > now_iso())


@bp.post("/attendance/<int:sid>")
@staff_only
def save(sid):
    """Save the marks from the class page in one transaction. Only the user's own students in the class's cohort and
    known statuses are accepted; other fields are ignored. The flash message says how many marks were added or changed.
    """
    s = load_session(sid)
    if is_archived(s["cohort_id"]):
        flash(f"{s['cohort_name']} is archived, so attendance can’t be changed.", "error")
        return redirect(f"/attendance/{sid}")
    allowed = {u["id"] for u in my_students(g.user, in_view=False) if u["cohort_id"] == s["cohort_id"]}
    now = now_iso()
    changed = 0
    with tx():
        for key, value in request.form.items():
            # Each student's radio group is named st_<student id>.
            if not key.startswith("st_") or not key[3:].isdigit():
                continue
            student_id = int(key[3:])
            if student_id not in allowed or value not in dict(STATUSES):
                continue
            c, u = _record_attendance(sid, student_id, value, "tutor", g.user["id"], now)
            changed += c + u
    run_rules()
    flash(f"Attendance saved ({changed} change{'s' if changed != 1 else ''}).", "ok")
    return redirect(f"/attendance/{sid}")
