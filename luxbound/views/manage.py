"""Cohort lead: manage assignments, students and staff without CSV files.

- /assignments/new and /assignments/<id>/edit (lead only): add or change an assignment. After saving, every active
  student in the cohort gets a submission row (ensure_submission_rows) and the early-warning rules run straight away
  so reminders and flags use the new deadline.
- /students/new (lead only): add one student, log it on their timeline and email them an invite to set a password.
- /users/<id>/active (lead only): deactivate or reactivate anyone except yourself (accounts.set_active).
- /users/<id>/send-link (lead, or a tutor for a student they can see): email an invite or a password reset link.
Writes to an archived cohort are blocked earlier by cohorts.guard_staff_writes.
"""
import re

from flask import Blueprint, abort, flash, g, redirect, render_template, request

from ..accounts import send_invite, send_signin_link, set_active
from ..cohorts import default_cohort_id
from ..auth import can_see_student, is_staff, role_required
from ..db import all_, ensure_submission_rows, get, log_activity, run
from ..imports import EMAIL_RE
from ..rules import run_rules
from ..status import DEFAULT_SKILLS
from ..timeutil import from_local_input, now_iso, to_local_input
from . import form, safe_back

bp = Blueprint("manage", __name__)
lead_only = role_required("lead")
staff_only = role_required("tutor", "lead")


# ── Assignments ─────────────────────────────────────────────────────────────────────────
def read_assignment_form():
    """Read the assignment form into a dict ready for the assignments table, plus a list of error messages.
    Codes are upper-cased with spaces turned into dashes; the deadline is converted from EAT input to UTC ISO;
    deliverables (one per line or separated by ;) are stored as one "; "-joined string."""
    data = dict(
        cohort_id=request.form.get("cohort_id", type=int),
        code=re.sub(r"\s+", "-", form("code").upper()),
        title=form("title"),
        week=request.form.get("week", type=int),
        kind="project" if request.form.get("kind") == "project" else "assignment",
        skill=form("skill"),
        required=1 if request.form.get("required") else 0,
        due_at=from_local_input(request.form.get("due_at")),
        squad_url=form("squad_url"),
        deliverables="; ".join(x.strip() for x in re.split(r"[;\n]", form("deliverables")) if x.strip()),
    )
    errors = []
    if not get("SELECT 1 FROM cohorts WHERE id = ?", data["cohort_id"]):
        errors.append("Choose a cohort.")
    if not data["code"]:
        errors.append("Add a short code, e.g. W13-WIN.")
    if not data["title"]:
        errors.append("Add a title.")
    if not data["due_at"]:
        errors.append("Pick a deadline.")
    if data["squad_url"] and not re.match(r"^https?://", data["squad_url"]):
        errors.append("The Squad link must start with https://")
    return data, errors


def assignment_form(a, errors=None, status=200):
    """Render the add/edit assignment form for values `a` (a DB row or the submitted dict).
    The cohort list shows active cohorts plus this assignment's own cohort, even if it is archived."""
    return render_template(
        "assignment_form.html", active="/assignments", a=a, errors=errors or [],
        cohorts=all_("SELECT * FROM cohorts WHERE status = 'active' OR id = ? ORDER BY id DESC", a.get("cohort_id") if a else None),
        skills=sorted({*DEFAULT_SKILLS, *(r["skill"] for r in all_("SELECT DISTINCT skill FROM assignments WHERE skill != ''"))}),
        due_local=to_local_input(a.get("due_at")) if a else "",
    ), status


@bp.get("/assignments/new")
@lead_only
def assignment_new():
    """Lead: blank assignment form, required by default, in the cohort currently in view."""
    cohort = {"id": default_cohort_id()}
    return assignment_form({"cohort_id": cohort["id"] if cohort else None, "required": 1, "kind": "assignment"})


