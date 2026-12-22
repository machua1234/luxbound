"""Early-warning rules: each signal triggers one specific follow-up.

Safe to run repeatedly: every notice and follow-up is keyed, so each fires once.

Where it fits: `run_rules()` is called by the background scheduler, by `python -m luxbound rules` (for an external
cron), at the end of the demo seed, and by tests. It reads submissions, tickets and attendance from the DB and writes:
- student notices (24h reminder, overdue notice, "please confirm") via `messages`,
- follow-ups for staff (rows in `followups`, deduplicated by a unique `rule_key`),
- staff alerts, recurring-issue rows, and a `rule_runs` log row with the summary counts.

Signals, in order: deadline notices → catch-up (2+ assignments or a project overdue) → ticket with no reply after one
working day → several students blocked on the same skill → missed live classes in a row → then the check-in,
office-hours and weekly-digest rules from their own modules. Archived cohorts are always skipped.
"""
import json
import os
from collections import Counter, defaultdict
from datetime import datetime

from . import messages as msg
from .cohorts import ARCHIVED
from .db import all_, get, leads_for, run
from .status import OWING, derive, effective_due
from .timeutil import HOUR, DAY, add_working_days, iso, parse, utcnow

RECURRING_WINDOW = 14 * DAY  # only tickets opened in the last two weeks count towards a "recurring issue"


def missed_in_a_row() -> int:
    """How many consecutive missed live classes trigger an attendance check-in (env MISSED_CLASSES_THRESHOLD, min 2)."""
    return max(2, int(os.environ.get("MISSED_CLASSES_THRESHOLD") or 2))


def attendance_streak(student_id, cohort_id, joined_at, at):
    """Recorded classes since the student joined, newest first, skipping excused ones.
    Returns (trailing run of absences, newest recorded row)."""
    # Only classes with an attendance record for this student, held between joining and `at`.
    # Excused absences are dropped entirely, so they neither break nor extend a run of absences.
    rows = all_("""SELECT cs.*, at.status FROM class_sessions cs
                   JOIN attendance at ON at.session_id = cs.id AND at.student_id = ?
                   WHERE cs.cohort_id = ? AND cs.held_at <= ? AND cs.held_at >= ? AND at.status != 'excused'
                   ORDER BY cs.held_at DESC""", student_id, cohort_id, iso(at), joined_at)
    # Walk back from the newest class and stop at the first one they attended (present or late).
    run_ = []
    for r in rows:
        if r["status"] != "absent":
            break
        run_.append(r)
    return run_, (rows[0] if rows else None)


def recurring_threshold() -> int:
    """How many different students must report the same skill before a recurring issue is opened (env, default 3)."""
    return int(os.environ.get("RECURRING_THRESHOLD") or 3)


def student_name(u) -> str:
    """Full name from a user-like row ("First Last")."""
    return f"{u['first_name']} {u['last_name']}".strip()


