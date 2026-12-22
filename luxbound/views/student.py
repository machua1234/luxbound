"""Student-facing pages: My Progress, the assignment record that every notice links to, and catch-up plans.

Routes (sign-in required):
- GET  /progress                 student only: their required work grouped into "needs action", "upcoming",
                                 "waiting for tutor" and "done", plus tickets, plans, attendance, office hours and
                                 this week's check-in card
- GET  /progress/<id>            one submission record; also opened by staff who can see the student
- POST /progress/<id>/claim      the student says "I already submitted"; their tutor gets a verify follow-up
- GET  /plans/<id>               a catch-up plan (student or staff)
- POST /plans/<id>/agree         the student agrees to the plan; the tutor is told
- POST /plans/<id>/complete      staff mark the plan done, closing its check-in follow-up

The query helpers at the top (`submissions_for`, `tickets_for`, `plans_for`) are also used by `views/staff.py`.
"""

from flask import Blueprint, abort, flash, g, redirect, render_template, request

from .. import messages as msg
from .. import checkins as ci
from ..auth import can_see_student, is_staff, login_required
from ..db import all_, get, run
from ..rules import close_followups, create_followup
from ..status import (SUBMISSION_STATUSES, deliverables_phrase, derive, split_items, staff_next_step,
                      student_next_step)
from ..timeutil import add_working_days, fmt, now_iso, utcnow

bp = Blueprint("student", __name__)


def submissions_for(student_id):
    """All of a student's submissions joined with their assignment details, earliest effective deadline first."""
    return all_("""
        SELECT s.*, a.title, a.week, a.kind, a.skill, a.due_at, a.squad_url, a.deliverables, a.required, a.code
        FROM submissions s JOIN assignments a ON a.id = s.assignment_id
        WHERE s.student_id = ? ORDER BY COALESCE(s.due_override_at, a.due_at)""", student_id)


def tickets_for(student_id):
    """A student's tickets with assignment title and assignee name; open ones first, newest first within each group."""
    return all_("""
        SELECT t.*, a.title AS assignment_title, u.first_name AS assignee_name
        FROM tickets t LEFT JOIN assignments a ON a.id = t.assignment_id LEFT JOIN users u ON u.id = t.assignee_id
        WHERE t.student_id = ? ORDER BY t.status = 'resolved', t.created_at DESC""", student_id)


def plans_for(student_id):
    """A student's catch-up plans with the tutor's name, newest first."""
    return all_("""SELECT p.*, u.first_name AS tutor_first, u.last_name AS tutor_last
                   FROM catchup_plans p JOIN users u ON u.id = p.tutor_id
                   WHERE p.student_id = ? ORDER BY p.created_at DESC""", student_id)


def with_status(rows, at):
    """Add the derived status (`d`) and a readable deliverables phrase (`what`) to each submission row, in place."""
    for r in rows:
        r["d"] = derive(r, at)
        r["what"] = deliverables_phrase(r["deliverables"])
    return rows


@bp.get("/progress")
@login_required
def progress():
    """My Progress page for the signed-in student (staff are sent to the home page). Read-only.

    The weekly check-in card is hidden when check-ins are turned off or the student's cohort is archived.
    """
    if g.user["role"] != "student":
        return redirect("/")
    at = utcnow()
    subs = with_status([s for s in submissions_for(g.user["id"]) if s["required"]], at)
    groups = {"action": [], "upcoming": [], "waiting": [], "done": []}
    for s in subs:
        d = s["d"]
        # Each item goes into exactly one group; the order of these checks decides which one.
        if d["done"]:
            groups["done"].append(s)
        elif s["status"] in ("awaiting_review", "student_claimed"):
            groups["waiting"].append(s)
        elif d["overdue"] or d["needs_confirm"] or d["soon"] or s["status"] == "revision_requested":
            groups["action"].append(s)
        else:
            groups["upcoming"].append(s)
    tickets = tickets_for(g.user["id"])
    tutor = get("SELECT first_name, last_name FROM users WHERE id = ?", g.user["tutor_id"]) if g.user["tutor_id"] else None
    return render_template(
        "progress.html", active="/progress", at=at, groups=groups, total=len(subs),
        submitted=len(groups["done"]) + len(groups["waiting"]),
        any_overdue=any(s["d"]["overdue"] for s in groups["action"]),
        open_tickets=[t for t in tickets if t["status"] != "resolved"],
        plans=[p for p in plans_for(g.user["id"]) if p["status"] != "completed"], tutor=tutor,
        attendance=_attendance(g.user["id"]), office=office_summary(g.user["id"], at),
        checkin_on=ci.enabled() and not g.get("cohort_archived"), checkin=ci.this_week(g.user["id"], at),
        levels=ci.CONFIDENCE, hours=ci.HOURS,
    )


def office_summary(student_id, at):
    """Upcoming and past office hours bookings for the progress page (see `officehours.summary_for`)."""
    from ..officehours import summary_for
    return summary_for(student_id, at)


def _attendance(student_id):
    """The student's last 6 live classes and attendance rate, for the progress page card."""
    from .attendance import attendance_for
    rows, rate, attended, counted = attendance_for(student_id, limit=6)
    return dict(rows=rows, rate=rate, attended=attended, counted=counted)


def load_submission(sub_id):
    """One submission with its assignment details, or None. Callers do the permission check."""
    return get("""SELECT s.*, a.title, a.week, a.kind, a.skill, a.due_at, a.squad_url, a.deliverables, a.required,
                         a.cohort_id
                  FROM submissions s JOIN assignments a ON a.id = s.assignment_id WHERE s.id = ?""", sub_id)


