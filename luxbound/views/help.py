"""Knowledge base pages: everyone reads, staff write. Shared fixes and ticket replies can become articles.

- /help lists and searches published articles (kb.search scores matches); staff can also list archived ones.
- /help/suggest returns matching articles as JSON for the support form, so students see a likely fix before opening
  a ticket.
- /help/<id> shows one article; students' views are counted and anyone can say whether it helped. A student who says
  it didn't help is sent on to the support form with the skill and article filled in.
- Tutors and the lead write articles (/help/new, prefilled from ?issue= or ?ticket=), edit them, and archive/restore
  them. Only the author or the lead may edit or archive an article.
"""
from flask import Blueprint, abort, flash, g, jsonify, redirect, render_template, request

from ..auth import can_see_ticket, is_staff, login_required, role_required
from ..db import all_, get, run
from ..kb import search, suggest
from ..status import DEFAULT_SKILLS
from ..timeutil import now_iso
from . import form

bp = Blueprint("help", __name__)
staff_only = role_required("tutor", "lead")


def all_skills():
    """Skill names for the article form's dropdown: the defaults plus any already used by articles or assignments."""
    return sorted({*DEFAULT_SKILLS, *(r["skill"] for r in all_("SELECT DISTINCT skill FROM articles")),
                   *(r["skill"] for r in all_("SELECT DISTINCT skill FROM assignments WHERE skill != ''"))})


def load_article(aid, for_edit=False):
    """Fetch an article with its author's name, or stop the request.
    404 if it doesn't exist, or isn't published and the user is a student. With for_edit, 403 unless the user is the
    lead or the article's author."""
    a = get("""SELECT a.*, u.first_name AS author_first, u.last_name AS author_last FROM articles a
               LEFT JOIN users u ON u.id = a.author_id WHERE a.id = ?""", aid)
    if not a or (a["status"] != "published" and not is_staff(g.user)):
        abort(404)
    if for_edit and not (g.user["role"] == "lead" or a["author_id"] == g.user["id"]):
        abort(403)
    return a


@bp.get("/help")
@login_required
def index():
    """The help list: search by ?q= and/or filter by ?skill=. Staff can add ?show=archived to see archived articles."""
    q, skill = request.args.get("q", "").strip(), request.args.get("skill", "").strip()
    staff = is_staff(g.user)
    show_archived = staff and request.args.get("show") == "archived"
    results = search(q, skill, limit=100, include_archived=show_archived)
    if skill:
        results = [a for a in results if a["skill"].lower() == skill.lower()]
    # With a search term, keep only real text matches. A skill match alone scores 4, so with a skill filter the
    # score must be above 4 to show the words matched too.
    if q:
        results = [a for a in results if a["score"] > (4 if skill else 0)]
    if show_archived:
        results = [a for a in results if a["status"] == "archived"]
    skills = [r["skill"] for r in all_("SELECT DISTINCT skill FROM articles WHERE status = 'published' ORDER BY skill")]
    return render_template("help_list.html", active="/help", results=results, q=q, skill=skill, skills=skills,
                           staff=staff, show_archived=show_archived)


@bp.get("/help/suggest")
@login_required
def suggest_json():
    """JSON list of articles matching a skill and the text typed so far (called by the support form's script)."""
    items = suggest(request.args.get("skill", ""), request.args.get("text", "")[:2000])
    return jsonify([{"id": a["id"], "title": a["title"], "skill": a["skill"], "snippet": a["snippet"],
                     "helped": a["helped"]} for a in items])


@bp.get("/help/<int:aid>")
@login_required
def article(aid):
    """Show one article with helped/not-helped counts, this user's own vote and up to 3 related articles.
    Side effect: a student opening it adds one to its view count."""
    a = load_article(aid)
    if g.user["role"] == "student":
        run("UPDATE articles SET views = views + 1 WHERE id = ?", aid)
    mine = get("SELECT helpful FROM article_feedback WHERE article_id = ? AND user_id = ?", aid, g.user["id"])
    related = [r for r in search(a["title"], a["skill"], limit=4) if r["id"] != aid][:3]
    return render_template("help_article.html", active="/help", a=a, mine=mine, related=related,
                           can_edit=g.user["role"] == "lead" or a["author_id"] == g.user["id"],
                           helped=get("SELECT COUNT(*) AS n FROM article_feedback WHERE article_id = ? AND helpful = 1", aid)["n"],
                           not_helped=get("SELECT COUNT(*) AS n FROM article_feedback WHERE article_id = ? AND helpful = 0", aid)["n"])


@bp.post("/help/<int:aid>/feedback")
@login_required
def feedback(aid):
    """Record whether the article helped (one vote per user per article; voting again replaces it).
    A student who says it didn't help is redirected to a new ticket with the skill and article filled in."""
    a = load_article(aid)
    helpful = 1 if request.form.get("helpful") == "1" else 0
    run("""INSERT INTO article_feedback (article_id, user_id, helpful, created_at) VALUES (?, ?, ?, ?)
           ON CONFLICT (article_id, user_id) DO UPDATE SET helpful = excluded.helpful, created_at = excluded.created_at""",
        aid, g.user["id"], helpful, now_iso())
    if helpful:
        flash("Glad that sorted it. Thanks for letting us know.", "ok")
        return redirect(f"/help/{aid}")
    if g.user["role"] == "student":
        flash("Sorry that didn’t fix it. Tell your tutor what happened and they’ll help.", "ok")
        return redirect(f"/support/new?skill={a['skill']}&article={aid}")
    return redirect(f"/help/{aid}")


