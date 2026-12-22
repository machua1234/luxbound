"""Running several cohorts at once: which ones are active, which one a staff member is looking at,
starting a new cohort from an earlier one, and archiving a finished cohort (read-only, no more reminders).

- `load_view` and `guard_staff_writes` are registered as before_request hooks in luxbound/__init__.py, so they run on
  every request. `load_view` sets g.cohort / g.cohorts / g.cohort_archived from the user and the "lp_cohort" cookie
  (staff pick a cohort in the header switcher). `guard_staff_writes` blocks staff POSTs that would change an archived
  cohort's records.
- Staff list pages call `view_ids` / `in_view_sql` to limit queries to the cohort(s) in view.
- The lead's Admin → Cohorts pages (views/lead.py) call `archive`, `reopen`, `copy_cohort` and `suggest_name`.
- ARCHIVED is a SQL subquery that background jobs (rules, digests, check-ins) use to skip archived cohorts.
"""
import re
from datetime import datetime, timedelta

from flask import g, request

from .db import all_, get, run, tx
from .timeutil import EAT, iso, now_iso, parse

COOKIE = "lp_cohort"  # holds the cohort id picked in the staff switcher; unset or invalid means "all active cohorts"
ARCHIVED = "(SELECT id FROM cohorts WHERE status = 'archived')"  # for rules, digests and other background work


def all_cohorts() -> list[dict]:
    """Every cohort with counts (active students, assignments, classes) and first/last deadline. Active ones first,
    newest first. Used by the Admin → Cohorts list."""
    return all_("""SELECT c.*,
                     (SELECT COUNT(*) FROM users u WHERE u.cohort_id = c.id AND u.role = 'student' AND u.active = 1) AS students,
                     (SELECT COUNT(*) FROM assignments a WHERE a.cohort_id = c.id) AS assignments,
                     (SELECT COUNT(*) FROM class_sessions s WHERE s.cohort_id = c.id) AS classes,
                     (SELECT MIN(due_at) FROM assignments a WHERE a.cohort_id = c.id) AS first_due,
                     (SELECT MAX(due_at) FROM assignments a WHERE a.cohort_id = c.id) AS last_due
                   FROM cohorts c ORDER BY c.status = 'archived', c.id DESC""")


def active_cohorts() -> list[dict]:
    """Cohorts that are not archived, newest first."""
    return all_("SELECT * FROM cohorts WHERE status = 'active' ORDER BY id DESC")


def latest_active():
    """The newest active cohort, or None."""
    return get("SELECT * FROM cohorts WHERE status = 'active' ORDER BY id DESC LIMIT 1")


def get_cohort(cohort_id):
    """One cohort row by id, or None (also None for an empty id)."""
    return get("SELECT * FROM cohorts WHERE id = ?", cohort_id) if cohort_id else None


def is_archived(cohort_id) -> bool:
    """True if this cohort exists and has been archived."""
    c = get_cohort(cohort_id)
    return bool(c and c["status"] == "archived")


# ── Which cohort a staff member is looking at (a cookie; "all active cohorts" when unset) ──

def load_view():
    """before_request hook: work out which cohort(s) the signed-in user is looking at and store it on `g`.
    Students always see their own cohort (g.student_cohort, plus g.cohort_archived for the read-only banner).
    Staff get every cohort in g.cohorts for the switcher, and g.cohort is the one in the cookie, if it still exists."""
    g.cohort = None
    g.cohorts = []
    g.cohort_archived = False
    user = g.get("user")
    if not user:
        return
    if user["role"] == "student":
        c = get_cohort(user.get("cohort_id"))
        g.cohort_archived = bool(c and c["status"] == "archived")
        g.student_cohort = c
        return
    g.cohorts = all_("SELECT * FROM cohorts ORDER BY status = 'archived', id DESC")
    wanted = request.cookies.get(COOKIE, "")
    if wanted.isdigit():
        g.cohort = next((c for c in g.cohorts if c["id"] == int(wanted)), None)