@bp.get("/progress/<int:sub_id>")
@login_required
def record(sub_id):
    """The assignment record: status, what to do next, missing items, history, notices and tickets about this item.

    Anyone who can see the student may open it. The owner gets the student's next step and the "I already submitted"
    button; staff get the staff next step and the status controls.
    """
    s = load_submission(sub_id)
    if not s or not can_see_student(g.user, s["student_id"]):
        abort(404)
    at = utcnow()
    d = derive(s, at)
    is_owner = g.user["id"] == s["student_id"]
    return render_template(
        "record.html", active="/progress" if is_owner else "/students", s=s, d=d, at=at, is_owner=is_owner,
        staff=is_staff(g.user), student=get("SELECT * FROM users WHERE id = ?", s["student_id"]),
        next_step=student_next_step(s, d) if is_owner else staff_next_step(s, d),
        what=deliverables_phrase(s["deliverables"]), missing=split_items(s["revision_items"]),
        # Offer "I already submitted" once the deadline has passed, or any time the item is marked outstanding.
        can_claim=is_owner and s["status"] in ("not_checked", "outstanding", "revision_requested")
                  and (d["past"] or s["status"] == "outstanding"),
        events=all_("""SELECT e.*, u.first_name FROM submission_events e LEFT JOIN users u ON u.id = e.actor_id
                       WHERE submission_id = ? ORDER BY e.created_at DESC, e.id DESC""", s["id"]),
        notices=all_("SELECT * FROM notifications WHERE user_id = ? AND link = ? ORDER BY created_at DESC",
                     s["student_id"], f"/progress/{s['id']}"),
        tickets=all_("SELECT * FROM tickets WHERE student_id = ? AND assignment_id = ? ORDER BY created_at DESC",
                     s["student_id"], s["assignment_id"]),
        statuses=SUBMISSION_STATUSES,
    )


@bp.post("/progress/<int:sub_id>/claim")
@login_required
def claim(sub_id):
    """The student selects "I already submitted". Only the owner may do this, and only from not checked, outstanding or
    revision requested. The status becomes `student_claimed`, the event is logged, and the tutor gets a verify
    follow-up (due in one working day) plus an alert. Repeating it on another status just shows the thank-you message.
    """
    s = load_submission(sub_id)
    if not s or s["student_id"] != g.user["id"]:
        abort(404)
    if s["status"] in ("not_checked", "outstanding", "revision_requested"):
        now = now_iso()
        note = (request.form.get("note") or "").strip()[:500] or None
        run("UPDATE submissions SET status = 'student_claimed', student_note = ?, status_source = 'student', updated_at = ? WHERE id = ?",
            note, now, s["id"])
        run("""INSERT INTO submission_events (submission_id, actor_id, from_status, to_status, note, created_at)
               VALUES (?, ?, ?, 'student_claimed', 'Student selected “I already submitted”', ?)""",
            s["id"], g.user["id"], s["status"], now)
        if g.user["tutor_id"]:
            # The timestamp in the rule key makes each claim its own follow-up; set_status closes them all via verify:<id>:%.
            create_followup("verify", g.user["tutor_id"],
                            f"{g.user['first_name']} says they submitted {s['title']}. Check Squad and update the status.",
                            add_working_days(utcnow(), 1), student_id=g.user["id"], rule_key=f"verify:{s['id']}:{now}")
            msg.staff_alert(g.user["tutor_id"], f"Please verify: {s['title']}",
                            f"{g.user['first_name']} {g.user['last_name']} selected “I already submitted”.",
                            f"/progress/{s['id']}")
    flash("Thanks — your tutor will check Squad and update your record.", "ok")
    return redirect(f"/progress/{s['id']}")


def load_plan(plan_id):
    """A catch-up plan with the tutor's name, or None. Callers do the permission check."""
    return get("""SELECT p.*, u.first_name AS tutor_first, u.last_name AS tutor_last
                  FROM catchup_plans p JOIN users u ON u.id = p.tutor_id WHERE p.id = ?""", plan_id)


@bp.get("/plans/<int:plan_id>")
@login_required
def plan(plan_id):
    """Show a catch-up plan to the student it belongs to or to staff who can see that student."""
    p = load_plan(plan_id)
    if not p or not can_see_student(g.user, p["student_id"]):
        abort(404)
    is_owner = g.user["id"] == p["student_id"]
    return render_template("plan.html", active="/progress" if is_owner else "/students", p=p, is_owner=is_owner)


@bp.post("/plans/<int:plan_id>/agree")
@login_required
def plan_agree(plan_id):
    """The student agrees to a proposed plan. Only the plan's student may do this; the tutor gets an alert."""
    p = load_plan(plan_id)
    if not p or p["student_id"] != g.user["id"]:
        abort(404)
    if p["status"] == "proposed":
        run("UPDATE catchup_plans SET status = 'agreed', agreed_at = ? WHERE id = ?", now_iso(), p["id"])
        msg.staff_alert(p["tutor_id"], f"{g.user['first_name']} agreed to the catch-up plan",
                        f"Check-in on {fmt(p['check_in_at'])}.", f"/plans/{p['id']}")
    flash("Plan agreed. Your tutor has been notified.", "ok")
    return redirect("/progress")


@bp.post("/plans/<int:plan_id>/complete")
@login_required
def plan_complete(plan_id):
    """Staff who can see the student mark the plan complete; its open follow-ups (the check-in) are closed."""
    p = load_plan(plan_id)
    if not p or not is_staff(g.user) or not can_see_student(g.user, p["student_id"]):
        abort(404)
    run("UPDATE catchup_plans SET status = 'completed', completed_at = ? WHERE id = ?", now_iso(), p["id"])
    close_followups("plan_id = ?", [p["id"]], "Plan completed")
    flash("Plan marked complete.", "ok")
    return redirect(f"/students/{p['student_id']}")
