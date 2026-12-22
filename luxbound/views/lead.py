"""Notifications for everyone, plus the cohort lead's Overview, Admin and Cohorts pages.

- /notifications, /n/<id>, /notifications/read-all: any signed-in user's own notices (open one to mark it read and
  follow its link).
- /overview (lead): one cohort's completion rate, overdue and unverified work, unanswered tickets, recurring issues
  by skill, late follow-ups and the students most at risk. Submission state comes from status.derive.
- /admin (lead): recent rules runs, CSV imports (roster, assignments, Squad status, attendance), staff invites,
  buttons to run the rules or send the weekly digest now, the audit log, readiness checks with backups, and the
  email outbox.
- /cohort/view (tutor or lead): the header's cohort switcher; stores the choice in the lp_cohort cookie
  (read back by cohorts.load_view).
- /admin/cohorts (lead): create, copy, rename, archive and reopen cohorts (logic in cohorts.py).
"""
import json
import os
from collections import Counter
from datetime import timedelta

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request

from ..auth import login_required, role_required
from .. import cohorts as ch
from ..cohorts import active_cohorts, default_cohort_id
from ..db import all_, get, run
from ..accounts import send_invite
from ..imports import import_assignments, import_attendance, import_roster, import_statuses, parse_csv
from ..mailer import transport_name
from ..rules import recurring_threshold, run_rules
from ..status import SUBMITTED, derive
from ..timeutil import fmt, iso, now_iso, parse, utcnow
from . import form, safe_back

bp = Blueprint("lead", __name__)
lead_only = role_required("lead")


# ── Notifications (everyone) ────────────────────────────────────────────────────────────
@bp.get("/notifications")
@login_required
def notifications():
    """The signed-in user's latest 100 notices, newest first."""
    items = all_("SELECT * FROM notifications WHERE user_id = ? ORDER BY created_at DESC, id DESC LIMIT 100", g.user["id"])
    return render_template("notifications.html", items=items)


@bp.get("/n/<int:nid>")
@login_required
def open_notification(nid):
    """Open one of your own notices: mark it read (keeping the first read time) and redirect to its link.
    Only same-site links are followed; anything else, or someone else's notice, goes back to /notifications."""
    n = get("SELECT * FROM notifications WHERE id = ? AND user_id = ?", nid, g.user["id"])
    if not n:
        return redirect("/notifications")
    run("UPDATE notifications SET read_at = COALESCE(read_at, ?) WHERE id = ?", now_iso(), nid)
    link = n["link"] or ""
    return redirect(link if link.startswith("/") and not link.startswith("//") else "/notifications")


@bp.post("/notifications/read-all")
@login_required
def read_all():
    """Mark all of the signed-in user's unread notices as read."""
    run("UPDATE notifications SET read_at = ? WHERE user_id = ? AND read_at IS NULL", now_iso(), g.user["id"])
    return redirect("/notifications")


