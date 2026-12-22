"""Weekly summary for tutors and the cohort lead, sent on Monday from 08:00 EAT (once per week)."""
import os
from datetime import datetime, timedelta

from .cohorts import ARCHIVED
from .db import all_
from .notify import notify
from .status import SUBMITTED, derive, effective_due
from .timeutil import EAT, fmt, iso, parse, utcnow

SEND_HOUR = 8


def enabled() -> bool:
    return os.environ.get("WEEKLY_DIGEST", "on").strip().lower() not in ("off", "0", "false", "no")


def due_now(at: datetime) -> bool:
    local = at.astimezone(EAT)
    return local.weekday() == 0 and local.hour >= SEND_HOUR


def _submissions(tutor_id=None):
    return all_(f"""
        SELECT s.*, a.title, a.kind, a.due_at, u.first_name, u.last_name, u.tutor_id, u.created_at AS joined_at
        FROM submissions s JOIN assignments a ON a.id = s.assignment_id JOIN users u ON u.id = s.student_id
        WHERE a.required = 1 AND u.role = 'student' AND u.active = 1 AND a.cohort_id NOT IN {ARCHIVED}
        {'AND u.tutor_id = ?' if tutor_id else ''}""",
                *([tutor_id] if tutor_id else []))


def _name(r):
    return f"{r['first_name']} {r['last_name']}".strip()


def _lines(title, items, limit=6):
    if not items:
        return []
    out = [f"{title} ({len(items)}):"] + [f"  • {i}" for i in items[:limit]]
    if len(items) > limit:
        out.append(f"  • …and {len(items) - limit} more")
    return out + [""]


def tutor_summary(tutor, at):
    subs = _submissions(tutor["id"])
    if not subs:
        return None
    for s in subs:
        s["d"] = derive(s, at)
    week = at + timedelta(days=7)
    overdue = [f"{_name(s)} — {s['title']}" for s in subs if s["d"]["overdue"]]
    verify = [f"{_name(s)} — {s['title']}" for s in subs
              if s["status"] == "student_claimed" or (s["d"]["needs_confirm"] and effective_due(s) >= s["joined_at"])]
    review = [f"{_name(s)} — {s['title']}" for s in subs if s["status"] == "awaiting_review"]
    upcoming = sorted({(effective_due(s), s["title"]) for s in subs
                       if s["status"] not in SUBMITTED and at < parse(effective_due(s)) <= week})
    tickets = all_("""SELECT t.*, u.first_name, u.last_name FROM tickets t JOIN users u ON u.id = t.student_id
                      WHERE t.status = 'awaiting_tutor' AND (t.assignee_id = ? OR u.tutor_id = ?)
                      ORDER BY t.awaiting_since""", tutor["id"], tutor["id"])
    followups = all_("SELECT * FROM followups WHERE status = 'open' AND owner_id = ? ORDER BY due_at", tutor["id"])
    late = [f for f in followups if parse(f["due_at"]) < at]
    head = (f"{len(overdue)} overdue, {len(verify)} to verify, {len(review)} awaiting review, "
            f"{len(tickets)} ticket{'s' if len(tickets) != 1 else ''} waiting for you, "
            f"{len(followups)} open follow-up{'s' if len(followups) != 1 else ''} ({len(late)} late).")
    body = [head, ""]
    body += _lines("Overdue (confirmed)", overdue)
    body += _lines("Check in Squad and confirm", verify)
    body += _lines("Awaiting your review", review)
    body += _lines("Tickets waiting for a reply",
                   [f"{_name(t)} — {t['skill']}{' (flagged to lead)' if t['escalated_at'] else ''}" for t in tickets])
    body += _lines("Late follow-ups", [f"{f['next_action']} (was due {fmt(f['due_at'])})" for f in late])
    body += _lines("Deadlines this week", [f"{title} — {fmt(due)}" for due, title in upcoming])
    return head, "\n".join(body).rstrip()


def lead_summary(lead, at):
    subs = _submissions()
    for s in subs:
        s["d"] = derive(s, at)
    past = [s for s in subs if s["d"]["past"] or s["status"] in SUBMITTED]
    done = sum(1 for s in past if s["status"] in SUBMITTED)
    rate = f"{round(done / len(past) * 100)}%" if past else "—"
    overdue = [s for s in subs if s["d"]["overdue"]]
    unanswered = all_(f"SELECT * FROM tickets WHERE status = 'awaiting_tutor' AND COALESCE(cohort_id, 0) NOT IN {ARCHIVED}")
    flagged = [t for t in unanswered if t["escalated_at"]]
    issues = all_(f"""SELECT i.*, (SELECT COUNT(DISTINCT student_id) FROM tickets t WHERE t.issue_id = i.id) AS n
                     FROM issues i WHERE i.status != 'resolved' AND i.cohort_id NOT IN {ARCHIVED} ORDER BY n DESC""")
    late = all_("""SELECT f.*, u.first_name AS owner_first FROM followups f JOIN users u ON u.id = f.owner_id
                   WHERE f.status = 'open' AND f.due_at < ? ORDER BY f.due_at""", iso(at))
    head = (f"Completion {rate} ({done} of {len(past)} due items submitted), {len(overdue)} overdue, "
            f"{len(unanswered)} unanswered ticket{'s' if len(unanswered) != 1 else ''} ({len(flagged)} flagged), "
            f"{len(issues)} recurring issue{'s' if len(issues) != 1 else ''} open, {len(late)} late follow-up{'s' if len(late) != 1 else ''}.")
    students = {}
    for s in overdue:
        students.setdefault(_name(s), []).append(s["title"])
    body = [head, ""]
    body += _lines("Students with overdue work", [f"{n} — {', '.join(t)}" for n, t in
                                                  sorted(students.items(), key=lambda kv: -len(kv[1]))])
    body += _lines("Recurring issues", [f"{i['skill']}: {i['title']} — {i['n']} students, "
                                        f"{'fix shared' if i['status'] == 'fix_shared' else 'no fix yet'}" for i in issues])
    body += _lines("Late follow-ups", [f"{f['owner_first']}: {f['next_action']} (was due {fmt(f['due_at'])})" for f in late])
    return head, "\n".join(body).rstrip()


def send_weekly_digests(at: datetime | None = None, force: bool = False) -> int:
    """Send this week's summary to each active tutor and lead. Returns how many were sent."""
    at = at or utcnow()
    if not force and (not enabled() or not due_now(at)):
        return 0
    year, week, _ = at.astimezone(EAT).isocalendar()
    sent = 0
    for staff in all_("SELECT * FROM users WHERE role IN ('tutor','lead') AND active = 1 ORDER BY id"):
        made = lead_summary(staff, at) if staff["role"] == "lead" else tutor_summary(staff, at)
        if not made:
            continue
        head, body = made
        key = f"digest:{staff['id']}:{year}-W{week:02d}" + (f":{iso(at)}" if force else "")
        link = "/overview" if staff["role"] == "lead" else "/queue"
        nid = notify(staff["id"], "staff_digest", f"Your week {week} summary", body, link, dedupe_key=key,
                     email_subject=f"LuxDevHQ weekly summary — week {week}: {head.split(',')[0]}")
        sent += 1 if nid else 0
    return sent
