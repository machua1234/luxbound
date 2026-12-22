"""Weekly check-ins (a 30-second pulse from each student) and ratings for help on resolved tickets.

Low confidence, a request to be contacted, two silent weeks in a row, or a poor rating for ticket help
each create one follow-up for a named person, like the other early-warning signals.

- Students fill in the check-in at /checkin (views/checkins.py) and that calls `record`. A resolved ticket's page lets
  them rate the help, which calls `rate_ticket` (views/support.py).
- Staff pages read `history` (a student's page) and `latest_by_student` (the student list).
- `run_checkin_rules` is called by the rules engine (rules.py): from Thursday 16:00 EAT it nudges students who haven't
  checked in, and flags students who ignored the nudge two weeks running.
- Check-ins are stored one per student per week, keyed by the week's Monday (YYYY-MM-DD in EAT); a second check-in in
  the same week replaces the first. Set WEEKLY_CHECKINS=off to stop the reminders and silent-week flags.
- Rule keys ("pulse:<student>:<week>", "silent:<student>:<week>", "rating:<ticket>") make each follow-up one-off.
"""
import os
from datetime import datetime, timedelta

from . import messages as msg
from .cohorts import ARCHIVED
from .db import all_, get, leads_for, run
from .timeutil import EAT, add_working_days, iso, utcnow

CONFIDENCE = {1: "Lost", 2: "Struggling", 3: "Getting there", 4: "Confident", 5: "Very confident"}
HOURS = ["Under 3 hours", "3–6 hours", "6–10 hours", "Over 10 hours"]
LOW = 2                  # confidence at or below this is flagged to the tutor
ASK_WEEKDAY, ASK_HOUR = 3, 16   # Thursday 16:00 EAT: remind anyone who hasn't checked in yet
LOW_RATING = 2           # a ticket rating at or below this is flagged to the cohort lead


def enabled() -> bool:
    """Whether the weekly check-in reminders and silent-week rule run (env WEEKLY_CHECKINS, on by default)."""
    return os.environ.get("WEEKLY_CHECKINS", "on").strip().lower() not in ("off", "0", "false", "no")


def week_of(at: datetime) -> str:
    """The Monday (EAT) of the week containing `at`, as YYYY-MM-DD. This is the `week` key stored on check-ins."""
    local = at.astimezone(EAT)
    return (local - timedelta(days=local.weekday())).strftime("%Y-%m-%d")


def week_label(week: str) -> str:
    """A week key as a heading, e.g. "Week of 3 Mar"."""
    d = datetime.strptime(week, "%Y-%m-%d")
    return f"Week of {d.day} {d:%b}"


def this_week(student_id, at=None):
    """This student's check-in for the current week, or None if they haven't done it yet."""
    return get("SELECT * FROM checkins WHERE student_id = ? AND week = ?", student_id, week_of(at or utcnow()))


def history(student_id, limit=8):
    """A student's latest check-ins, newest first, each with a week label and the confidence word added."""
    rows = all_("SELECT * FROM checkins WHERE student_id = ? ORDER BY week DESC LIMIT ?", student_id, limit)
    for r in rows:
        r["label"] = week_label(r["week"])
        r["word"] = CONFIDENCE[r["confidence"]]
    return rows


def latest_by_student() -> dict:
    """Each student's most recent check-in from this week or last week."""
    since = week_of(utcnow() - timedelta(days=7))
    out = {}
    # Oldest first, so a later week overwrites an earlier one and each student ends up with their newest.
    for r in all_("SELECT * FROM checkins WHERE week >= ? ORDER BY week", since):
        out[r["student_id"]] = r
    return out


def _owner(student):
    """Who should follow up on a student: their tutor, or the cohort's first lead if they have no tutor."""
    leads = leads_for(student["cohort_id"])
    return student["tutor_id"] or (leads[0]["id"] if leads else None)


def _name(u):
    """Full name from a user row."""
    return f"{u['first_name']} {u['last_name']}".strip()


def record(student, confidence, hours=None, blockers="", wants_contact=False, at=None, create_followup=None):
    """Save (or update) this week's check-in. Returns True when it was flagged to the tutor.
    Called when a student submits /checkin. Always closes any open "silent" follow-up for them. Low confidence or a
    request for contact creates a "checkin_low" follow-up for their tutor (once per week) and sends a staff alert."""
    # Imported inside the function because rules.py also imports this module, which would make an import cycle.
    from .rules import close_followups, create_followup as cf
    create_followup = create_followup or cf
    at = at or utcnow()
    if confidence not in CONFIDENCE:
        raise ValueError("Choose how confident you feel this week.")
    hours = hours if hours in HOURS else None
    blockers = (blockers or "").strip()[:1000]
    week = week_of(at)
    # Upsert: one row per student per week, so checking in again the same week overwrites the earlier answers.
    run("""INSERT INTO checkins (student_id, week, confidence, hours, blockers, wants_contact, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (student_id, week) DO UPDATE SET confidence = excluded.confidence, hours = excluded.hours,
             blockers = excluded.blockers, wants_contact = excluded.wants_contact, created_at = excluded.created_at""",
        student["id"], week, confidence, hours, blockers or None, 1 if wants_contact else 0, iso(at))
    close_followups("kind = 'checkin_silent' AND student_id = ?", [student["id"]], "Student checked in")
    if confidence > LOW and not wants_contact:
        return False
    owner = _owner(student)
    if not owner:
        return False
    why = (f"rated their confidence {confidence}/5 ({CONFIDENCE[confidence].lower()})" if confidence <= LOW
           else "asked you to get in touch")
    if confidence <= LOW and wants_contact:
        why += " and asked you to get in touch"
    said = f" They said: “{blockers[:200]}”" if blockers else ""
    fid = create_followup("checkin_low", owner, f"{_name(student)} {why} in this week’s check-in.{said} Reach out today.",
                          add_working_days(at, 1), student_id=student["id"], rule_key=f"pulse:{student['id']}:{week}", at=at)
    # create_followup returns None if this week's follow-up already exists, so the alert is only sent once.
    if fid:
        msg.staff_alert(owner, f"Check-in: {_name(student)} needs a hand",
                        f"{_name(student)} {why} this week.{said}", f"/students/{student['id']}",
                        dedupe_key=f"alert:pulse:{student['id']}:{week}")
    return True