def view_ids() -> list[int]:
    """Cohorts shown in staff lists: the one picked in the switcher, otherwise every active cohort."""
    if g.get("cohort"):
        return [g.cohort["id"]]
    return [c["id"] for c in (g.get("cohorts") or active_cohorts()) if c["status"] == "active"]


def in_view_sql(column: str) -> tuple[str, list]:
    """A SQL condition and its parameters limiting `column` (a cohort_id column) to the cohorts in view.
    Gives "1 = 0" (matches nothing) when no cohort is in view, so callers can always add it to a WHERE clause."""
    ids = view_ids()
    if not ids:
        return "1 = 0", []
    return f"{column} IN ({','.join('?' * len(ids))})", ids


def default_cohort_id(requested=None):
    """For pages that show one cohort: the one asked for, else the switcher's, else the newest active one."""
    if requested and get_cohort(requested):
        return requested
    if g.get("cohort"):
        return g.cohort["id"]
    c = latest_active() or get("SELECT * FROM cohorts ORDER BY id DESC LIMIT 1")
    return c["id"] if c else None


# ── Archiving ───────────────────────────────────────────────────────────────────────────

def archive(cohort_id, actor, at=None):
    """Finished: read-only for students and staff, no reminders or flags. Open follow-ups are closed and
    upcoming office hours cancelled. Students can still sign in and see their record.
    Lead only (called from views/lead.py). Returns (follow-ups closed, bookings cancelled).
    Both updates run in one transaction. No notices are sent for the bookings cancelled here."""
    now = iso(at) if at else now_iso()
    with tx():
        run("UPDATE cohorts SET status = 'archived', archived_at = ? WHERE id = ?", now, cohort_id)
        # Close every open follow-up for this cohort's students, and cancel their bookings for slots still to come.
        closed = run("""UPDATE followups SET status = 'done', done_at = ?, done_note = 'Cohort archived'
                        WHERE status = 'open' AND student_id IN (SELECT id FROM users WHERE cohort_id = ?)""",
                     now, cohort_id).rowcount
        cancelled = run("""UPDATE bookings SET status = 'cancelled', cancelled_at = ?, cancelled_by = ?,
                           cancel_reason = 'The cohort has finished'
                           WHERE status = 'booked' AND student_id IN (SELECT id FROM users WHERE cohort_id = ?)
                           AND slot_id IN (SELECT id FROM office_slots WHERE starts_at > ?)""",
                        now, actor["id"], cohort_id, now).rowcount
    return closed, cancelled


def reopen(cohort_id):
    """Make an archived cohort active again (lead only). Closed follow-ups and cancelled bookings stay as they are."""
    run("UPDATE cohorts SET status = 'active', archived_at = NULL WHERE id = ?", cohort_id)


# ── Starting a new cohort from an earlier one ───────────────────────────────────────────

def first_date(cohort_id):
    """The first deadline or live class, in EAT, which the new start date lines up with."""
    # Earliest of (first assignment due date, first class), across both tables.
    row = get("""SELECT MIN(x) AS first FROM (SELECT MIN(due_at) AS x FROM assignments WHERE cohort_id = ?
                 UNION ALL SELECT MIN(held_at) FROM class_sessions WHERE cohort_id = ?)""", cohort_id, cohort_id)
    return parse(row["first"]).astimezone(EAT) if row and row["first"] else None