# ── Cohort Overview ─────────────────────────────────────────────────────────────────────
@bp.get("/overview")
@lead_only
def overview():
    """Lead: the Cohort Overview for the cohort in ?cohort=, else the switcher's, else the newest active one.
    Read-only. Counts only required assignments and active students."""
    at = utcnow()
    cohorts = all_("SELECT * FROM cohorts ORDER BY status = 'archived', id DESC")
    cohort_id = default_cohort_id(request.args.get("cohort", type=int))
    cohort = next((c for c in cohorts if c["id"] == cohort_id), None)
    if not cohort:
        return render_template("overview.html", active="/overview", cohort=None)

    subs = all_("""SELECT s.*, a.title, a.kind, a.due_at, a.required, a.id AS aid FROM submissions s
                   JOIN assignments a ON a.id = s.assignment_id JOIN users u ON u.id = s.student_id
                   WHERE a.cohort_id = ? AND a.required = 1 AND u.active = 1""", cohort_id)
    for s in subs:
        s["d"] = derive(s, at)
    # Completion rate is out of work already due, plus anything submitted early (so early work isn't left out).
    past_due = [s for s in subs if s["d"]["past"] or s["status"] in ("approved", "awaiting_review")]
    completed = sum(1 for s in past_due if s["status"] in SUBMITTED)
    overdue = [s for s in subs if s["d"]["overdue"]]
    unverified = [s for s in subs if s["d"]["needs_confirm"] or s["status"] == "student_claimed"]
    unanswered = all_("""SELECT t.*, u.first_name, u.last_name, a.first_name AS assignee_first FROM tickets t
                         JOIN users u ON u.id = t.student_id LEFT JOIN users a ON a.id = t.assignee_id
                         WHERE t.cohort_id = ? AND t.status = 'awaiting_tutor' ORDER BY t.awaiting_since""", cohort_id)
    # Tickets in the last 30 days grouped by skill: how many, from how many students, still open, and the average
    # hours to first reply (julianday difference is in days, so * 24).
    skills = all_("""SELECT skill, COUNT(*) AS total, COUNT(DISTINCT student_id) AS students, SUM(status != 'resolved') AS open,
                       AVG(CASE WHEN first_reply_at IS NOT NULL THEN (julianday(first_reply_at) - julianday(created_at)) * 24 END) AS avg_reply_h
                     FROM tickets WHERE cohort_id = ? AND created_at >= ? GROUP BY skill ORDER BY students DESC, total DESC""",
                  cohort_id, iso(at - timedelta(days=30)))
    issues = all_("""SELECT i.*, u.first_name AS owner_first, (SELECT COUNT(*) FROM tickets t WHERE t.issue_id = i.id) AS n
                     FROM issues i LEFT JOIN users u ON u.id = i.owner_id WHERE i.cohort_id = ? AND i.status != 'resolved'""", cohort_id)
    # Overdue follow-ups for this cohort: a follow-up belongs to the cohort of its student, ticket or shared issue.
    late_followups = all_("""SELECT f.*, u.first_name AS owner_first FROM followups f JOIN users u ON u.id = f.owner_id
                             LEFT JOIN users s ON s.id = f.student_id LEFT JOIN tickets t ON t.id = f.ticket_id
                             LEFT JOIN issues i ON i.id = f.issue_id
                             WHERE f.status = 'open' AND f.due_at < ?
                             AND COALESCE(s.cohort_id, t.cohort_id, i.cohort_id) = ? ORDER BY f.due_at""", iso(at), cohort_id)

    per_assignment = []
    for a in all_("SELECT * FROM assignments WHERE cohort_id = ? AND required = 1 ORDER BY due_at", cohort_id):
        rows = [s for s in subs if s["aid"] == a["id"]]
        per_assignment.append(dict(
            a=a, total=len(rows), done=sum(1 for s in rows if s["status"] in SUBMITTED),
            approved=sum(1 for s in rows if s["status"] == "approved"),
            overdue=sum(1 for s in rows if s["d"]["overdue"]),
            unverified=sum(1 for s in rows if s["d"]["needs_confirm"]),
        ))
    # The 8 students with the most overdue required items.
    by_student = Counter(s["student_id"] for s in overdue)
    at_risk = [{**get("SELECT id, first_name, last_name FROM users WHERE id = ?", sid), "n": n}
               for sid, n in by_student.most_common(8)]
    return render_template(
        "overview.html", active="/overview", at=at, cohort=cohort, cohorts=cohorts,
        students=get("SELECT COUNT(*) AS n FROM users WHERE cohort_id = ? AND role = 'student' AND active = 1", cohort_id)["n"],
        last_run=get("SELECT * FROM rule_runs ORDER BY id DESC LIMIT 1"),
        completion=f"{round(completed / len(past_due) * 100)}%" if past_due else "—", completed=completed,
        past_due=len(past_due), overdue=overdue, overdue_students=len(by_student), unverified=unverified,
        unanswered=unanswered, flagged=sum(1 for t in unanswered if t["escalated_at"]), skills=skills, issues=issues,
        late_followups=late_followups, per_assignment=per_assignment, at_risk=at_risk, threshold=recurring_threshold(),
    )


# ── Admin ───────────────────────────────────────────────────────────────────────────────
@bp.get("/admin")
@lead_only
def admin():
    """Lead: the Admin page with the last 5 rules runs, the email transport, the rules interval, active cohorts for
    imports, the last 10 imports and the staff list."""
    runs = all_("SELECT * FROM rule_runs ORDER BY id DESC LIMIT 5")
    for r in runs:
        # rule_runs.summary is a JSON dict of counts; show only the non-zero ones.
        r["parts"] = " · ".join(f"{k}: {v}" for k, v in json.loads(r["summary"]).items() if v) or "no new actions"
    return render_template(
        "admin.html", active="/admin", runs=runs, transport=transport_name(),
        interval=os.environ.get("RULES_INTERVAL_MIN", "15"),
        cohorts=active_cohorts(),
        imports=all_("SELECT i.*, u.first_name FROM imports i LEFT JOIN users u ON u.id = i.actor_id ORDER BY i.id DESC LIMIT 10"),
        staff=all_("SELECT * FROM users WHERE role IN ('tutor','lead') ORDER BY role, first_name"),
        pending_signups=get("SELECT COUNT(*) AS n FROM users WHERE signup_pending = 1")["n"],
    )


