"""Office hours: tutors publish 1:1 slots, students book one, with reminders, cancellations and no-show tracking.

This is the business logic behind the /office-hours pages (see views/office_hours.py). It holds no routes itself.

- Tutors publish slots with `create_slots` (one date range split into equal slots, optionally repeated weekly) and can
  cancel a slot with `cancel_slot`.
- Students book one slot with `book` (with their own tutor, or any tutor if they have none; at most MAX_UPCOMING
  at once; closing BOOK_CUTOFF before the start) and can cancel with `cancel_booking`; the slot then opens up again.
- After the slot the tutor marks it attended or no-show with `mark`.
- `run_office_hours_rules` is called by the rules engine (rules.py): it sends reminders before a slot and creates an
  "oh-mark:<booking id>" follow-up for the tutor when a finished booking hasn't been marked yet.
- Notices and emails go through messages.py; `ics` builds a calendar file for a booking.

Tables: office_slots (one row per slot) and bookings (at most one live booking per slot, enforced by a unique index,
which is why `book` catches IntegrityError). Times are stored as UTC ISO strings and shown in EAT.
"""
import sqlite3
from datetime import timedelta, timezone

from . import messages as msg
from .db import all_, get, run, tx
from .timeutil import EAT, HOUR, add_working_days, fmt, from_local_input, iso, parse, utcnow

BOOK_CUTOFF = HOUR          # bookings close an hour before the slot starts
LATE_CANCEL = 2 * HOUR      # cancelling inside this window is shown to the tutor as a late cancellation
REMIND_BEFORE = 2 * HOUR    # students get a reminder this long before
MAX_UPCOMING = 2            # upcoming bookings a student can hold at once
LENGTHS = (15, 20, 30, 45, 60)
MAX_SLOTS_PER_ADD = 60


def name(u) -> str:
    """Full name of a user (or booking) row, from its first_name and last_name columns."""
    return f"{u['first_name']} {u['last_name']}".strip()


def tutors_for(student) -> list[dict]:
    """Students book their own tutor. Anyone without an (active) tutor can book any tutor."""
    if student.get("tutor_id"):
        t = get("SELECT * FROM users WHERE id = ? AND role = 'tutor' AND active = 1", student["tutor_id"])
        if t:
            return [t]
    return all_("SELECT * FROM users WHERE role = 'tutor' AND active = 1 ORDER BY first_name")


# Every slot with its tutor's name and, when someone holds it, the live (not cancelled) booking and that student's name.
# Free slots come back with NULL booking columns because of the LEFT JOINs.
SLOT_SQL = """
    SELECT sl.*, t.first_name AS tutor_first, t.last_name AS tutor_last,
           b.id AS booking_id, b.student_id, b.topic, b.status AS booking_status, b.ticket_id, b.plan_id, b.created_at AS booked_at,
           u.first_name AS s_first, u.last_name AS s_last
    FROM office_slots sl JOIN users t ON t.id = sl.tutor_id
    LEFT JOIN bookings b ON b.slot_id = sl.id AND b.status != 'cancelled'
    LEFT JOIN users u ON u.id = b.student_id
"""


def slots(where: str, *params) -> list[dict]:
    """Slots matching a caller-supplied WHERE clause (on SLOT_SQL's aliases), earliest first."""
    return all_(f"{SLOT_SQL} WHERE {where} ORDER BY sl.starts_at", *params)


def booking(bid):
    """One booking joined with its slot, the student and the tutor, or None. Used by notices, permission checks and .ics."""
    return get("""SELECT b.*, sl.tutor_id, sl.starts_at, sl.ends_at, sl.location, sl.status AS slot_status,
                         u.first_name, u.last_name, u.email, u.tutor_id AS student_tutor,
                         t.first_name AS tutor_first, t.last_name AS tutor_last
                  FROM bookings b JOIN office_slots sl ON sl.id = b.slot_id
                  JOIN users u ON u.id = b.student_id JOIN users t ON t.id = sl.tutor_id WHERE b.id = ?""", bid)


def student_bookings(student_id) -> list[dict]:
    """All of a student's bookings (any status) with slot times and tutor name, newest slot first."""
    return all_("""SELECT b.*, sl.starts_at, sl.ends_at, sl.location, sl.tutor_id,
                          t.first_name AS tutor_first, t.last_name AS tutor_last
                   FROM bookings b JOIN office_slots sl ON sl.id = b.slot_id JOIN users t ON t.id = sl.tutor_id
                   WHERE b.student_id = ? ORDER BY sl.starts_at DESC""", student_id)


