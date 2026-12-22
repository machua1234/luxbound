"""Wording for every student- and staff-facing notice, in one place so it can be reviewed.

Each function builds the title, body and (optionally) a custom email for one kind of notice and hands it to
`notify.notify()`, which stores the in-portal notification and emails it when the person's email preferences allow.
Callers are the rules engine (`rules.py`), the office-hours and check-in modules, accounts and the views.

Dedupe keys: most notices pass a `dedupe_key` (e.g. "overdue:<submission id>:<due date>"). `notify()` inserts with
INSERT OR IGNORE on that unique key, so calling the same function twice sends only once and returns None the second
time. Putting the due date in the key means a new deadline gets a new notice.
"""
from .notify import notify
from .status import deliverables_phrase, split_items
from .timeutil import fmt, fmt_date, fmt_time


def _record(sub_id):
    """Link to the student's assignment record page, which every submission notice points to."""
    return f"/progress/{sub_id}"


def reminder_24h(r, due):
    """Remind the student that a required item is due within 24 hours.
    `r` is a submission row joined with its assignment and student. Returns the notification id, or None if already sent."""
    what = deliverables_phrase(r["deliverables"])
    return notify(
        r["student_id"], "reminder_24h", dedupe_key=f"remind24:{r['id']}:{due}", link=_record(r["id"]),
        title=f"{r['title']} is due in less than 24 hours",
        body=f"Your {r['title']} is due {fmt(due)}. Our records show your {what} is still outstanding. "
             "Submit it in Squad’s Project Lab before the deadline.",
        email_subject=f"Reminder: {r['title']} is due {fmt_date(due)}",
        email_body=f"Hi {r['first_name']},\n\nYour {r['title']} is due on {fmt_date(due)} at {fmt_time(due)}. "
                   f"Our records show that your {what} is still outstanding.\n\n"
                   "Please submit it in Squad’s Project Lab before the deadline. If a technical issue is blocking "
                   "you, select Report a blocker in the portal so your tutor can help.",
    )


def overdue_notice(r, due):
    """Tell the student a confirmed-outstanding item is overdue, with how to submit, confirm or report a blocker.
    Returns the notification id, or None if this deadline's notice was already sent."""
    what = deliverables_phrase(r["deliverables"])
    return notify(
        r["student_id"], "overdue", dedupe_key=f"overdue:{r['id']}:{due}", link=_record(r["id"]),
        title=f"Your {r['title']} is overdue",
        body=f"It was due {fmt(due)} and your {what} is still outstanding. Submit in Squad’s Project Lab. "
             "Already submitted? Select “I already submitted”. Blocked? Select “Report a blocker”.",
        email_subject=f"Your {r['title']} is overdue",
        email_body=f"Hi {r['first_name']}, your {r['title']} was due on {fmt_date(due)} at {fmt_time(due)}. "
                   f"Our records show that your {what} is still outstanding.\n\n"
                   f"Please submit your {what} in Squad’s Project Lab. If you’ve already submitted it, select "
                   "I already submitted in the portal so your tutor can check. If a technical issue is blocking "
                   "you, select Report a blocker so your tutor can follow up.",
    )


def confirm_submission_notice(r, due):
    """Deadline passed but nobody has checked Squad yet: ask the student to confirm, without calling it overdue.
    Returns the notification id, or None if already sent for this deadline."""
    return notify(
        r["student_id"], "confirm_submission", dedupe_key=f"confirm:{r['id']}:{due}", link=_record(r["id"]),
        title=f"Did you submit your {r['title']}?",
        body=f"The deadline ({fmt(due)}) has passed and your tutor hasn’t checked Squad yet. If you submitted, "
             "select “I already submitted”. If not, submit in Squad’s Project Lab now, or report a blocker.",
        email_subject=f"Please confirm your {r['title']} submission",
        email_body=f"Hi {r['first_name']},\n\nYour {r['title']} was due on {fmt_date(due)} at {fmt_time(due)}. "
                   "Your tutor hasn’t confirmed your submission in Squad yet, so we haven’t marked anything as "
                   "overdue.\n\nIf you’ve submitted, select I already submitted in the portal so your tutor can "
                   "check. If you haven’t, please submit in Squad’s Project Lab now. If a technical issue is "
                   "blocking you, select Report a blocker.",
    )


