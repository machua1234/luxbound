"""Technical support: student tickets, replies, ratings, the cohort lead's reassignment, and recurring issues.

Routes (sign-in required; who can see a ticket is decided by `auth.can_see_ticket`):
- GET  /support                 ticket list, filtered by status (students see their own; tutors their students'
                                and tickets assigned to them; the lead everyone, within the cohort switcher)
- GET/POST /support/new, /support  students raise a ticket (skill, what they tried, error, screenshot, assignment)
- GET  /support/<id>            the ticket thread
- POST /support/<id>/reply      a reply; staff replies hand the ticket to the student, student replies hand it back
- POST /support/<id>/resolve    close the ticket; /proceed answers "can you proceed?" after a shared fix
- POST /support/<id>/rate       the student rates the help on a resolved ticket
- POST /support/<id>/assign     lead only: give the ticket to another tutor
- GET  /issues/<id>, POST /issues/<id>/fix|resolve   staff: recurring issues found by the rules engine
- GET  /uploads/<name>          screenshots, only for people who can see the ticket

A ticket's status says whose turn it is (`awaiting_tutor` / `awaiting_student` / `resolved`) and `awaiting_since`
records when that turn started. The rules engine uses it to flag tickets with no tutor reply after one working day
(a `ticket_sla` follow-up), and those follow-ups are closed here when someone replies, resolves or reassigns.
"""

import os
import secrets

from flask import Blueprint, abort, flash, g, redirect, render_template, request, send_from_directory

from .. import messages as msg
from .. import upload_dir
from ..cohorts import in_view_sql
from ..auth import can_see_ticket, is_staff, login_required
from ..db import all_, get, leads_for, run
from ..rules import close_followups, create_followup
from ..status import DEFAULT_SKILLS, TICKET_STATUSES
from ..timeutil import add_working_days, fmt, now_iso, utcnow
from . import form

bp = Blueprint("support", __name__)

IMAGE_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}
MAX_SCREENSHOT = 5 * 1024 * 1024


def skills_for(cohort_id):
    """The skill choices for the support form: the default skills, then any extra skills used by the cohort's
    assignments, with "Other" last and no duplicates.
    """
    from_assignments = [r["skill"] for r in all_("SELECT DISTINCT skill FROM assignments WHERE cohort_id = ? AND skill != ''", cohort_id)]
    seen, out = set(), []
    for s in [*(x for x in DEFAULT_SKILLS if x != "Other"), *from_assignments, "Other"]:
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def visible_tickets(user, status):
    """Tickets the user may see, with student, assignment and assignee names, filtered by `status`
    ("open", a ticket status, or anything else for all). Order: open tickets waiting on a tutor first (oldest wait
    first), then those waiting on the student, then resolved ones. Also used by the tickets CSV report.
    """
    where, params = [], []
    if user["role"] == "student":
        where.append("t.student_id = ?")
        params.append(user["id"])
    if user["role"] == "tutor":
        where.append("(t.assignee_id = ? OR s.tutor_id = ?)")
        params += [user["id"], user["id"]]
    if user["role"] != "student":
        # Staff lists follow the cohort switcher; students always see all of their own tickets.
        sql, ids = in_view_sql("t.cohort_id")
        where.append(sql)
        params += ids
    if status == "open":
        where.append("t.status != 'resolved'")
    elif status in TICKET_STATUSES:
        where.append("t.status = ?")
        params.append(status)
    return all_(f"""
        SELECT t.*, s.first_name, s.last_name, a.title AS assignment_title, au.first_name AS assignee_name
        FROM tickets t JOIN users s ON s.id = t.student_id LEFT JOIN assignments a ON a.id = t.assignment_id
        LEFT JOIN users au ON au.id = t.assignee_id
        {'WHERE ' + ' AND '.join(where) if where else ''}
        ORDER BY t.status = 'resolved', t.status = 'awaiting_student', t.awaiting_since""", *params)


@bp.get("/support")
@login_required
def support_list():
    """The ticket list page with status filter tabs. Read-only."""
    status = request.args.get("status", "open")
    return render_template("support_list.html", active="/support", status=status, at=utcnow(),
                           tickets=visible_tickets(g.user, status), staff=is_staff(g.user),
                           filters=[("open", "Open"), *TICKET_STATUSES.items(), ("all", "All")])