def no_shows(student_id) -> int:
    """How many bookings this student didn't turn up to."""
    return get("SELECT COUNT(*) AS n FROM bookings WHERE student_id = ? AND status = 'no_show'", student_id)["n"]


def summary_for(student_id, at=None) -> dict:
    """Office-hours summary for a student's pages: upcoming bookings, the last 8 others, and attended/no-show/cancel counts."""
    at = iso(at or utcnow())
    rows = student_bookings(student_id)
    return dict(
        # "Upcoming" means still booked and not yet finished; everything else counts as past.
        upcoming=sorted([b for b in rows if b["status"] == "booked" and b["ends_at"] > at], key=lambda b: b["starts_at"]),
        past=[b for b in rows if not (b["status"] == "booked" and b["ends_at"] > at)][:8],
        attended=sum(1 for b in rows if b["status"] == "attended"),
        no_shows=sum(1 for b in rows if b["status"] == "no_show"),
        cancelled=sum(1 for b in rows if b["status"] == "cancelled"),
    )


# ── Tutors: publishing slots ────────────────────────────────────────────────────────────

def create_slots(tutor_id, day, start, end, length, location, weeks, at=None):
    """Split day start–end (EAT) into slots of `length` minutes, repeated weekly. Skips past and overlapping slots.
    Returns (created, skipped) or raises ValueError with a message for the tutor."""
    at = at or utcnow()
    first = parse(from_local_input(f"{day}T{start}") or "") if day and start else None
    last = parse(from_local_input(f"{day}T{end}") or "") if day and end else None
    if not first or not last:
        raise ValueError("Choose a date, a start time and an end time.")
    if last <= first:
        raise ValueError("The end time must be after the start time.")
    if length not in LENGTHS:
        raise ValueError("Choose a slot length.")
    if not 1 <= weeks <= 8:
        raise ValueError("Repeat for between 1 and 8 weeks.")
    step = timedelta(minutes=length)
    per_day = int((last - first) / step)
    if per_day < 1:
        raise ValueError(f"There isn’t room for a {length}-minute slot between those times.")
    if per_day * weeks > MAX_SLOTS_PER_ADD:
        raise ValueError(f"That would create {per_day * weeks} slots. Add at most {MAX_SLOTS_PER_ADD} at a time.")
    if location and location.lower().startswith(("javascript:", "data:")):
        raise ValueError("Use a meeting link starting with https:// or a room name.")
    created = skipped = 0
    # All slots go in one transaction. Week w, slot i starts at first + w weeks + i lengths.
    with tx():
        for w in range(weeks):
            for i in range(per_day):
                s = first + timedelta(weeks=w) + i * step
                e = s + step
                # Skip slots in the past, and any that overlap one of this tutor's open slots (intervals overlap
                # when the existing one starts before this one ends and ends after this one starts).
                if s <= at or get("""SELECT 1 FROM office_slots WHERE tutor_id = ? AND status = 'open'
                                      AND starts_at < ? AND ends_at > ?""", tutor_id, iso(e), iso(s)):
                    skipped += 1
                    continue
                run("INSERT INTO office_slots (tutor_id, starts_at, ends_at, location, created_at) VALUES (?, ?, ?, ?, ?)",
                    tutor_id, iso(s), iso(e), location, iso(at))
                created += 1
    return created, skipped


def cancel_slot(slot, actor, reason, at=None):
    """A tutor can't make it: cancel the slot, and any booking on it (the student is told why)."""
    at = at or utcnow()
    live = get("SELECT * FROM bookings WHERE slot_id = ? AND status = 'booked'", slot["id"])
    if live and not reason:
        raise ValueError("Someone has booked this slot. Give them a reason so they know what happens next.")
    with tx():
        run("UPDATE office_slots SET status = 'cancelled', cancel_reason = ? WHERE id = ?", reason or None, slot["id"])
        if live:
            _cancel(live["id"], actor, reason, at)
    if live:
        b = booking(live["id"])
        msg.office_hours_cancelled(b, b["student_id"], actor, reason, late=False)
    return bool(live)