def revision_requested(r, items, resub_due, tutor_name):
    """Tell the student what is still missing and the resubmission deadline. `items` is a ';'/newline list.
    Returns the notification id, or None if already sent for this resubmission date."""
    bullets = "\n".join(f"  • {i}" for i in split_items(items))
    return notify(
        r["student_id"], "revision", dedupe_key=f"revision:{r['id']}:{resub_due}", link=_record(r["id"]),
        title=f"Revision requested: {r['title']}",
        body=f"{tutor_name} reviewed your {r['title']}. Still missing: {items}. Resubmit in Squad by {fmt(resub_due)}.",
        email_subject=f"Revision requested for your {r['title']}",
        email_body=f"Hi {r['first_name']},\n\n{tutor_name} reviewed your {r['title']} and needs a few things "
                   f"before it can be approved.\n\nStill missing:\n{bullets}\n\nPlease resubmit in Squad’s Project "
                   f"Lab by {fmt_date(resub_due)} at {fmt_time(resub_due)}. If something is blocking you, select "
                   "Report a blocker in the portal.",
    )


def extension_granted(r, new_due, note):
    """Tell the student their new deadline after a tutor approves an extension."""
    return notify(
        r["student_id"], "extension", dedupe_key=f"extension:{r['id']}:{new_due}", link=_record(r["id"]),
        title=f"Extension approved: {r['title']}",
        body=f"Your new deadline is {fmt(new_due)}." + (f" Note from your tutor: {note}" if note else ""),
    )


def catch_up_proposed(plan, student, tutor, items):
    """Send the student a tutor's proposed catch-up plan, written in the tutor's voice.
    `items` are the assignments with new deadlines ({'title', 'due'}). Returns the notification id or None."""
    deadlines = ""
    if items:
        deadlines = "\nNew deadlines:\n" + "\n".join(f"  • {i['title']} — {fmt(i['due'])}" for i in items) + "\n"
    return notify(
        student["id"], "plan_proposed", dedupe_key=f"plan:{plan['id']}", link=f"/plans/{plan['id']}",
        title=f"{tutor['first_name']} has proposed a catch-up plan",
        body=f"{plan['plan']}\n\nCheck-in: {fmt(plan['check_in_at'])}.",
        email_subject=f"A catch-up plan from {tutor['first_name']} {tutor['last_name']}".strip(),
        email_body=f"Hi {student['first_name']},\n\nI noticed you’ve fallen behind on some required work, and "
                   f"I’d like to help you get back on track. Here’s what I propose:\n\n{plan['plan']}\n{deadlines}\n"
                   f"Let’s check in on {fmt_date(plan['check_in_at'])} at {fmt_time(plan['check_in_at'])}. Please "
                   "open the plan in the portal and select Agree, or reply on a support ticket if something needs "
                   f"to change.\n\n{tutor['first_name']}",
    )


def fix_shared(ticket, issue, student):
    """Send a student the fix a tutor shared for a recurring issue their ticket is linked to (once per ticket)."""
    return notify(
        student["id"], "issue_fix", dedupe_key=f"fix:{issue['id']}:{ticket['id']}", link=f"/support/{ticket['id']}",
        title=f"A fix for your {issue['skill']} issue",
        body=f"Several students reported the same problem, and your tutor has shared a fix:\n\n{issue['fix_text']}"
             "\n\nCan you continue now? Open your ticket and let us know.",
    )


def ticket_reply(ticket, author, recipient_id):
    """Notify the other side of a ticket about a new reply. No dedupe key, so every reply notifies."""
    return notify(
        recipient_id, "ticket_reply", link=f"/support/{ticket['id']}",
        title=f"New reply on your {ticket['skill']} ticket",
        body=f"{author['first_name']} replied to ticket #{ticket['id']}.",
    )


def staff_alert(user_id, title, body, link, dedupe_key=None):
    """Generic alert to a tutor or lead (used by the rules engine and reassignments). Returns the id or None."""
    return notify(user_id, "staff_alert", title=title, body=body, link=link, dedupe_key=dedupe_key)


def missed_classes(student, sessions, key):
    """Private, supportive check-in after missing live classes in a row (recordings stay in Squad)."""
    n = len(sessions)
    names = ", ".join(s["title"] for s in sessions)
    return notify(
        student["id"], "attendance", dedupe_key=f"missed:{key}", link="/progress",
        title=f"We missed you in the last {n} live classes",
        body=f"You weren’t marked present in {names}. Catch up with the recordings in Squad, and if something is "
             "getting in the way, a technical problem or anything else, tell your tutor or report a blocker in the portal.",
        email_subject=f"We missed you in the last {n} live classes",
        email_body=f"Hi {student['first_name']},\n\nOur records show you weren’t in the last {n} live classes "
                   f"({names}).\n\nThe recordings are in Squad. If something is getting in the way, a technical problem "
                   "or anything else, reply to your tutor or select Report a blocker in the portal so we can help.\n\n"
                   "If you were there and this is wrong, let your tutor know and they’ll correct it.",
    )