def create_followup(kind, owner_id, next_action, due_at, student_id=None, ticket_id=None, issue_id=None,
                    plan_id=None, rule_key=None, at: datetime | None = None):
    """Create a follow-up once per rule key. Returns the new id, or None if it already existed."""
    at = at or utcnow()
    due = due_at if isinstance(due_at, str) else iso(due_at)
    # rule_key is UNIQUE in the followups table, so INSERT OR IGNORE makes a repeat run a no-op (rowcount 0).
    cur = run(
        """INSERT OR IGNORE INTO followups (kind, owner_id, student_id, ticket_id, issue_id, plan_id, next_action, due_at, rule_key, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        kind, owner_id, student_id, ticket_id, issue_id, plan_id, next_action, due, rule_key, iso(at),
    )
    return cur.lastrowid if cur.rowcount else None


def close_followups(where: str, params, note: str):
    """Mark open follow-ups matching the SQL `where` fragment as done, with a note (e.g. "Attended Week 11 live class").
    `where` is trusted code from this module, never user input; its values go in `params`."""
    run(f"UPDATE followups SET status = 'done', done_at = ?, done_note = ? WHERE status = 'open' AND {where}",
        iso(utcnow()), note, *params)


def _submission_rows():
    """Every required submission of an active student in a non-archived cohort, joined with its assignment and student.
    `joined_at` is the student's account creation time, used to skip deadlines from before they joined."""
    return all_(f"""
        SELECT s.*, a.title, a.week, a.kind, a.skill, a.due_at, a.squad_url, a.deliverables, a.cohort_id,
               u.first_name, u.last_name, u.email, u.tutor_id, u.created_at AS joined_at
        FROM submissions s
        JOIN assignments a ON a.id = s.assignment_id
        JOIN users u ON u.id = s.student_id
        WHERE a.required = 1 AND u.role = 'student' AND u.active = 1 AND a.cohort_id NOT IN {ARCHIVED}""")


def run_rules(at: datetime | None = None) -> dict:
    """Run every early-warning rule as of `at` (default now) and return counts of what fired this run.
    Side effects: notices/emails, follow-ups, staff alerts, issue rows, ticket updates and a `rule_runs` log row.
    Counts only include things that are new, so a second run straight after the first reports mostly zeros."""
    at = at or utcnow()
    summary = dict(reminders=0, overdueNotices=0, confirmRequests=0, catchUpFlags=0, ticketFlags=0,
                   recurringIssues=0, attachedToIssues=0, attendanceFlags=0)
    rows = _submission_rows()

    # ── Student notices: 24h reminder, overdue notice, or "please confirm" ──────────────
    for r in rows:
        due = effective_due(r)
        # Students who join mid-cohort aren't chased for deadlines that passed before they joined
        # (unless a tutor has since set a new deadline or confirmed the status).
        if due < r["joined_at"] and r["status"] == "not_checked":
            continue
        left = parse(due) - at
        # The message helpers return None when their dedupe key (which includes the due date) was already used,
        # so each notice is counted once; a new deadline (extension/resubmission) gets a fresh notice.
        if r["status"] in OWING and left.total_seconds() > 0 and left <= 24 * HOUR:
            if msg.reminder_24h(r, due):
                summary["reminders"] += 1
        if left.total_seconds() <= 0:
            if r["status"] == "outstanding":
                # Confirmed by a tutor (or a reliable Squad export) → overdue notice.
                if msg.overdue_notice(r, due):
                    summary["overdueNotices"] += 1
            elif r["status"] in ("not_checked", "revision_requested"):
                # Not checked → ask the student to confirm instead of marking overdue.
                if msg.confirm_submission_notice(r, due):
                    summary["confirmRequests"] += 1

    # ── Signal: two required assignments overdue, or a required project overdue ─────────
    # One overdue assignment is handled by the overdue notice alone; two, or any project, means the student is
    # falling behind and their tutor should agree a catch-up plan with them.
    overdue_by_student = defaultdict(list)
    for r in rows:
        if derive(r, at)["overdue"]:
            overdue_by_student[r["student_id"]].append(r)
    for student_id, items in overdue_by_student.items():
        projects = sum(1 for i in items if i["kind"] == "project")
        if len(items) < 2 and projects < 1:
            continue
        # Skip if someone is already on it: an open catch-up/check-in follow-up, or a plan proposed or agreed.
        active = get(
            """SELECT 1 FROM followups WHERE student_id = ? AND kind IN ('catch_up','check_in') AND status = 'open'
               UNION SELECT 1 FROM catchup_plans WHERE student_id = ? AND status IN ('proposed','agreed')""",
            student_id, student_id,
        )
        if active:
            continue
        s = items[0]
        leads = leads_for(s["cohort_id"])
        # The student's tutor owns it; with no tutor assigned it falls to the cohort lead.
        owner_id = s["tutor_id"] or (leads[0]["id"] if leads else None)
        if not owner_id:
            continue
        reason = (f"{projects} required project{'s' if projects > 1 else ''} overdue" if projects
                  else f"{len(items)} required assignments overdue")
        # Key = student + the exact set of overdue submissions, so a new overdue item later can raise a fresh flag.
        key = f"catchup:{student_id}:{','.join(str(i['id']) for i in sorted(items, key=lambda x: x['id']))}"
        fid = create_followup(
            "catch_up", owner_id, f"{reason}. Check {student_name(s)}’s record and agree a catch-up plan.",
            add_working_days(at, 2), student_id=student_id, rule_key=key, at=at,
        )
        if fid:
            summary["catchUpFlags"] += 1
            msg.staff_alert(owner_id, f"Catch-up needed: {student_name(s)}",
                            f"{reason}: {', '.join(i['title'] for i in items)}. Check the record and propose a catch-up plan.",
                            f"/students/{student_id}", dedupe_key=f"alert:{key}")

    # ── Signal: technical ticket with no tutor reply after one working day ──────────────
    waiting = all_(f"""SELECT t.*, u.first_name, u.last_name, u.cohort_id AS student_cohort
                      FROM tickets t JOIN users u ON u.id = t.student_id WHERE t.status = 'awaiting_tutor'
                      AND COALESCE(u.cohort_id, 0) NOT IN {ARCHIVED}""")
    # Escalates to the cohort lead (not the tutor), since the tutor is the one who hasn't replied.
    for t in waiting:
        if add_working_days(t["awaiting_since"], 1) > at:
            continue
        leads = leads_for(t["student_cohort"])
        if not leads:
            continue
        assignee = get("SELECT * FROM users WHERE id = ?", t["assignee_id"]) if t["assignee_id"] else None
        # awaiting_since resets each time the ticket goes back to waiting on a tutor, so every new wait is flagged once.
        key = f"ticket-sla:{t['id']}:{t['awaiting_since']}"
        tail = f" — follow up with {assignee['first_name']} or reassign" if assignee else " — assign a tutor"
        fid = create_followup(
            "ticket_sla", leads[0]["id"],
            f"Ticket #{t['id']} ({t['skill']}) has had no tutor reply for over a working day{tail}.",
            at + 4 * HOUR, student_id=t["student_id"], ticket_id=t["id"], rule_key=key, at=at,
        )
        if fid:
            summary["ticketFlags"] += 1
            run("UPDATE tickets SET escalated_at = ? WHERE id = ?", iso(at), t["id"])
            msg.staff_alert(leads[0]["id"], f"Unanswered ticket #{t['id']}: {t['skill']}",
                            f"{student_name(t)} has waited over one working day for a tutor reply.",
                            f"/support/{t['id']}", dedupe_key=f"alert:{key}")

    # ── Signal: several students report the same issue ─────────────────────────────────
    # Group recent open tickets not yet linked to an issue by (cohort, skill). If an open issue already exists for
    # that pair, the tickets are attached to it; otherwise a new issue is opened once enough distinct students report it.
    since = iso(at - RECURRING_WINDOW)
    unlinked = all_(f"""SELECT * FROM tickets WHERE status != 'resolved' AND issue_id IS NULL AND created_at >= ?
                       AND COALESCE(cohort_id, 0) NOT IN {ARCHIVED}""", since)
    groups = defaultdict(list)
    for t in unlinked:
        groups[(t["cohort_id"], t["skill"])].append(t)
    for (cohort_id, skill), tickets in groups.items():
        issue = get("SELECT * FROM issues WHERE cohort_id = ? AND skill = ? AND status != 'resolved' ORDER BY id DESC",
                    cohort_id, skill)
        if not issue:
            students = {t["student_id"] for t in tickets}
            if len(students) < recurring_threshold():
                continue
            # Owner: the tutor already assigned to most of these tickets, else the cohort lead.
            assignees = Counter(t["assignee_id"] for t in tickets if t["assignee_id"])
            leads = leads_for(cohort_id)
            owner_id = assignees.most_common(1)[0][0] if assignees else (leads[0]["id"] if leads else None)
            if not owner_id:
                continue
            cur = run("INSERT INTO issues (cohort_id, skill, title, owner_id, created_at) VALUES (?, ?, ?, ?, ?)",
                      cohort_id, skill, f"{len(students)} students blocked on {skill}", owner_id, iso(at))
            issue = get("SELECT * FROM issues WHERE id = ?", cur.lastrowid)
            summary["recurringIssues"] += 1
            create_followup(
                "shared_fix", owner_id,
                f"{len(students)} students report the same {skill} problem. Share a fix or run a walkthrough, "
                "then check they can proceed.",
                add_working_days(at, 1), issue_id=issue["id"], rule_key=f"issue:{issue['id']}", at=at,
            )
            for uid in [owner_id, *(lead["id"] for lead in leads)]:
                msg.staff_alert(uid, f"Recurring issue: {skill}", f"{len(students)} students have open tickets about {skill}.",
                                f"/issues/{issue['id']}", dedupe_key=f"alert:issue:{issue['id']}:{uid}")
        for t in tickets:
            run("UPDATE tickets SET issue_id = ? WHERE id = ?", issue["id"], t["id"])
            summary["attachedToIssues"] += 1
            # If a fix was already shared, send it straight to students who report it later.
            if issue["status"] == "fix_shared":
                msg.fix_shared(t, issue, get("SELECT * FROM users WHERE id = ?", t["student_id"]))

    # ── Signal: missed live classes in a row ────────────────────────────────────────────
    # Only students with at least one attendance record are checked (cohorts not tracking attendance are left alone).
    threshold = missed_in_a_row()
    for s in all_(f"""SELECT * FROM users WHERE role = 'student' AND active = 1 AND cohort_id IS NOT NULL
                     AND cohort_id NOT IN {ARCHIVED}
                     AND EXISTS (SELECT 1 FROM attendance a WHERE a.student_id = users.id)"""):
        streak, latest = attendance_streak(s["id"], s["cohort_id"], s["created_at"], at)
        # Coming back to class closes any open attendance follow-up automatically.
        if latest and latest["status"] in ("present", "late"):
            close_followups("kind = 'attendance' AND student_id = ?", [s["id"]], f"Attended {latest['title']}")
        if len(streak) < threshold:
            continue
        missed = list(reversed(streak))  # oldest first
        key = f"{s['id']}:{missed[0]['id']}"  # one follow-up per run of absences
        leads = leads_for(s["cohort_id"])
        owner_id = s["tutor_id"] or (leads[0]["id"] if leads else None)
        if not owner_id:
            continue
        titles = ", ".join(m["title"] for m in missed)
        fid = create_followup(
            "attendance", owner_id,
            f"{student_name(s)} missed {len(missed)} live classes in a row ({titles}). Check in, point them to the "
            "recordings in Squad, and find out if something is blocking them.",
            add_working_days(at, 1), student_id=s["id"], rule_key=f"attend:{key}", at=at,
        )
        if fid:
            summary["attendanceFlags"] += 1
            msg.missed_classes(s, missed, key)
            msg.staff_alert(owner_id, f"Missed classes: {student_name(s)}",
                            f"{student_name(s)} missed {len(missed)} live classes in a row: {titles}.",
                            f"/students/{s['id']}", dedupe_key=f"alert:attend:{key}")

    # The remaining rules live in their own modules (imported here to avoid circular imports); they reuse
    # create_followup so their follow-ups get the same once-per-key behaviour.
    from .checkins import run_checkin_rules
    summary.update(run_checkin_rules(at, create_followup))

    from .officehours import run_office_hours_rules
    summary.update(run_office_hours_rules(at, create_followup))

    from .digest import send_weekly_digests
    summary["digests"] = send_weekly_digests(at)

    run("INSERT INTO rule_runs (started_at, summary) VALUES (?, ?)", iso(at), json.dumps(summary))
    return summary