@bp.post("/assignments/new")
@lead_only
def assignment_create():
    """Lead: add an assignment (the code must be unique within the cohort), create submission rows for every active
    student, run the rules, then go to the assignment's page."""
    data, errors = read_assignment_form()
    if not errors and get("SELECT 1 FROM assignments WHERE cohort_id = ? AND code = ?", data["cohort_id"], data["code"]):
        errors.append(f"Code {data['code']} is already used in this cohort.")
    if errors:
        return assignment_form(data, errors, 400)
    aid = run("""INSERT INTO assignments (cohort_id, code, title, week, kind, skill, required, due_at, squad_url, deliverables, created_at)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
              data["cohort_id"], data["code"], data["title"], data["week"], data["kind"], data["skill"], data["required"],
              data["due_at"], data["squad_url"], data["deliverables"], now_iso()).lastrowid
    ensure_submission_rows(data["cohort_id"])
    run_rules()
    flash(f"Added {data['title']}. Every active student in the cohort now has it on My Progress.", "ok")
    return redirect(f"/assignments/{aid}")


@bp.get("/assignments/<int:aid>/edit")
@lead_only
def assignment_edit(aid):
    """Lead: edit form for an existing assignment (404 if it doesn't exist)."""
    a = get("SELECT * FROM assignments WHERE id = ?", aid)
    if not a:
        abort(404)
    return assignment_form(a)


@bp.post("/assignments/<int:aid>/edit")
@lead_only
def assignment_update(aid):
    """Lead: save changes to an assignment (its cohort can't change) and rerun the rules so reminders follow a new
    deadline. Students with an approved extension keep their own deadline."""
    old = get("SELECT * FROM assignments WHERE id = ?", aid)
    if not old:
        abort(404)
    data, errors = read_assignment_form()
    data["cohort_id"] = old["cohort_id"]  # moving between cohorts would orphan submissions
    if not errors and data["code"] != old["code"] and get(
            "SELECT 1 FROM assignments WHERE cohort_id = ? AND code = ? AND id != ?", old["cohort_id"], data["code"], aid):
        errors.append(f"Code {data['code']} is already used in this cohort.")
    if errors:
        return assignment_form({**data, "id": aid}, errors, 400)
    run("""UPDATE assignments SET code = ?, title = ?, week = ?, kind = ?, skill = ?, required = ?, due_at = ?,
           squad_url = ?, deliverables = ? WHERE id = ?""",
        data["code"], data["title"], data["week"], data["kind"], data["skill"], data["required"], data["due_at"],
        data["squad_url"], data["deliverables"], aid)
    run_rules()
    moved = " Reminders now use the new deadline (students with an approved extension keep theirs)." if data["due_at"] != old["due_at"] else ""
    flash(f"Saved {data['title']}.{moved}", "ok")
    return redirect(f"/assignments/{aid}")


# ── Students ────────────────────────────────────────────────────────────────────────────
def student_form(values, errors=None, status=200):
    """Render the add-student form with the active cohorts and active tutors to choose from."""
    return render_template("student_form.html", active="/students", v=values, errors=errors or [],
                           cohorts=all_("SELECT * FROM cohorts WHERE status = 'active' ORDER BY id DESC"),
                           tutors=all_("SELECT * FROM users WHERE role = 'tutor' AND active = 1 ORDER BY first_name")), status


@bp.get("/students/new")
@lead_only
def student_new():
    """Lead: blank add-student form, with the cohort currently in view selected."""
    cohort = {"id": default_cohort_id()}
    return student_form({"cohort_id": cohort["id"] if cohort else None})


@bp.post("/students/new")
@lead_only
def student_create():
    """Lead: add a student (unique email, a cohort, optional tutor). Creates their submission rows, adds a timeline
    entry and emails an invite link so they can set a password. The account has no password until then."""
    v = dict(email=form("email").lower(), first_name=form("first_name"), last_name=form("last_name"),
             cohort_id=request.form.get("cohort_id", type=int), tutor_id=request.form.get("tutor_id", type=int))
    errors = []
    if not EMAIL_RE.match(v["email"]):
        errors.append("Enter a valid email address.")
    elif get("SELECT 1 FROM users WHERE email = ?", v["email"]):
        errors.append("Someone with that email is already registered.")
    if not v["first_name"]:
        errors.append("Enter a first name.")
    if not get("SELECT 1 FROM cohorts WHERE id = ?", v["cohort_id"]):
        errors.append("Choose a cohort.")
    if v["tutor_id"] and not get("SELECT 1 FROM users WHERE id = ? AND role = 'tutor'", v["tutor_id"]):
        errors.append("Choose a tutor from the list.")
    if errors:
        return student_form(v, errors, 400)
    sid = run("""INSERT INTO users (email, first_name, last_name, role, cohort_id, tutor_id, created_at)
                 VALUES (?, ?, ?, 'student', ?, ?, ?)""",
              v["email"], v["first_name"], v["last_name"], v["cohort_id"], v["tutor_id"], now_iso()).lastrowid
    ensure_submission_rows(v["cohort_id"])
    log_activity(sid, g.user["id"], "added", f"Added to the portal by {g.user['first_name']}")
    send_invite(sid)
    flash(f"Added {v['first_name']} and emailed an invite to set a password.", "ok")
    return redirect(f"/students/{sid}")


# ── Any person: deactivate / reactivate, send a sign-in link ────────────────────────────
@bp.post("/users/<int:uid>/active")
@lead_only
def user_active(uid):
    """Lead: deactivate (form active=0) or reactivate (active=1) any user except themselves.
    Deactivating signs them out and closes follow-ups about them (accounts.set_active); reactivating a student
    fills in any submission rows they are missing. Redirects to the safe "back" page or /admin."""
    u = get("SELECT * FROM users WHERE id = ?", uid)
    if not u:
        abort(404)
    if uid == g.user["id"]:
        flash("You can’t deactivate your own account.", "error")
        return redirect(safe_back(request.form.get("back"), "/admin"))
    active = request.form.get("active") == "1"
    set_active(uid, active, f"{u['first_name']} deactivated by {g.user['first_name']}", g.user["id"])
    if active and u["role"] == "student" and u["cohort_id"]:
        ensure_submission_rows(u["cohort_id"])
    flash(f"{u['first_name']} {'reactivated' if active else 'deactivated — they can no longer sign in, and get no reminders'}.", "ok")
    return redirect(safe_back(request.form.get("back"), "/admin"))


@bp.post("/users/<int:uid>/send-link")
@staff_only
def user_send_link(uid):
    """Email an active user an invite (no password yet) or a password reset link.
    The lead can do this for anyone; a tutor only for students they can see. Anyone else gets 404, not 403,
    so the route doesn't reveal which users exist."""
    u = get("SELECT * FROM users WHERE id = ? AND active = 1", uid)
    if not u:
        abort(404)
    allowed = g.user["role"] == "lead" or (u["role"] == "student" and can_see_student(g.user, uid))
    if not allowed or not is_staff(g.user):
        abort(404)
    kind = send_signin_link(uid)
    flash(f"Emailed {u['first_name']} {'an invite' if kind == 'invite' else 'a password reset link'}.", "ok")
    return redirect(safe_back(request.form.get("back"), f"/students/{uid}"))