# ── Office hours ────────────────────────────────────────────────────────────────────────

def _where(b):
    """" Join here: <link>." for a booking with a location, else an empty string."""
    return f" Join here: {b['location']}." if b.get("location") else ""


def office_hours_booked(b):
    """Confirm a booking to the student and tell the tutor. `b` is a booking row joined with slot, student and tutor names."""
    when = fmt(b["starts_at"])
    notify(b["student_id"], "office_hours", dedupe_key=f"oh-booked:{b['id']}", link="/office-hours",
           title=f"Office hours booked with {b['tutor_first']}: {when}",
           body=f"You’re booked with {b['tutor_first']} on {when} to go through: {b['topic']}.{_where(b)} "
                "Can’t make it? Cancel in the portal so someone else can have the slot.",
           email_subject=f"Office hours booked: {fmt_date(b['starts_at'])} at {fmt_time(b['starts_at'])}")
    notify(b["tutor_id"], "office_hours", dedupe_key=f"oh-new:{b['id']}", link="/office-hours",
           title=f"Office hours booked: {b['first_name']} {b['last_name']}, {when}",
           body=f"{b['first_name']} wants to go through: {b['topic']}")


def office_hours_reminder(b):
    """Remind the student before their office-hours slot. Returns the id, or None if already reminded."""
    return notify(b["student_id"], "office_hours", dedupe_key=f"oh-remind:{b['id']}", link="/office-hours",
                  title=f"Office hours with {b['tutor_first']} at {fmt_time(b['starts_at'])}",
                  body=f"Your office hours slot with {b['tutor_first']} starts {fmt(b['starts_at'])}.{_where(b)} "
                       "If you can’t make it, cancel in the portal and book another time.")


def office_hours_cancelled(b, recipient_id, actor, reason, late=False):
    """Tell one side of a booking that it was cancelled. The student gets the reason and a nudge to rebook;
    the tutor gets a note that the slot is open again (marked "Late cancellation" when `late`)."""
    when = fmt(b["starts_at"])
    if recipient_id == b["student_id"]:
        notify(recipient_id, "office_hours", dedupe_key=f"oh-cancel:{b['id']}:{recipient_id}", link="/office-hours",
               title=f"Your office hours on {when} were cancelled",
               body=f"{actor['first_name']} cancelled your slot on {when}."
                    f"{' Reason: ' + reason if reason else ''} Book another time in the portal.")
    else:
        notify(recipient_id, "office_hours", dedupe_key=f"oh-cancel:{b['id']}:{recipient_id}", link="/office-hours",
               title=f"{'Late cancellation' if late else 'Cancelled'}: {b['first_name']} {b['last_name']}, {when}",
               body=f"{b['first_name']} cancelled their office hours slot on {when}. The slot is open again.")


def office_hours_no_show(b):
    """Gentle note to a student marked as a no-show, asking them to cancel in future so the slot can be reused."""
    return notify(b["student_id"], "office_hours", dedupe_key=f"oh-noshow:{b['id']}", link="/office-hours",
                  title="We missed you at office hours",
                  body=f"{b['tutor_first']} was ready for your slot on {fmt(b['starts_at'])} but you weren’t there. "
                       "Book another time when you can, and cancel in the portal if plans change, so the slot can go to someone else.")


# ── Weekly check-in ─────────────────────────────────────────────────────────────────────

def checkin_ask(student, week):
    """Ask a student who hasn't done this week's check-in to do it. Deduped per student per week."""
    return notify(student["id"], "checkin", dedupe_key=f"checkin-ask:{week}:{student['id']}", link="/checkin",
                  title="How’s your week going? 30-second check-in",
                  body="Tell your tutor how confident you feel this week and whether anything is getting in the way. "
                       "It’s private to you and your tutor.",
                  email_subject="How’s your week going?",
                  email_body=f"Hi {student['first_name']},\n\nYou haven’t done this week’s check-in yet. It takes 30 seconds: "
                             "how confident you feel, roughly how much time you had, and anything getting in the way.\n\n"
                             "Only you and your tutor see it.")