@bp.get("/support/new")
@login_required
def support_new():
    """Student only: the new-ticket form. It can be pre-filled from the links in notices and help articles
    (`?assignment=`, `?skill=`, `?article=`) and suggests matching help articles for the skill.
    """
    if g.user["role"] != "student":
        return redirect("/support")
    pre = request.args.get("assignment", type=int)
    pre_skill = (get("SELECT skill FROM assignments WHERE id = ?", pre) or {}).get("skill", "") if pre else ""
    # An explicit ?skill= wins over the linked assignment's skill.
    pre_skill = request.args.get("skill", "")[:80] or pre_skill
    article = get("SELECT id, title FROM articles WHERE id = ? AND status = 'published'", request.args.get("article", type=int))
    from ..kb import suggest
    return render_template(
        "support_new.html", active="/support", pre=pre, pre_skill=pre_skill, skills=skills_for(g.user["cohort_id"]),
        article=article, suggestions=[] if article else suggest(pre_skill, ""),
        assignments=all_("SELECT id, title FROM assignments WHERE cohort_id = ? ORDER BY due_at DESC", g.user["cohort_id"]),
    )


def save_screenshot(file):
    """Save an uploaded screenshot under a random file name in the upload folder and return that name.
    Returns None (and saves nothing) when there's no file, it isn't PNG/JPEG/GIF/WebP, or it is over 5 MB.
    """
    if not file or not file.filename:
        return None
    ext = IMAGE_TYPES.get(file.mimetype)
    if not ext:
        return None
    # Read one byte past the limit so an oversized file can be spotted without reading all of it.
    data = file.read(MAX_SCREENSHOT + 1)
    if len(data) > MAX_SCREENSHOT:
        return None
    name = secrets.token_hex(12) + ext
    with open(os.path.join(upload_dir(), name), "wb") as fh:
        fh.write(data)
    return name


