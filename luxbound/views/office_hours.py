"""Office hours: tutors publish 1:1 slots; students book one about a ticket, a catch-up plan or anything else.

Routes:
- GET  /office-hours                         students see their tutor's free slots and their bookings; staff see
                                             booked, to-mark, open and recent slots (`student_view` / `staff_view`)
- POST /office-hours/slots                   tutor only: add slots (optionally repeating weekly)
- POST /office-hours/slots/<id>/cancel       the slot's tutor or the lead: cancel a slot, telling any booked student
- POST /office-hours/book                    student only: book a slot
- POST /office-hours/bookings/<id>/cancel    the student, their slot's tutor or the lead: cancel a booking
- POST /office-hours/bookings/<id>/mark      the slot's tutor or the lead: attended / didn't come
- GET  /office-hours/bookings/<id>.ics       a calendar file for an active booking

The rules (who can book what, limits, notices, reminders) live in `luxbound/officehours.py`; these handlers check
who is asking, call it, and turn its ValueError messages into flash messages.
"""
from datetime import timedelta
from itertools import groupby

from flask import Blueprint, Response, abort, flash, g, redirect, render_template, request

from .. import officehours as oh
from ..auth import login_required, role_required
from ..db import all_, get
from ..notify import portal_url
from ..timeutil import EAT, iso, utcnow
from . import form

bp = Blueprint("office_hours", __name__)
tutor_only = role_required("tutor")
staff_only = role_required("tutor", "lead")
BOOK_AHEAD_DAYS = 21


def _by_day(rows):
    """Group slots (already sorted by start time) into [(day label, [slots])] for the page."""
    return [(day, list(items)) for day, items in groupby(rows, key=lambda r: oh.day_label(r["starts_at"]))]


@bp.get("/office-hours")
@login_required
def index():
    """Office hours page: the student view for students, the staff view for tutors and the lead."""
    return student_view() if g.user["role"] == "student" else staff_view()


def student_view():
    """Free slots of the student's tutor(s) from an hour from now up to 21 days ahead, the student's own bookings, and
    their open tickets and plans to link a booking to. `?ticket=` or `?plan=` pre-fill the topic. Booking is disabled
    once they hold the maximum number of upcoming bookings.
    """
    at = utcnow()
    tutors = oh.tutors_for(g.user)
    # [0] matches nobody, so the IN (...) stays valid when the student has no tutor.
    ids = [t["id"] for t in tutors] or [0]
    available = oh.slots(f"sl.tutor_id IN ({','.join('?' * len(ids))}) AND sl.status = 'open' AND b.id IS NULL "
                         "AND sl.starts_at >= ? AND sl.starts_at <= ?",
                         *ids, iso(at + oh.BOOK_CUTOFF), iso(at + timedelta(days=BOOK_AHEAD_DAYS)))
    mine = oh.summary_for(g.user["id"], at)
    tickets = all_("SELECT * FROM tickets WHERE student_id = ? AND status != 'resolved' ORDER BY created_at DESC", g.user["id"])
    plans = all_("SELECT * FROM catchup_plans WHERE student_id = ? AND status != 'completed' ORDER BY created_at DESC", g.user["id"])
    ticket_id = request.args.get("ticket", type=int)
    plan_id = request.args.get("plan", type=int)
    prefill = ""
    if ticket_id and (t := next((t for t in tickets if t["id"] == ticket_id), None)):
        prefill = f"My {t['skill']} ticket #{t['id']}: {t['trying_to_do']}"[:300]
    elif plan_id and any(p["id"] == plan_id for p in plans):
        prefill = "Going through my catch-up plan and what to do first."
    return render_template("office_hours_student.html", active="/office-hours", at=at, tutors=tutors,
                           days=_by_day(available), mine=mine, full=len(mine["upcoming"]) >= oh.MAX_UPCOMING,
                           tickets=tickets, plans=plans, ticket_id=ticket_id, plan_id=plan_id, prefill=prefill,
                           max_upcoming=oh.MAX_UPCOMING, ahead=BOOK_AHEAD_DAYS)


def staff_view():
    """The staff page. Tutors see their own slots; the lead sees everyone's, or one tutor's with `?tutor=`.
    Shows upcoming bookings, finished bookings still to mark, open slots for the next 28 days and the last 21 days of
    outcomes. The add-slots form defaults to the next weekday, and only tutors can add slots.
    """
    at = utcnow()
    now = iso(at)
    tutors = all_("SELECT * FROM users WHERE role = 'tutor' AND active = 1 ORDER BY first_name")
    if g.user["role"] == "tutor":
        tutor_id = g.user["id"]
    else:
        tutor_id = request.args.get("tutor", type=int)
    # No tutor picked (lead only) means every tutor's slots.
    scope, params = ("sl.tutor_id = ?", [tutor_id]) if tutor_id else ("1 = 1", [])
    booked = oh.slots(f"{scope} AND b.id IS NOT NULL AND b.status = 'booked' AND sl.ends_at > ?", *params, now)
    to_mark = oh.slots(f"{scope} AND b.status = 'booked' AND sl.starts_at <= ? AND sl.ends_at <= ?", *params, now, now)
    # Slots in progress appear under "booked" and can already be marked.
    open_slots = oh.slots(f"{scope} AND sl.status = 'open' AND b.id IS NULL AND sl.starts_at > ? AND sl.starts_at <= ?",
                          *params, now, iso(at + timedelta(days=28)))
    recent = all_(f"""SELECT b.*, sl.starts_at, sl.tutor_id, u.first_name AS s_first, u.last_name AS s_last,
                             t.first_name AS tutor_first FROM bookings b
                      JOIN office_slots sl ON sl.id = b.slot_id JOIN users u ON u.id = b.student_id JOIN users t ON t.id = sl.tutor_id
                      WHERE {scope} AND b.status IN ('attended','no_show','cancelled')
                      AND COALESCE(b.marked_at, b.cancelled_at) >= ? ORDER BY sl.starts_at DESC LIMIT 30""",
                   *params, iso(at - timedelta(days=21)))
    for row in booked + to_mark:
        row["no_shows"] = oh.no_shows(row["student_id"])
        row["started"] = row["starts_at"] <= now
    nxt = (at.astimezone(EAT) + timedelta(days=1))
    # Skip Saturday and Sunday.
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return render_template("office_hours_staff.html", active="/office-hours", at=at, tutors=tutors, tutor_id=tutor_id,
                           booked=booked, to_mark=to_mark, open_days=_by_day(open_slots), n_open=len(open_slots),
                           recent=recent, lengths=oh.LENGTHS, default_day=nxt.strftime("%Y-%m-%d"),
                           can_add=g.user["role"] == "tutor", show_tutor=not tutor_id)