@bp.post("/admin/rules/run")
@lead_only
def rules_now():
    """Lead: run the early-warning rules now (instead of waiting for the scheduler) and flash what they did."""
    s = run_rules()
    done = ", ".join(f"{k} {v}" for k, v in s.items() if v) or "nothing new to do"
    flash(f"Rules ran: {done}.", "ok")
    return redirect("/admin")


@bp.post("/admin/digest/send")
@lead_only
def digest_now():
    """Lead: send the weekly staff summary now, skipping the usual schedule and on/off check (force=True)."""
    from ..digest import send_weekly_digests
    n = send_weekly_digests(force=True)
    flash(f"Weekly summary sent to {n} staff member{'s' if n != 1 else ''} (in the portal and by email)."
          if n else "No staff to send a summary to.", "ok")
    return redirect("/admin")


@bp.get("/admin/audit")
@lead_only
def audit_log():
    """Lead: the latest 300 audit log entries, filtered by ?actor= (user id) and/or ?q= (text in action, target or
    details). Add ?format=csv to download the same rows."""
    actor = request.args.get("actor", type=int)
    q = request.args.get("q", "").strip()
    where, params = [], []
    if actor:
        where.append("l.actor_id = ?")
        params.append(actor)
    if q:
        where.append("(l.action LIKE ? OR l.target LIKE ? OR l.detail LIKE ?)")
        params += [f"%{q}%"] * 3
    # Only fixed SQL fragments are joined into the query; the user's filter values go in as parameters.
    rows = all_(f"""SELECT l.*, u.first_name, u.last_name, u.role FROM audit_log l LEFT JOIN users u ON u.id = l.actor_id
                    {'WHERE ' + ' AND '.join(where) if where else ''} ORDER BY l.id DESC LIMIT 300""", *params)
    if request.args.get("format") == "csv":
        from .reports import csv_response
        return csv_response("audit-log", ["When (EAT)", "Who", "Role", "Action", "Target", "Details", "IP"],
                            [[fmt(r["created_at"]), f"{r['first_name'] or ''} {r['last_name'] or ''}".strip(), r["role"] or "",
                              r["action"], r["target"] or "", r["detail"] or "", r["ip"] or ""] for r in rows])
    return render_template("audit.html", active="/admin", rows=rows, q=q, actor=actor,
                           keep_days=int(os.environ.get("AUDIT_KEEP_DAYS") or 365),
                           people=all_("SELECT id, first_name, last_name FROM users WHERE role IN ('tutor','lead') ORDER BY first_name"))


@bp.get("/admin/readiness")
@lead_only
def readiness_page():
    """Lead: production readiness checks (pass/warn/fail) and the 10 most recent database backups."""
    from ..backup import backup_dir, keep, list_backups
    from ..security import readiness
    checks = readiness()
    return render_template("readiness.html", active="/admin", checks=checks, backups=list_backups()[:10], backup_dir=backup_dir(), keep=keep(),
                           failing=sum(1 for c in checks if c[0] == "fail"), warning=sum(1 for c in checks if c[0] == "warn"))


@bp.post("/admin/backup")
@lead_only
def backup_now_view():
    """Lead: take a database backup now and flash its name and size, or the error if it failed."""
    from ..backup import backup_now
    try:
        b = backup_now()
        flash(f"Backup saved: {b['name']} ({b['size'] // 1024} KB).", "ok")
    except Exception as err:  # noqa: BLE001
        flash(f"Backup failed: {err}", "error")
    return redirect(safe_back(request.form.get("back"), "/admin/readiness"))


@bp.get("/admin/outbox")
@lead_only
def outbox():
    """Lead: the last 100 emails the portal sent or queued, with the transport in use ("smtp" or "outbox-only")."""
    return render_template("outbox.html", active="/admin", transport=transport_name(),
                           mails=all_("SELECT * FROM outbox ORDER BY id DESC LIMIT 100"))


def cohort_from_form():
    """The cohort an import targets: a new one named in "new_cohort" (created if it doesn't exist), else the one
    picked in "cohort_id". Returns the cohort row or None."""
    name = form("new_cohort")
    if name:
        run("INSERT OR IGNORE INTO cohorts (name, created_at) VALUES (?, ?)", name, now_iso())
        return get("SELECT * FROM cohorts WHERE name = ?", name)
    return get("SELECT * FROM cohorts WHERE id = ?", request.form.get("cohort_id", type=int))