# ── Students: booking and cancelling ────────────────────────────────────────────────────

def book(student, slot_id, topic, ticket_id=None, plan_id=None, at=None):
    """A student books an open slot with their topic, optionally linking one of their tickets or catch-up plans.
    Inserts a bookings row and sends the booking notice (messages.office_hours_booked).
    Returns the booking id, or raises ValueError with a message for the student."""
    at = at or utcnow()
    topic = (topic or "").strip()[:500]
    slot = get("SELECT * FROM office_slots WHERE id = ?", slot_id) if slot_id else None
    if not slot or slot["status"] != "open":
        raise ValueError("That slot isn’t available any more. Choose another one.")
    if slot["tutor_id"] not in {t["id"] for t in tutors_for(student)}:
        raise ValueError("You can book office hours with your own tutor.")
    if parse(slot["starts_at"]) - at < BOOK_CUTOFF:
        raise ValueError("Bookings close an hour before the slot starts. Choose a later slot.")
    if not topic:
        raise ValueError("Tell your tutor what you’d like to go through, so they can prepare.")
    upcoming = get("""SELECT COUNT(*) AS n FROM bookings b JOIN office_slots sl ON sl.id = b.slot_id
                      WHERE b.student_id = ? AND b.status = 'booked' AND sl.ends_at > ?""", student["id"], iso(at))["n"]
    if upcoming >= MAX_UPCOMING:
        raise ValueError(f"You already have {MAX_UPCOMING} upcoming bookings. Cancel one or wait until it’s done.")
    # Linked ticket/plan ids come from the form, so silently drop any that don't belong to this student.
    if ticket_id and not get("SELECT 1 FROM tickets WHERE id = ? AND student_id = ?", ticket_id, student["id"]):
        ticket_id = None
    if plan_id and not get("SELECT 1 FROM catchup_plans WHERE id = ? AND student_id = ?", plan_id, student["id"]):
        plan_id = None
    # The unique index on live bookings per slot stops two students taking the same slot at once.
    try:
        bid = run("""INSERT INTO bookings (slot_id, student_id, topic, ticket_id, plan_id, created_at)
                     VALUES (?, ?, ?, ?, ?, ?)""", slot["id"], student["id"], topic, ticket_id, plan_id, iso(at)).lastrowid
    except sqlite3.IntegrityError:
        raise ValueError("Someone booked that slot a moment ago. Choose another one.") from None
    b = booking(bid)
    msg.office_hours_booked(b)
    return bid


def _cancel(bid, actor, reason, at):
    """Mark a booking cancelled (only if still booked) and close its "did they come?" follow-up, if one exists.
    Callers handle notices."""
    run("""UPDATE bookings SET status = 'cancelled', cancelled_at = ?, cancelled_by = ?, cancel_reason = ?
           WHERE id = ? AND status = 'booked'""", iso(at), actor["id"], reason or None, bid)
    run("UPDATE followups SET status = 'done', done_at = ?, done_note = 'Booking cancelled' WHERE status = 'open' AND rule_key = ?",
        iso(at), f"oh-mark:{bid}")


def cancel_booking(b, actor, reason=None, at=None):
    """Student or staff cancels one booking. The slot opens up again for someone else."""
    at = at or utcnow()
    if b["status"] != "booked":
        raise ValueError("That booking is no longer active.")
    if parse(b["starts_at"]) <= at:
        raise ValueError("This slot has already started. Tell your tutor directly.")
    by_student = actor["id"] == b["student_id"]
    if not by_student and not reason:
        raise ValueError("Give the student a reason so they know what happens next.")
    # Only a student cancelling close to the start counts as "late"; staff always have to give a reason instead.
    late = by_student and parse(b["starts_at"]) - at < LATE_CANCEL
    _cancel(b["id"], actor, reason, at)
    # Tell the other side: the tutor if the student cancelled, otherwise the student.
    msg.office_hours_cancelled(b, b["tutor_id"] if by_student else b["student_id"], actor, reason, late=late)
    return late


# ── After the slot: attended or no-show ─────────────────────────────────────────────────