def prefill():
    """New article from a shared issue fix or a ticket reply.
    ?issue=<id> uses the issue's title and fix, plus the first error text reported on it. ?ticket=<id> (only if the
    user may see that ticket) uses what the student was trying to do, their error and the latest staff reply."""
    v = dict(skill="", title="", symptoms="", body="", issue_id=None, ticket_id=None)
    issue_id, ticket_id = request.args.get("issue", type=int), request.args.get("ticket", type=int)
    if issue_id:
        i = get("SELECT * FROM issues WHERE id = ?", issue_id)
        if i:
            t = get("SELECT error_text FROM tickets WHERE issue_id = ? AND error_text != '' ORDER BY created_at LIMIT 1", issue_id)
            v.update(skill=i["skill"], title=i["title"], symptoms=(t or {}).get("error_text", ""), body=i["fix_text"] or "",
                     issue_id=issue_id)
    elif ticket_id:
        t = get("SELECT t.*, s.tutor_id FROM tickets t JOIN users s ON s.id = t.student_id WHERE t.id = ?", ticket_id)
        if t and can_see_ticket(g.user, t):
            reply = get("""SELECT m.body FROM ticket_messages m JOIN users u ON u.id = m.author_id
                           WHERE m.ticket_id = ? AND u.role != 'student' ORDER BY m.created_at DESC LIMIT 1""", ticket_id)
            v.update(skill=t["skill"], title=t["trying_to_do"][:120], symptoms=t["error_text"],
                     body=(reply or {}).get("body", ""), ticket_id=ticket_id)
    return v


def read_form():
    """Read and trim the article form fields. Returns (values, list of error messages)."""
    v = dict(skill=form("skill")[:80], title=form("title")[:160], symptoms=request.form.get("symptoms", "").strip()[:4000],
             body=request.form.get("body", "").strip()[:20000],
             issue_id=request.form.get("issue_id", type=int), ticket_id=request.form.get("ticket_id", type=int))
    errors = []
    if not v["skill"]:
        errors.append("Choose a skill.")
    if not v["title"]:
        errors.append("Add a title that describes the problem, e.g. “COPY fails on dates like 31/01/2024”.")
    if len(v["body"]) < 20:
        errors.append("Write out the fix (at least a sentence or two).")
    return v, errors


def article_form(v, errors=None, status=200, aid=None):
    """Render the new/edit article form with values `v`. Use status 400 when showing validation errors."""
    return render_template("help_form.html", active="/help", v=v, errors=errors or [], skills=all_skills(), aid=aid), status


@bp.get("/help/new")
@staff_only
def new():
    """Staff: show a blank article form, or one prefilled from an issue or ticket."""
    return article_form(prefill())


@bp.post("/help/new")
@staff_only
def create():
    """Staff: publish a new article (it is live straight away) and go to it. Remembers the issue/ticket it came from."""
    v, errors = read_form()
    if errors:
        return article_form(v, errors, 400)
    now = now_iso()
    aid = run("""INSERT INTO articles (skill, title, symptoms, body, issue_id, ticket_id, author_id, created_at, updated_at)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
              v["skill"], v["title"], v["symptoms"], v["body"], v["issue_id"], v["ticket_id"], g.user["id"], now, now).lastrowid
    flash("Published. Students will see it when they search, and as a suggestion before opening a ticket on this.", "ok")
    return redirect(f"/help/{aid}")


@bp.get("/help/<int:aid>/edit")
@staff_only
def edit(aid):
    """Author or lead: show the edit form for an article."""
    return article_form(load_article(aid, for_edit=True), aid=aid)


@bp.post("/help/<int:aid>/edit")
@staff_only
def update(aid):
    """Author or lead: save changes to an article."""
    load_article(aid, for_edit=True)
    v, errors = read_form()
    if errors:
        return article_form(v, errors, 400, aid)
    run("UPDATE articles SET skill = ?, title = ?, symptoms = ?, body = ?, updated_at = ? WHERE id = ?",
        v["skill"], v["title"], v["symptoms"], v["body"], now_iso(), aid)
    flash("Saved.", "ok")
    return redirect(f"/help/{aid}")


@bp.post("/help/<int:aid>/archive")
@staff_only
def archive(aid):
    """Author or lead: toggle an article between published and archived (archived ones are hidden from students)."""
    a = load_article(aid, for_edit=True)
    status = "published" if a["status"] == "archived" else "archived"
    run("UPDATE articles SET status = ?, updated_at = ? WHERE id = ?", status, now_iso(), aid)
    flash("Article restored." if status == "published" else "Archived. Students no longer see it.", "ok")
    return redirect(f"/help/{aid}")