def run_checkin_rules(at, create_followup) -> dict:
    """Check-in part of the early-warning run (called from rules.py). Skips archived cohorts.
    Sends the weekly nudge and creates "checkin_silent" follow-ups; returns counts for the rules summary."""
    out = dict(checkinAsks=0, checkinSilent=0)
    if not enabled():
        return out
    local = at.astimezone(EAT)
    week = week_of(at)
    students = all_(f"""SELECT * FROM users WHERE role = 'student' AND active = 1 AND cohort_id IS NOT NULL
                        AND cohort_id NOT IN {ARCHIVED}""")
    done = {r["student_id"] for r in all_("SELECT student_id FROM checkins WHERE week = ?", week)}

    # Thursday afternoon onwards: one nudge for anyone who hasn't checked in this week.
    if local.weekday() > ASK_WEEKDAY or (local.weekday() == ASK_WEEKDAY and local.hour >= ASK_HOUR):
        for s in students:
            if s["id"] not in done and msg.checkin_ask(s, week):
                out["checkinAsks"] += 1

    # Two weeks in a row asked and no answer: the tutor checks in personally.
    # "Asked" is read from the nudge notifications' dedupe keys (checkin-ask:<week>:<student id>) for those two weeks.
    # A student who has already checked in this week is not flagged.
    last, before = week_of(at - timedelta(days=7)), week_of(at - timedelta(days=14))
    asked = {r["user_id"] for r in all_("SELECT user_id FROM notifications WHERE dedupe_key LIKE ?", f"checkin-ask:{last}:%")}
    asked_before = {r["user_id"] for r in all_("SELECT user_id FROM notifications WHERE dedupe_key LIKE ?", f"checkin-ask:{before}:%")}
    answered = {r["student_id"] for r in all_("SELECT student_id FROM checkins WHERE week IN (?, ?)", last, before)}
    for s in students:
        if s["id"] in asked and s["id"] in asked_before and s["id"] not in answered and s["id"] not in done:
            owner = _owner(s)
            if owner and create_followup(
                    "checkin_silent", owner,
                    f"{_name(s)} hasn’t answered the weekly check-in for two weeks. A quick personal message often helps.",
                    add_working_days(at, 1), student_id=s["id"], rule_key=f"silent:{s['id']}:{last}", at=at):
                out["checkinSilent"] += 1
    return out


# ── Ratings for help on tickets ─────────────────────────────────────────────────────────

def rate_ticket(ticket, student, rating, comment="", at=None, create_followup=None):
    """A student rates the help on their ticket (1–5, with an optional comment). One rating per ticket: a second one
    raises ValueError. A rating of LOW_RATING or less creates a "ticket_feedback" follow-up for the cohort's lead and
    sends them a staff alert. Returns the rating."""
    from .rules import create_followup as cf
    create_followup = create_followup or cf
    at = at or utcnow()
    if rating not in range(1, 6):
        raise ValueError("Choose a rating from 1 to 5.")
    comment = (comment or "").strip()[:1000]
    # INSERT OR IGNORE plus rowcount: nothing is inserted if this ticket already has a rating.
    cur = run("""INSERT OR IGNORE INTO ticket_feedback (ticket_id, student_id, rating, comment, created_at)
                 VALUES (?, ?, ?, ?, ?)""", ticket["id"], student["id"], rating, comment or None, iso(at))
    if not cur.rowcount:
        raise ValueError("You’ve already rated the help on this ticket. Thank you.")
    if rating <= LOW_RATING:
        leads = leads_for(ticket["cohort_id"])
        if leads:
            said = f": “{comment[:200]}”" if comment else "."
            key = f"rating:{ticket['id']}"
            if create_followup("ticket_feedback", leads[0]["id"],
                               f"{_name(student)} rated the help on ticket #{ticket['id']} ({ticket['skill']}) {rating}/5{said} "
                               "Read the thread and follow up with the student and the tutor.",
                               add_working_days(at, 2), student_id=student["id"], ticket_id=ticket["id"], rule_key=key, at=at):
                msg.staff_alert(leads[0]["id"], f"Low rating on ticket #{ticket['id']}",
                                f"{_name(student)} rated the help {rating}/5{said}", f"/support/{ticket['id']}",
                                dedupe_key=f"alert:{key}")
    return rating