def uploaded_rows():
    """Parse the uploaded CSV ("file" field, first 2 MB only). Returns (rows, filename), or (None, None) if no file."""
    f = request.files.get("file")
    if not f or not f.filename:
        return None, None
    return parse_csv(f.read(2 * 1024 * 1024)), f.filename


def log_import(kind, filename, created, updated, errors):
    """Record an import in the imports table (first 5 errors kept) and flash the counts and the first 3 skipped rows."""
    run("INSERT INTO imports (kind, filename, actor_id, created, updated, errors, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        kind, filename, g.user["id"], created, updated, " | ".join(errors[:5]) or None, now_iso())
    skipped = f", {len(errors)} rows skipped ({'; '.join(errors[:3])})" if errors else ""
    flash(f"{kind}: {created} added, {updated} updated{skipped}.", "error" if errors else "ok")


def handle_import(kind, fn, rules=False):
    """Shared flow for every CSV import: pick the cohort, read the file, refuse archived cohorts, call
    fn(rows, cohort) -> (created, updated, errors), log it, and optionally rerun the rules. Always back to /admin."""
    cohort = cohort_from_form()
    rows, filename = uploaded_rows()
    if not cohort or rows is None:
        flash("Choose a cohort and a CSV file.", "error")
        return redirect("/admin")
    if cohort["status"] == "archived":
        flash(f"{cohort['name']} is archived. Reopen it in Admin → Cohorts before importing into it.", "error")
        return redirect("/admin")
    created, updated, errors = fn(rows, cohort)
    log_import(kind, filename, created, updated, errors)
    if rules:
        run_rules()
    return redirect("/admin")


@bp.post("/admin/import/roster")
@lead_only
def import_roster_view():
    """Lead: import students from a roster CSV. With deactivate_missing=1, students not in the file are deactivated."""
    return handle_import("Roster", lambda rows, c: import_roster(rows, c, request.form.get("deactivate_missing") == "1"))


@bp.post("/admin/import/assignments")
@lead_only
def import_assignments_view():
    """Lead: import assignments and deadlines from CSV, then rerun the rules."""
    return handle_import("Assignments", import_assignments, rules=True)


@bp.post("/admin/import/status")
@lead_only
def import_status_view():
    """Lead: import submission statuses exported from Squad, then rerun the rules."""
    return handle_import("Squad status", lambda rows, c: import_statuses(rows, c, g.user["id"]), rules=True)


@bp.post("/admin/import/attendance")
@lead_only
def import_attendance_view():
    """Lead: import live-class attendance from CSV. With absent_missing=1, students missing from a class are marked
    absent. Then rerun the rules."""
    return handle_import("Attendance", lambda rows, c: import_attendance(rows, c, g.user["id"],
                                                                         request.form.get("absent_missing") == "1"), rules=True)


@bp.post("/admin/staff")
@lead_only
def add_staff():
    """Lead: add a tutor or another lead (new email only) and email them an invite to set a password."""
    email = form("email").lower()
    first = form("first_name")
    role = "lead" if request.form.get("role") == "lead" else "tutor"
    if not email or not first or get("SELECT 1 FROM users WHERE email = ?", email):
        flash("Enter a name and an email that isn’t already registered.", "error")
        return redirect("/admin")
    uid = run("INSERT INTO users (email, first_name, last_name, role, created_at) VALUES (?, ?, ?, ?, ?)",
              email, first, form("last_name"), role, now_iso()).lastrowid
    send_invite(uid)
    flash(f"Invited {first}.", "ok")
    return redirect("/admin")


# ── Cohorts ─────────────────────────────────────────────────────────────────────────────
@bp.post("/cohort/view")
@role_required("tutor", "lead")
def switch_cohort():
    """The cohort switcher in the header: remembered in a cookie for this browser.
    A valid cohort id is saved for 180 days; anything else ("all active cohorts") clears the cookie."""
    value = request.form.get("cohort", "")
    resp = redirect(safe_back(request.form.get("back"), "/"))
    if value.isdigit() and ch.get_cohort(int(value)):
        resp.set_cookie(ch.COOKIE, value, max_age=180 * 86400, httponly=True, samesite="Lax",
                        secure=current_app.config.get("COOKIE_SECURE", False))
    else:
        resp.delete_cookie(ch.COOKIE)
    return resp


@bp.get("/admin/cohorts")
@lead_only
def cohorts_page():
    """Lead: the cohorts list with the "start a new cohort" form, prefilled to copy the newest active cohort with a
    suggested name and a start date 12 weeks after that cohort's first date."""
    rows = ch.all_cohorts()
    source = next((c for c in rows if c["status"] == "active"), rows[0] if rows else None)
    first = ch.first_date(source["id"]) if source else None
    return render_template("cohorts.html", active="/admin", rows=rows, source=source,
                           suggested=ch.suggest_name(source["name"]) if source else "",
                           first=first, default_start=(first + timedelta(weeks=12)).strftime("%Y-%m-%d") if first else "")


@bp.post("/admin/cohorts/new")
@lead_only
def cohort_new():
    """Lead: create a cohort. Without source_id it is an empty cohort; with one, cohorts.copy_cohort copies the
    assignments (and live classes if classes=1) onto new dates and can rewrite Squad links. After a copy the
    switcher cookie is set to the new cohort so the lead lands on it."""
    name = form("name")
    source_id = request.form.get("source_id", type=int)
    if not source_id:
        if not name:
            flash("Give the new cohort a name.", "error")
        elif get("SELECT 1 FROM cohorts WHERE name = ? COLLATE NOCASE", name):
            flash(f"There is already a cohort called {name}.", "error")
        else:
            run("INSERT INTO cohorts (name, created_at) VALUES (?, ?)", name, now_iso())
            flash(f"Created {name}. Import a roster and assignments in Admin.", "ok")
        return redirect("/admin/cohorts")
    try:
        cid, n_a, n_c = ch.copy_cohort(source_id, name, form("start"), request.form.get("classes") == "1",
                                       form("link_from"), form("link_to"))
    except ValueError as err:
        flash(str(err), "error")
        return redirect("/admin/cohorts")
    flash(f"Created {name} with {n_a} assignment{'s' if n_a != 1 else ''} and {n_c} live class{'es' if n_c != 1 else ''}, "
          "moved to the new dates. Next, import the roster in Admin, and check the dates under Assignments.", "ok")
    resp = redirect("/admin/cohorts")
    resp.set_cookie(ch.COOKIE, str(cid), max_age=180 * 86400, httponly=True, samesite="Lax",
                    secure=current_app.config.get("COOKIE_SECURE", False))
    return resp


def _cohort_or_404(cid):
    """The cohort row for `cid`, or abort with 404."""
    c = ch.get_cohort(cid)
    if not c:
        abort(404)
    return c


@bp.post("/admin/cohorts/<int:cid>/rename")
@lead_only
def cohort_rename(cid):
    """Lead: rename a cohort (names are unique, ignoring case)."""
    c = _cohort_or_404(cid)
    name = form("name")
    if not name:
        flash("The name can’t be empty.", "error")
    elif get("SELECT 1 FROM cohorts WHERE name = ? COLLATE NOCASE AND id != ?", name, cid):
        flash(f"There is already a cohort called {name}.", "error")
    else:
        run("UPDATE cohorts SET name = ? WHERE id = ?", name, cid)
        flash(f"Renamed {c['name']} to {name}.", "ok")
    return redirect("/admin/cohorts")


@bp.post("/admin/cohorts/<int:cid>/archive")
@lead_only
def cohort_archive(cid):
    """Lead: archive a cohort. The lead must type its name to confirm. Closes its open follow-ups and cancels upcoming
    office hours (cohorts.archive). Does nothing if already archived."""
    c = _cohort_or_404(cid)
    if c["status"] == "archived":
        return redirect("/admin/cohorts")
    if form("confirm").strip().lower() != c["name"].strip().lower():
        flash(f"Type the cohort name ({c['name']}) to confirm archiving.", "error")
        return redirect("/admin/cohorts")
    closed, cancelled = ch.archive(cid, g.user)
    flash(f"Archived {c['name']}. No more reminders or flags for it; {closed} open follow-up{'s' if closed != 1 else ''} closed"
          f"{f' and {cancelled} office hours booking' + ('s' if cancelled != 1 else '') + ' cancelled' if cancelled else ''}. "
          "Students can still sign in and see their record.", "ok")
    return redirect("/admin/cohorts")


@bp.post("/admin/cohorts/<int:cid>/reopen")
@lead_only
def cohort_reopen(cid):
    """Lead: make an archived cohort active again; rules apply to it from the next run."""
    c = _cohort_or_404(cid)
    ch.reopen(cid)
    flash(f"Reopened {c['name']}. Reminders and flags apply to it again from the next rules run.", "ok")
    return redirect("/admin/cohorts")