def copy_cohort(source_id, name, start_day: str, include_classes=True, link_from="", link_to=""):
    """Create `name` with the source cohort's assignments (and live classes) moved so the first one falls on
    `start_day` (YYYY-MM-DD). Times of day and the gaps between items stay the same. Returns (id, assignments, classes)."""
    name = (name or "").strip()
    if not name:
        raise ValueError("Give the new cohort a name.")
    if get("SELECT 1 FROM cohorts WHERE name = ? COLLATE NOCASE", name):
        raise ValueError(f"There is already a cohort called {name}.")
    source = get_cohort(source_id)
    if not source:
        raise ValueError("Choose the cohort to copy.")
    try:
        start = datetime.strptime(start_day or "", "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("Choose the date of the first deadline or live class.") from None
    first = first_date(source_id)
    # Move everything by a whole number of days, so each item keeps its time of day and weekday spacing.
    shift = timedelta(days=(start - first.date()).days) if first else timedelta(0)

    def link(url):
        """Optionally rewrite Squad links, e.g. replace the old cohort's URL part with the new one's."""
        return url.replace(link_from, link_to) if url and link_from else (url or "")

    def moved(value):
        """A stored ISO time moved by `shift`."""
        return iso(parse(value) + shift)

    # One transaction: the new cohort and all its copied items appear together or not at all.
    # Students, submissions and attendance are not copied.
    with tx():
        cid = run("INSERT INTO cohorts (name, created_at) VALUES (?, ?)", name, now_iso()).lastrowid
        n_a = 0
        for a in all_("SELECT * FROM assignments WHERE cohort_id = ? ORDER BY due_at", source_id):
            run("""INSERT INTO assignments (cohort_id, code, title, week, kind, skill, required, due_at, squad_url,
                   deliverables, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                cid, a["code"], a["title"], a["week"], a["kind"], a["skill"], a["required"], moved(a["due_at"]),
                link(a["squad_url"]), a["deliverables"], now_iso())
            n_a += 1
        n_c = 0
        if include_classes:
            for s in all_("SELECT * FROM class_sessions WHERE cohort_id = ? ORDER BY held_at", source_id):
                run("""INSERT INTO class_sessions (cohort_id, code, title, held_at, squad_url, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""", cid, s["code"], s["title"], moved(s["held_at"]), link(s["squad_url"]), now_iso())
                n_c += 1
    return cid, n_a, n_c


def suggest_name(source_name: str) -> str:
    """Suggest the next cohort's name by adding one to a trailing number ("Cohort 9" -> "Cohort 10"); "" if none."""
    m = re.search(r"(\d+)\s*$", source_name or "")
    return re.sub(r"\d+\s*$", str(int(m.group(1)) + 1), source_name) if m else ""


# ── Archived cohorts are read-only for staff too ────────────────────────────────────────

def _cohort_of_write():
    """Which cohort a staff POST would change, from the URL or the form. None when it doesn't touch one."""
    # Map each staff write endpoint to the cohort it affects. Endpoints not listed here are not guarded.
    ep, args = request.endpoint or "", request.view_args or {}
    if ep in ("staff.submission_status", "staff.revision", "staff.extension"):
        row = get("SELECT a.cohort_id FROM submissions s JOIN assignments a ON a.id = s.assignment_id WHERE s.id = ?",
                  args.get("sub_id"))
    elif ep in ("staff.bulk", "manage.assignment_update"):
        row = get("SELECT cohort_id FROM assignments WHERE id = ?", args.get("aid"))
    elif ep in ("staff.plan_create", "staff.set_tutor"):
        row = get("SELECT cohort_id FROM users WHERE id = ?", args.get("student_id"))
    elif ep in ("manage.assignment_create", "manage.student_create"):
        row = {"cohort_id": request.form.get("cohort_id", type=int)}
    else:
        return None
    return get_cohort(row["cohort_id"]) if row else None


def guard_staff_writes():
    """before_request hook: refuse a staff POST that would change an archived cohort's records.
    Flashes an error and redirects back to the page they came from (only if it is on this site, else home).
    Returning None lets the request continue."""
    user = g.get("user")
    if request.method != "POST" or not user or user["role"] == "student":
        return None
    c = _cohort_of_write()
    if c and c["status"] == "archived":
        from flask import flash, redirect
        flash(f"{c['name']} is archived, so its records can’t be changed. Reopen it in Admin → Cohorts first.", "error")
        ref = request.referrer or ""
        return redirect(ref if ref.startswith(request.host_url) else "/")
    return None