@bp.post("/office-hours/slots")
@tutor_only
def add_slots():
    """Tutor only: create slots from the form (day, start and end time, slot length, location, number of weeks).
    Past and overlapping slots are skipped and the message says how many.
    """
    try:
        created, skipped = oh.create_slots(
            g.user["id"], form("day"), form("start"), form("end"), request.form.get("length", type=int),
            form("location")[:300], request.form.get("weeks", 1, type=int))
    except ValueError as err:
        flash(str(err), "error")
        return redirect("/office-hours")
    note = f" Skipped {skipped} that were in the past or overlapped slots you already have." if skipped else ""
    flash(f"Added {created} slot{'s' if created != 1 else ''}. Your students can book them now.{note}" if created
          else f"No new slots added.{note}", "ok" if created else "error")
    return redirect("/office-hours")


def _slot_for_staff(slot_id):
    """A slot the user may manage: their own, or any slot for the lead. 404 if missing, 403 otherwise."""
    slot = get("SELECT * FROM office_slots WHERE id = ?", slot_id)
    if not slot:
        abort(404)
    if g.user["role"] != "lead" and slot["tutor_id"] != g.user["id"]:
        abort(403)
    return slot


@bp.post("/office-hours/slots/<int:slot_id>/cancel")
@staff_only
def cancel_slot(slot_id):
    """Cancel a slot (with a reason). If it was booked, the student is told. Cancelling twice does nothing."""
    slot = _slot_for_staff(slot_id)
    if slot["status"] == "cancelled":
        return redirect("/office-hours")
    try:
        told = oh.cancel_slot(slot, g.user, form("reason")[:300])
    except ValueError as err:
        flash(str(err), "error")
        return redirect("/office-hours")
    flash("Slot cancelled. The student has been told." if told else "Slot removed.", "ok")
    return redirect("/office-hours")


@bp.post("/office-hours/book")
@login_required
def book():
    """Student only: book a slot, optionally linked to one of their tickets or catch-up plans."""
    if g.user["role"] != "student":
        abort(403)
    try:
        oh.book(g.user, request.form.get("slot_id", type=int), form("topic"),
                request.form.get("ticket_id", type=int), request.form.get("plan_id", type=int))
    except ValueError as err:
        flash(str(err), "error")
        return redirect("/office-hours")
    flash("Booked. You’ll get a reminder two hours before, and you can add it to your calendar below.", "ok")
    return redirect("/office-hours")


def _booking_for(bid, manage=False):
    """A booking the user may see. With `manage=True`, only the slot's tutor or the lead (403 for the student).
    Otherwise the booked student may see it too; anyone else gets a 404.
    """
    b = oh.booking(bid)
    if not b:
        abort(404)
    staff_ok = g.user["role"] == "lead" or b["tutor_id"] == g.user["id"]
    if manage and not staff_ok:
        abort(403)
    if not (staff_ok or b["student_id"] == g.user["id"]):
        abort(404)
    return b


@bp.post("/office-hours/bookings/<int:bid>/cancel")
@login_required
def cancel_booking(bid):
    """Cancel a booking (student or staff). The other side is told and the slot opens again. A student cancelling close
    to the start gets a gentle reminder to cancel earlier.
    """
    b = _booking_for(bid)
    try:
        late = oh.cancel_booking(b, g.user, form("reason")[:300])
    except ValueError as err:
        flash(str(err), "error")
        return redirect("/office-hours")
    if g.user["id"] == b["student_id"]:
        flash("Cancelled. Your tutor has been told." + (" It was close to the start time, so book earlier next time "
                                                         "if you can." if late else ""), "ok")
    else:
        flash(f"Cancelled. {b['first_name']} has been told. The slot is open again.", "ok")
    return redirect("/office-hours")


@bp.post("/office-hours/bookings/<int:bid>/mark")
@staff_only
def mark(bid):
    """Staff: mark a booking as attended or no-show, with an optional note."""
    b = _booking_for(bid, manage=True)
    try:
        oh.mark(b, g.user, request.form.get("status", ""), form("note"))
    except ValueError as err:
        flash(str(err), "error")
        return redirect("/office-hours")
    flash(f"Marked {b['first_name']} as {'attended' if request.form.get('status') == 'attended' else 'a no-show'}.", "ok")
    return redirect("/office-hours")


@bp.get("/office-hours/bookings/<int:bid>.ics")
@login_required
def calendar(bid):
    """Download the booking as an .ics calendar file. Cancelled bookings have no calendar file."""
    b = _booking_for(bid)
    if b["status"] == "cancelled":
        abort(404)
    return Response(oh.ics(b, portal_url()), mimetype="text/calendar",
                    headers={"Content-Disposition": f'attachment; filename="office-hours-{bid}.ics"'})
