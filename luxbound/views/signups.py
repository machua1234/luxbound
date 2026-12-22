"""Admin → Sign-ups (cohort lead only): the join codes people use to create their own accounts, and tutors waiting
for approval.

- GET  /admin/signups                      codes for each cohort, the tutor code, pending tutors, recent student sign-ups
- POST /admin/signups/cohort/<id>/code     action=new makes a fresh student code for that cohort, action=off turns it off
- POST /admin/signups/tutor-code           the same for the tutor code
- POST /admin/signups/<uid>/approve|decline  let a pending tutor sign in, or refuse them
- POST /admin/signups/<uid>/confirm        confirm someone's email for them (e.g. the email never arrived)
Making a new code stops the old one working straight away, so it is the way to "revoke" a code that leaked.
"""
from flask import Blueprint, abort, flash, redirect, render_template, request

from .. import signup as su
from ..auth import role_required
from ..cohorts import get_cohort
from ..db import all_, get
from ..notify import portal_url
from ..security import audit

bp = Blueprint("signups", __name__)
lead_only = role_required("lead")


@bp.get("/admin/signups")
@lead_only
def page():
    """The sign-ups page."""
    cohorts = all_("""SELECT c.*, (SELECT COUNT(*) FROM users u WHERE u.cohort_id = c.id AND u.role = 'student') AS students
                      FROM cohorts c ORDER BY c.status, c.name""")
    recent = all_("""SELECT u.id, u.first_name, u.last_name, u.email, u.created_at, c.name AS cohort, t.first_name AS tutor
                     FROM activity a JOIN users u ON u.id = a.student_id
                     LEFT JOIN cohorts c ON c.id = u.cohort_id LEFT JOIN users t ON t.id = u.tutor_id
                     WHERE a.kind = 'signed_up' ORDER BY a.created_at DESC LIMIT 20""")
    return render_template("signups.html", active="/admin", cohorts=cohorts, tutor_code=su.tutor_code(),
                           pending=su.pending_tutors(), unconfirmed=su.unconfirmed_signups(), recent=recent,
                           base=portal_url(), verification=su.verification_required())


def _code_action(save, label):
    """Shared by both code forms: action=new saves a fresh code, action=off saves None. Returns the flash text."""
    if request.form.get("action") == "off":
        save(None)
        return f"Sign-up with the {label} code is off. Nobody can use the old code."
    code = su.new_code()
    save(code)
    return f"New {label} code: {code}. The old one no longer works."


@bp.post("/admin/signups/cohort/<int:cid>/code")
@lead_only
def cohort_code(cid):
    """New student code for a cohort, or turn it off. Archived cohorts can't take sign-ups."""
    c = get_cohort(cid)
    if not c:
        abort(404)
    if c["status"] == "archived" and request.form.get("action") != "off":
        flash(f"{c['name']} is archived, so new students can’t join it.", "error")
        return redirect("/admin/signups")
    flash(_code_action(lambda code: su.set_cohort_code(cid, code), f"{c['name']} student"), "ok")
    return redirect("/admin/signups")


@bp.post("/admin/signups/tutor-code")
@lead_only
def tutor_code():
    """New tutor code, or turn tutor sign-up off."""
    flash(_code_action(su.set_tutor_code, "tutor"), "ok")
    return redirect("/admin/signups")


@bp.post("/admin/signups/<int:uid>/<action>")
@lead_only
def decide(uid, action):
    """Approve or decline a pending tutor, or confirm an unconfirmed sign-up's email for them."""
    user = get("SELECT * FROM users WHERE id = ?", uid)
    if not user or action not in ("approve", "decline", "confirm"):
        abort(404)
    name = f"{user['first_name']} {user['last_name']}".strip()
    if action == "confirm":
        result = su.complete_verification(uid)
        if result:
            audit("signup.confirm_for", user["email"])
            flash(f"Confirmed {name}’s email. " + ("They can sign in now." if result == "student"
                                                     else "They’re now in the approval list below."), "ok")
        else:
            flash(f"{name}’s email is already confirmed.", "error")
    elif action == "approve" and su.approve(uid):
        audit("signup.approve", user["email"])
        flash(f"Approved {name}. They can sign in now and have been told by email.", "ok")
    elif action == "decline" and su.decline(uid):
        audit("signup.decline", user["email"])
        flash(f"Declined {name}. Their account stays switched off; you can turn it on later under Workload.", "ok")
    else:
        flash(f"{name} isn’t waiting for approval any more.", "error")
    return redirect("/admin/signups")