@bp.post("/support")
@login_required
def support_create():
    """Student only: create a ticket. Both "what you were trying to do" and "what you tried" are required.
    The ticket goes to the student's tutor (or the cohort lead if they have none), who gets an alert.
    If the student came from a help article, a note saying it didn't help is added to "what you tried".
    """
    if g.user["role"] != "student":
        abort(403)
    trying, tried = form("trying_to_do"), form("tried")
    article = get("SELECT title FROM articles WHERE id = ?", request.form.get("article_id", type=int))
    if article and tried:
        tried += f"\n\n(Read the help article “{article['title']}” first; it didn’t fix it.)"
    if not trying or not tried:
        flash("Please describe what you were trying to do and what you tried.", "error")
        return redirect("/support/new")
    assignment_id = request.form.get("assignment_id", type=int)
    # Only allow linking an assignment from the student's own cohort.
    if assignment_id and not get("SELECT 1 FROM assignments WHERE id = ? AND cohort_id = ?", assignment_id, g.user["cohort_id"]):
        abort(400)
    skill = (form("skill") or "Other")[:80]
    now = now_iso()
    leads = leads_for(g.user["cohort_id"])
    # No tutor yet? The ticket goes to the cohort's first lead so it isn't left unowned.
    assignee = g.user["tutor_id"] or (leads[0]["id"] if leads else None)
    cur = run("""INSERT INTO tickets (student_id, cohort_id, skill, trying_to_do, error_text, tried, screenshot,
                 assignment_id, assignee_id, created_at, awaiting_since) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
              g.user["id"], g.user["cohort_id"], skill, trying, request.form.get("error_text", ""), tried,
              save_screenshot(request.files.get("screenshot")), assignment_id, assignee, now, now)
    tid = cur.lastrowid
    if assignee:
        msg.staff_alert(assignee, f"New ticket #{tid}: {skill}",
                        f"{g.user['first_name']} {g.user['last_name']}: {trying[:160]}", f"/support/{tid}")
    flash("Sent. Your tutor will reply within one working day — you’ll get an email and a notification here.", "ok")
    return redirect(f"/support/{tid}")


def load_ticket(tid):
    """A ticket with the student's details and linked assignment, or None. No permission check."""
    return get("""SELECT t.*, s.first_name, s.last_name, s.email, s.tutor_id, a.title AS assignment_title, a.id AS a_id
                  FROM tickets t JOIN users s ON s.id = t.student_id LEFT JOIN assignments a ON a.id = t.assignment_id
                  WHERE t.id = ?""", tid)


def visible_ticket(tid):
    """Like `load_ticket`, but 404s when the ticket is missing or the user may not see it."""
    t = load_ticket(tid)
    if not t or not can_see_ticket(g.user, t):
        abort(404)
    return t


@bp.get("/support/<int:tid>")
@login_required
def ticket(tid):
    """The ticket thread page: messages, linked submission, recurring issue, assignee and any rating.
    The lead also gets the list of staff to reassign to.
    """
    t = visible_ticket(tid)
    sub = None
    if t["a_id"]:
        sub = get("SELECT id FROM submissions WHERE assignment_id = ? AND student_id = ?", t["a_id"], t["student_id"])
    return render_template(
        "ticket.html", active="/support", t=t, sub=sub, staff=is_staff(g.user), is_owner=g.user["id"] == t["student_id"],
        messages=all_("""SELECT m.*, u.first_name, u.last_name, u.role FROM ticket_messages m JOIN users u ON u.id = m.author_id
                         WHERE ticket_id = ? ORDER BY m.created_at, m.id""", t["id"]),
        issue=get("SELECT * FROM issues WHERE id = ?", t["issue_id"]) if t["issue_id"] else None,
        assignee=get("SELECT * FROM users WHERE id = ?", t["assignee_id"]) if t["assignee_id"] else None,
        tutors=all_("SELECT * FROM users WHERE role IN ('tutor','lead') AND active = 1 ORDER BY first_name")
               if g.user["role"] == "lead" else [],
        feedback=get("SELECT * FROM ticket_feedback WHERE ticket_id = ?", t["id"]),
    )


@bp.post("/support/<int:tid>/rate")
@login_required
def rate(tid):
    """The student rates the help on their resolved ticket (only once a tutor has replied). A rating of 1–2 creates a
    follow-up for the lead (in `checkins.rate_ticket`). Validation errors come back as a flash message.
    """
    from ..checkins import rate_ticket
    t = visible_ticket(tid)
    # Only the ticket's student can rate, and only resolved tickets where a tutor actually replied.
    if t["student_id"] != g.user["id"] or t["status"] != "resolved" or not t["first_reply_at"]:
        abort(404)
    try:
        rating = rate_ticket(t, g.user, request.form.get("rating", type=int), form("comment"))
    except ValueError as err:
        flash(str(err), "error")
        return redirect(f"/support/{tid}")
    flash("Thanks for the rating." + (" The cohort lead will look at what went wrong." if rating <= 2 else ""), "ok")
    return redirect(f"/support/{tid}")


@bp.post("/support/<int:tid>/reply")
@login_required
def reply(tid):
    """Add a reply to the thread. A staff reply records the first reply time, hands the ticket to the student,
    closes any "no reply" follow-up and notifies the student. A student reply hands it back to the tutor
    (clearing the escalation so the one-working-day clock restarts) and alerts the assignee.
    """
    t = visible_ticket(tid)
    body = form("body")
    if not body:
        return redirect(f"/support/{tid}")
    now = now_iso()
    run("INSERT INTO ticket_messages (ticket_id, author_id, body, created_at) VALUES (?, ?, ?, ?)", tid, g.user["id"], body, now)
    if is_staff(g.user):
        run("""UPDATE tickets SET status = 'awaiting_student', first_reply_at = COALESCE(first_reply_at, ?),
               awaiting_since = ? WHERE id = ?""", now, now, tid)
        close_followups("kind = 'ticket_sla' AND ticket_id = ?", [tid], f"{g.user['first_name']} replied")
        msg.ticket_reply(t, g.user, t["student_id"])
    else:
        run("UPDATE tickets SET status = 'awaiting_tutor', awaiting_since = ?, escalated_at = NULL WHERE id = ?", now, tid)
        if t["assignee_id"]:
            msg.staff_alert(t["assignee_id"], f"Student replied on ticket #{tid}", body[:160], f"/support/{tid}")
    return redirect(f"/support/{tid}")


def maybe_close_proceed_check(issue_id):
    """After a shared fix, close the "check students can proceed" follow-up once every open ticket on the issue has
    an answer.
    """
    if not issue_id:
        return
    pending = get("SELECT COUNT(*) AS n FROM tickets WHERE issue_id = ? AND status != 'resolved' AND can_proceed IS NULL", issue_id)["n"]
    # Tickets already resolved, or whose student has answered, no longer count as pending.
    if pending == 0:
        close_followups("kind = 'proceed_check' AND issue_id = ?", [issue_id], "All affected students answered")


@bp.post("/support/<int:tid>/resolve")
@login_required
def resolve(tid):
    """Close a ticket (anyone who can see it). Closes its no-reply follow-up and may close the issue's proceed check."""
    t = visible_ticket(tid)
    run("UPDATE tickets SET status = 'resolved', resolved_at = ? WHERE id = ?", now_iso(), tid)
    close_followups("kind = 'ticket_sla' AND ticket_id = ?", [tid], "Ticket resolved")
    maybe_close_proceed_check(t["issue_id"])
    flash("Ticket closed.", "ok")
    return redirect(f"/support/{tid}")


@bp.post("/support/<int:tid>/proceed")
@login_required
def proceed(tid):
    """The student answers "Can you proceed?" after a shared fix. Yes closes the ticket; no reopens it for the tutor,
    adds a "still stuck" message and alerts the assignee.
    """
    t = load_ticket(tid)
    if not t or t["student_id"] != g.user["id"] or not t["issue_id"]:
        abort(404)
    now = now_iso()
    if request.form.get("answer") == "yes":
        run("UPDATE tickets SET can_proceed = 'yes', status = 'resolved', resolved_at = ? WHERE id = ?", now, tid)
        flash("Great — ticket closed. Keep going!", "ok")
    else:
        run("UPDATE tickets SET can_proceed = 'no', status = 'awaiting_tutor', awaiting_since = ? WHERE id = ?", now, tid)
        run("INSERT INTO ticket_messages (ticket_id, author_id, body, created_at) VALUES (?, ?, ?, ?)",
            tid, g.user["id"], "The shared fix didn’t unblock me — I’m still stuck.", now)
        if t["assignee_id"]:
            msg.staff_alert(t["assignee_id"], f"Still blocked after shared fix: #{tid}",
                            f"{t['first_name']} {t['last_name']} can’t proceed yet.", f"/support/{tid}")
        flash("Thanks — your tutor will follow up with you directly.", "ok")
    maybe_close_proceed_check(t["issue_id"])
    return redirect(f"/support/{tid}")


@bp.post("/support/<int:tid>/assign")
@login_required
def assign(tid):
    """Lead only: give a ticket to another tutor or lead. Closes the no-reply follow-up and alerts the new assignee."""
    if g.user["role"] != "lead":
        abort(403)
    t = load_ticket(tid)
    to = get("SELECT * FROM users WHERE id = ? AND role IN ('tutor','lead')", request.form.get("assignee_id", type=int))
    if not t or not to:
        abort(404)
    run("UPDATE tickets SET assignee_id = ? WHERE id = ?", to["id"], tid)
    close_followups("kind = 'ticket_sla' AND ticket_id = ?", [tid], f"Reassigned to {to['first_name']}")
    msg.staff_alert(to["id"], f"Ticket #{tid} reassigned to you",
                    f"{t['skill']} — {t['first_name']} {t['last_name']} has been waiting since {fmt(t['awaiting_since'])}.",
                    f"/support/{tid}")
    flash(f"Reassigned to {to['first_name']}.", "ok")
    return redirect(f"/support/{tid}")


# ── Recurring issues ────────────────────────────────────────────────────────────────────
def load_issue(issue_id):
    """A recurring issue with its owner's name. Staff only (403 otherwise); 404 if missing."""
    if not is_staff(g.user):
        abort(403)
    issue = get("SELECT i.*, u.first_name AS owner_first FROM issues i LEFT JOIN users u ON u.id = i.owner_id WHERE i.id = ?", issue_id)
    if not issue:
        abort(404)
    return issue


@bp.get("/issues/<int:issue_id>")
@login_required
def issue(issue_id):
    """A recurring issue: the tickets grouped under it, how many students answered "can you proceed?" and any help article
    written from it. Tutors see the tickets they could see anyway, unless they own the issue.
    """
    i = load_issue(issue_id)
    # The issue owner sees every ticket so they can check each student; other tutors only the ones they could see anyway.
    tickets = [t for t in all_("""SELECT t.*, s.first_name, s.last_name, s.tutor_id FROM tickets t JOIN users s ON s.id = t.student_id
                                  WHERE t.issue_id = ? ORDER BY t.created_at""", i["id"])
               if can_see_ticket(g.user, t) or i["owner_id"] == g.user["id"]]
    return render_template("issue.html", active="/support", issue=i, tickets=tickets,
                           article=get("SELECT id, title FROM articles WHERE issue_id = ? ORDER BY id DESC LIMIT 1", i["id"]),
                           answered=sum(1 for t in tickets if t["can_proceed"]),
                           open_count=sum(1 for t in tickets if t["status"] != "resolved"))


@bp.post("/issues/<int:issue_id>/fix")
@login_required
def issue_fix(issue_id):
    """Share one fix with every student whose ticket is still open on this issue. Each ticket gets the fix as a message
    and moves to the student's turn, and each student is notified. Then the "write a shared fix" follow-up is closed
    and a "check they can proceed" follow-up is created for the issue owner, due in one working day.
    """
    i = load_issue(issue_id)
    fix = form("fix_text")
    if not fix:
        abort(400)
    now = now_iso()
    run("UPDATE issues SET status = 'fix_shared', fix_text = ?, fix_shared_at = ? WHERE id = ?", fix, now, i["id"])
    updated = get("SELECT * FROM issues WHERE id = ?", i["id"])
    tickets = all_("SELECT * FROM tickets WHERE issue_id = ? AND status != 'resolved'", i["id"])
    for t in tickets:
        run("""UPDATE tickets SET status = 'awaiting_student', first_reply_at = COALESCE(first_reply_at, ?),
               awaiting_since = ?, can_proceed = NULL WHERE id = ?""", now, now, t["id"])
        run("INSERT INTO ticket_messages (ticket_id, author_id, body, created_at) VALUES (?, ?, ?, ?)",
            t["id"], g.user["id"], f"Shared fix for everyone affected:\n\n{fix}", now)
        # Fresh dedupe key per fix version, so an updated fix reaches students too.
        run("UPDATE notifications SET dedupe_key = dedupe_key || ':' || id WHERE dedupe_key = ?", f"fix:{i['id']}:{t['id']}")
        msg.fix_shared(t, updated, get("SELECT * FROM users WHERE id = ?", t["student_id"]))
        close_followups("kind = 'ticket_sla' AND ticket_id = ?", [t["id"]], "Fix shared")
    close_followups("kind = 'shared_fix' AND issue_id = ?", [i["id"]], f"Fix shared by {g.user['first_name']}")
    create_followup("proceed_check", i["owner_id"] or g.user["id"],
                    f"Check that the {len(tickets)} students affected by the {i['skill']} issue can proceed.",
                    add_working_days(utcnow(), 1), issue_id=i["id"], rule_key=f"proceed:{i['id']}:{now}")
    flash(f"Fix sent to {len(tickets)} students.", "ok")
    return redirect(f"/issues/{i['id']}")


@bp.post("/issues/<int:issue_id>/resolve")
@login_required
def issue_resolve(issue_id):
    """Close a recurring issue and all its follow-ups. New tickets on the skill start a new count."""
    i = load_issue(issue_id)
    run("UPDATE issues SET status = 'resolved', resolved_at = ? WHERE id = ?", now_iso(), i["id"])
    close_followups("issue_id = ?", [i["id"]], "Issue closed")
    flash("Issue closed. New tickets on this skill will start a fresh count.", "ok")
    return redirect(f"/issues/{i['id']}")


@bp.get("/uploads/<path:name>")
@login_required
def upload(name):
    """Screenshots are only served to people who can see the ticket."""
    t = get("SELECT * FROM tickets WHERE screenshot = ?", os.path.basename(name))
    if not t or not can_see_ticket(g.user, t):
        abort(404)
    return send_from_directory(upload_dir(), t["screenshot"])
