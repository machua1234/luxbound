"""Weekly check-in: a 30-second pulse from each student, seen only by them and their tutor (and the lead).

Routes (students only):
- GET  /checkin   this week's form (confidence 1–5, time available, blockers, "please get in touch") and past check-ins
- POST /checkin   save it; the same form is also on My Progress

Saving and the follow-ups it may create (low confidence or a contact request) are in `luxbound/checkins.py`.
"""
from flask import Blueprint, abort, flash, g, redirect, render_template, request

from .. import checkins as ci
from ..auth import login_required
from ..timeutil import utcnow
from . import form, safe_back

bp = Blueprint("checkins", __name__)


@bp.get("/checkin")
@login_required
def page():
    """The check-in page for the signed-in student. Staff are sent to the Students list, where check-ins are shown."""
    if g.user["role"] != "student":
        return redirect("/students")
    at = utcnow()
    return render_template("checkin.html", active="/progress", current=ci.this_week(g.user["id"], at),
                           history=ci.history(g.user["id"], 10), levels=ci.CONFIDENCE, hours=ci.HOURS,
                           week=ci.week_label(ci.week_of(at)))


@bp.post("/checkin")
@login_required
def save():
    """Save this week's check-in. If it creates a follow-up for the tutor, the student is told their tutor will get in touch.
    Validation errors return to the form; otherwise redirect back (`back`) or to My Progress.
    """
    if g.user["role"] != "student":
        abort(403)
    try:
        flagged = ci.record(g.user, request.form.get("confidence", type=int), request.form.get("hours"),
                            form("blockers"), request.form.get("contact") == "1")
    except ValueError as err:
        flash(str(err), "error")
        return redirect("/checkin")
    flash("Thanks, your check-in is saved." + (" Your tutor will get in touch soon." if flagged else ""), "ok")
    return redirect(safe_back(request.form.get("back"), "/progress"))