def mark(b, actor, status, note=None, at=None):
    """Staff record whether the student came ("attended" or "no_show"), with an optional note, once the slot has started.
    Can be re-marked. Closes the booking's oh-mark follow-up; a new no-show sends the student a notice."""
    at = at or utcnow()
    if status not in ("attended", "no_show"):
        raise ValueError("Choose attended or didn’t come.")
    if b["status"] not in ("booked", "attended", "no_show"):
        raise ValueError("That booking was cancelled.")
    if parse(b["starts_at"]) > at:
        raise ValueError("You can mark this once the slot has started.")
    was = b["status"]
    run("UPDATE bookings SET status = ?, marked_at = ?, marked_by = ?, outcome_note = ? WHERE id = ?",
        status, iso(at), actor["id"], (note or "").strip()[:1000] or None, b["id"])
    run("UPDATE followups SET status = 'done', done_at = ?, done_note = ? WHERE status = 'open' AND rule_key = ?",
        iso(at), f"Marked {status.replace('_', '-')} by {actor['first_name']}", f"oh-mark:{b['id']}")
    if status == "no_show" and was != "no_show":
        msg.office_hours_no_show(b)


# ── Rules: reminders and "did they come?" follow-ups ────────────────────────────────────

def run_office_hours_rules(at, create_followup) -> dict:
    """Office-hours part of the early-warning run (called from rules.py with its `create_followup` helper).
    Sends reminders for bookings starting within REMIND_BEFORE, and asks the tutor to mark bookings that ended over
    an hour ago. Returns counts for the rules summary. Both steps are safe to repeat: the reminder notice and the
    rule_key ("oh-mark:<booking id>") stop duplicates."""
    out = dict(officeHourReminders=0, officeHourToMark=0)
    rows = all_("""SELECT b.id FROM bookings b JOIN office_slots sl ON sl.id = b.slot_id
                   WHERE b.status = 'booked' AND sl.starts_at > ? AND sl.starts_at <= ?""",
                iso(at), iso(at + REMIND_BEFORE))
    for r in rows:
        b = booking(r["id"])
        # Booked inside the reminder window: the confirmation was the reminder.
        # msg.office_hours_reminder returns falsy if this reminder was already sent.
        if parse(b["created_at"]) <= parse(b["starts_at"]) - REMIND_BEFORE and msg.office_hours_reminder(b):
            out["officeHourReminders"] += 1
    for r in all_("""SELECT b.id FROM bookings b JOIN office_slots sl ON sl.id = b.slot_id
                     WHERE b.status = 'booked' AND sl.ends_at <= ?""", iso(at - HOUR)):
        b = booking(r["id"])
        if create_followup("office_hours", b["tutor_id"],
                           f"Mark whether {name(b)} came to office hours on {fmt(b['starts_at'])}.",
                           add_working_days(b["ends_at"], 1), student_id=b["student_id"], rule_key=f"oh-mark:{b['id']}", at=at):
            out["officeHourToMark"] += 1
    return out


# ── Calendar file ───────────────────────────────────────────────────────────────────────

def _ics_text(value: str) -> str:
    """Escape text for an iCalendar (RFC 5545) property value: backslash, semicolon, comma and newlines."""
    return (value or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def ics(b, portal_url: str) -> str:
    """An .ics calendar file (one event) for a booking row from `booking()`, so it can be added to any calendar app."""
    def stamp(v):
        """ISO time -> iCalendar UTC timestamp (YYYYMMDDTHHMMSSZ)."""
        return parse(v).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//LuxDevHQ//Progress & Support//EN", "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:booking-{b['id']}@luxdevhq-portal",
        f"DTSTAMP:{stamp(b['created_at'])}",
        f"DTSTART:{stamp(b['starts_at'])}",
        f"DTEND:{stamp(b['ends_at'])}",
        f"SUMMARY:{_ics_text('Office hours: ' + b['tutor_first'] + ' and ' + b['first_name'])}",
        f"DESCRIPTION:{_ics_text(b['topic'] + chr(10) + chr(10) + portal_url + '/office-hours')}",
    ]
    if b["location"]:
        lines.append(f"LOCATION:{_ics_text(b['location'])}")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    # iCalendar requires CRLF line endings.
    return "\r\n".join(lines) + "\r\n"


def day_label(value) -> str:
    """A stored UTC time as an EAT day heading, e.g. "Monday 3 March", for grouping slots by day."""
    d = parse(value).astimezone(EAT)
    return f"{d:%A} {d.day} {d:%B}"
