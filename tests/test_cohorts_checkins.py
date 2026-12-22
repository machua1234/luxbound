"""Several cohorts (switcher, copying, archiving, read-only) and weekly check-ins / ticket ratings.

Cohorts: the archived Cohort 8 from the seed is hidden until picked in the switcher; its students and staff can't
change anything and the rules skip it; Cohort 10 is copied from Cohort 9 with dates shifted and links rewritten;
archiving needs the name typed and can be undone; an old database without the new columns is upgraded.
Check-ins: one per week, low confidence or a contact request creates a tutor follow-up, two silent weeks do too
(closed by checking in), low ticket ratings go to the lead, the Thursday nudge goes once to active cohorts only,
and Trends includes both.

The `app` and `users` fixtures are imported from test_e2e. They are module-scoped, so this file gets its own fresh
temp database with the demo seed and its own signed-in clients. Tests share that database and run in file order.
Some tests sign in with `fresh` instead of `users`, so the cohort switcher choice
or the user's session doesn't leak into other tests.
"""
import sqlite3
from datetime import datetime, timedelta

from luxbound import db
from luxbound.checkins import week_of
from luxbound.db import all_, run
from luxbound.rules import run_rules
from luxbound.timeutil import EAT, parse, utcnow
from test_e2e import Client, app, local_in, q, text, user_id, users  # noqa: F401  (fixtures)


def fresh(app, email):
    """A new client signed in as `email`, separate from the shared `users` clients."""
    c = Client(app)
    c.login(email)
    return c


def cohort(name):
    """The cohort row with this name, or None."""
    return q("SELECT * FROM cohorts WHERE name = ?", name)


# ── Cohorts ─────────────────────────────────────────────────────────────────────────────
def test_archived_cohort_is_hidden_until_picked_in_the_switcher(app):
    """The lead's Students list shows Cohort 9 only, until Cohort 8 is picked in the switcher (then it shows the archive,
    read-only). Switching isn't audited, and clearing it goes back to active cohorts.
    """
    lead = fresh(app, "lead@luxdevhq.test")
    page = text(lead.get("/students"))
    assert "Achieng" in page and "Brian" not in page
    assert 'id="cohort-switch"' in page and "Cohort 8 (archived)" in page
    lead.post("/cohort/view", {"cohort": cohort("Cohort 8")["id"], "back": "/students"}, "/students")
    page = text(lead.get("/students"))
    assert "Brian" in page and "Achieng" not in page and "archived and read-only" in page
    # The switcher is a view preference, not an audited change.
    assert not q("SELECT 1 FROM audit_log WHERE action = 'lead.switch_cohort'")
    lead.post("/cohort/view", {"cohort": "", "back": "/students"}, "/students")
    assert "Brian" not in text(lead.get("/students"))


def test_archived_students_can_look_but_not_change_anything(app):
    """An archived student sees their record but can't raise tickets or check in."""
    brian = fresh(app, "brian@students.test")
    page = text(brian.get("/progress"))
    assert "Cohort 8 has finished" in page and "Weekly check-in" not in page
    before = q("SELECT COUNT(*) AS n FROM tickets")["n"]
    brian.post("/support/new", {"skill": "Excel", "trying_to_do": "Anything", "tried": "x"}, "/support/new")
    assert q("SELECT COUNT(*) AS n FROM tickets")["n"] == before
    brian.post("/checkin", {"confidence": "3"}, "/progress")
    assert not q("SELECT 1 FROM checkins WHERE student_id = ?", user_id("brian@students.test"))


def test_staff_cannot_change_archived_records_and_rules_skip_them(app, users):
    """The lead can't change an archived submission or add an assignment to an archived cohort, and even an outstanding
    past-due record there gets no overdue notice. The record is put back afterwards.
    """
    brian = user_id("brian@students.test")
    sub = q("SELECT s.* FROM submissions s WHERE student_id = ? LIMIT 1", brian)
    users["lead"].post(f"/submissions/{sub['id']}/status", {"status": "outstanding"}, "/students")
    assert q("SELECT status FROM submissions WHERE id = ?", sub["id"])["status"] == "approved"
    users["lead"].post("/assignments/new", {"cohort_id": cohort("Cohort 8")["id"], "code": "LATE", "title": "Late add",
                                            "kind": "assignment", "required": "1", "due_at": local_in(3)}, "/assignments/new")
    assert not q("SELECT 1 FROM assignments WHERE code = 'LATE'")
    # Even if a record says "outstanding" past its deadline, an archived cohort gets no notices.
    run("UPDATE submissions SET status = 'outstanding' WHERE id = ?", sub["id"])
    run_rules()
    assert not q("SELECT 1 FROM notifications WHERE user_id = ? AND kind = 'overdue'", brian)
    run("UPDATE submissions SET status = 'approved' WHERE id = ?", sub["id"])


def test_start_a_new_cohort_from_the_last_one(app, users):
    """Starting Cohort 10 from Cohort 9 copies every assignment and class, moves the first item to the chosen start date,
    keeps the gaps and time of day, and rewrites the Squad links. A second cohort with the same name (any case) is refused.
    """
    lead = users["lead"]
    assert "Start a new cohort" in text(lead.get("/admin/cohorts"))
    start = local_in(60)[:10]
    src = cohort("Cohort 9")
    lead.post("/admin/cohorts/new", {"name": "Cohort 10", "source_id": src["id"], "start": start, "classes": "1",
                                     "link_from": "cohort-9", "link_to": "cohort-10"}, "/admin/cohorts")
    c10 = cohort("Cohort 10")
    assert c10 and c10["status"] == "active"
    old = all_("SELECT * FROM assignments WHERE cohort_id = ? ORDER BY due_at", src["id"])
    new = all_("SELECT * FROM assignments WHERE cohort_id = ? ORDER BY due_at", c10["id"])
    assert len(new) == len(old) and q("SELECT COUNT(*) AS n FROM class_sessions WHERE cohort_id = ?", c10["id"])["n"] == 4
    firsts = [parse(x).astimezone(EAT) for x in (
        q("SELECT MIN(held_at) AS m FROM class_sessions WHERE cohort_id = ?", c10["id"])["m"], new[0]["due_at"])]
    assert min(firsts).strftime("%Y-%m-%d") == start
    gap = lambda rows: parse(rows[1]["due_at"]) - parse(rows[0]["due_at"])  # noqa: E731
    assert gap(new) == gap(old) and parse(new[0]["due_at"]).astimezone(EAT).hour == parse(old[0]["due_at"]).astimezone(EAT).hour
    assert all("cohort-10" in a["squad_url"] for a in new)
    # Names are unique.
    lead.post("/admin/cohorts/new", {"name": "cohort 10", "source_id": ""}, "/admin/cohorts")
    assert q("SELECT COUNT(*) AS n FROM cohorts WHERE name LIKE 'cohort 10'")["n"] == 1


def test_archive_needs_the_name_typed_and_can_be_undone(app, users):
    """Archiving only works with the exact name typed; tutors can't reopen; the lead can."""
    lead = users["lead"]
    c10 = cohort("Cohort 10")
    lead.post(f"/admin/cohorts/{c10['id']}/archive", {"confirm": "yes"}, "/admin/cohorts")
    assert cohort("Cohort 10")["status"] == "active"
    lead.post(f"/admin/cohorts/{c10['id']}/archive", {"confirm": "Cohort 10"}, "/admin/cohorts")
    assert cohort("Cohort 10")["status"] == "archived"
    assert users["david"].post(f"/admin/cohorts/{c10['id']}/reopen", {}, "/queue").status_code == 403
    lead.post(f"/admin/cohorts/{c10['id']}/reopen", {}, "/admin/cohorts")
    assert cohort("Cohort 10")["status"] == "active"


def test_old_databases_get_the_new_cohort_columns(tmp_path, monkeypatch):
    """A database made before cohort archiving (no `status` column) is migrated on first use, and existing cohorts are
    active. Uses its own temp file, not the shared app database.
    """
    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    # The cohorts table as it was before the status column existed.
    c.execute("CREATE TABLE cohorts (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, created_at TEXT NOT NULL)")
    c.execute("INSERT INTO cohorts (name, created_at) VALUES ('Cohort 7', '2026-01-01T00:00:00.000Z')")
    c.commit()
    c.close()
    monkeypatch.setenv("DB_PATH", str(path))
    try:
        assert db.get("SELECT status FROM cohorts WHERE name = 'Cohort 7'")["status"] == "active"
    finally:
        db.close()


# ── Weekly check-ins ────────────────────────────────────────────────────────────────────
def test_check_in_card_and_low_confidence_reaches_the_tutor(app, users):
    """The check-in card shows on My Progress. Confidence 4 creates nothing; changing it to 1 the same week updates the
    one check-in and gives the tutor a follow-up with the blocker, shown on the record and Students list. Staff can't
    check in.
    """
    assert "This week’s check-in" in text(users["achieng"].get("/progress"))
    faith = fresh(app, "faith@students.test")
    assert "How confident do you feel" in text(faith.get("/progress"))
    fid = user_id("faith@students.test")
    faith.post("/checkin", {"confidence": "4", "hours": "6–10 hours", "back": "/progress"}, "/progress")
    week = week_of(utcnow())
    assert q("SELECT confidence FROM checkins WHERE student_id = ? AND week = ?", fid, week)["confidence"] == 4
    assert not q("SELECT 1 FROM followups WHERE kind = 'checkin_low' AND student_id = ?", fid)
    faith.post("/checkin", {"confidence": "1", "blockers": "Laptop died, using a phone", "back": "/checkin"}, "/checkin")
    assert q("SELECT COUNT(*) AS n FROM checkins WHERE student_id = ? AND week = ?", fid, week)["n"] == 1, "one per week, updated in place"
    f = q("SELECT * FROM followups WHERE kind = 'checkin_low' AND student_id = ?", fid)
    assert f and f["owner_id"] == user_id("david@luxdevhq.test") and "Laptop died" in f["next_action"]
    assert "Laptop died" in text(users["david"].get(f"/students/{fid}"))
    assert "Check-in" in text(users["david"].get("/students"))
    # Staff can't check in, and other tutors can't see it.
    assert users["david"].post("/checkin", {"confidence": "3"}, "/queue").status_code == 403


def test_asking_for_contact_is_flagged_even_when_confident(app, users):
    """Kevin's seeded check-in asks for contact, which creates a follow-up whatever the confidence."""
    kevin = user_id("kevin@students.test")
    f = q("SELECT * FROM followups WHERE kind = 'checkin_low' AND student_id = ?", kevin)
    assert f and "get in touch" in f["next_action"]
    assert "Asked for contact" in text(users["david"].get(f"/students/{kevin}"))


def test_two_silent_weeks_flag_the_tutor_and_checking_in_closes_it(app):
    """Mercy (seeded with no check-ins) has a silent-weeks follow-up for her tutor; checking in closes it."""
    mercy = user_id("mercy@students.test")
    f = q("SELECT * FROM followups WHERE kind = 'checkin_silent' AND student_id = ? AND status = 'open'", mercy)
    assert f and f["owner_id"] == user_id("wanjiru@luxdevhq.test")
    fresh(app, "mercy@students.test").post("/checkin", {"confidence": "3"}, "/progress")
    assert q("SELECT status FROM followups WHERE id = ?", f["id"])["status"] == "done"


def test_ticket_rating_low_scores_go_to_the_lead(app, users):
    """Only the ticket's student can rate it, and only once (a second rating is ignored). A 2 creates a follow-up for the
    lead; the tutor sees the rating on the ticket and Workload shows ratings.
    """
    t = q("""SELECT t.* FROM tickets t JOIN users u ON u.id = t.student_id WHERE u.email = 'achieng@students.test'
             AND t.status = 'resolved' AND t.first_reply_at IS NOT NULL""")
    page = text(users["achieng"].get(f"/support/{t['id']}"))
    assert "How helpful was the support" in page
    assert users["kevin"].post(f"/support/{t['id']}/rate", {"rating": "1"}, "/progress").status_code == 404
    users["achieng"].post(f"/support/{t['id']}/rate", {"rating": "2", "comment": "The fix didn’t explain why"}, "/progress")
    users["achieng"].post(f"/support/{t['id']}/rate", {"rating": "5"}, "/progress")
    assert q("SELECT rating FROM ticket_feedback WHERE ticket_id = ?", t["id"])["rating"] == 2
    f = q("SELECT * FROM followups WHERE kind = 'ticket_feedback' AND ticket_id = ?", t["id"])
    assert f and f["owner_id"] == user_id("lead@luxdevhq.test")
    assert "rated the help" in text(users["david"].get(f"/support/{t['id']}"))
    assert "Student rating" in text(users["lead"].get("/workload"))


def test_thursday_nudge_once_per_week_and_not_for_archived_cohorts(app):
    """Running the rules twice on next week's Thursday after 16:00 EAT asks each active student once, and no one in the
    archived cohort.
    """
    local = utcnow().astimezone(EAT)
    # Monday of this week + 10 days = next week's Thursday, at 17:00 EAT (after the 16:00 nudge time).
    next_thursday = (local - timedelta(days=local.weekday()) + timedelta(days=10)).replace(hour=17, minute=0)
    run_rules(at=next_thursday)
    run_rules(at=next_thursday + timedelta(hours=2))
    week = week_of(next_thursday)
    asked = all_("SELECT user_id FROM notifications WHERE dedupe_key LIKE ?", f"checkin-ask:{week}:%")
    ids = [a["user_id"] for a in asked]
    n_active = q("""SELECT COUNT(*) AS n FROM users u JOIN cohorts c ON c.id = u.cohort_id
                    WHERE u.role = 'student' AND u.active = 1 AND c.status = 'active'""")["n"]
    assert len(ids) == len(set(ids)) == n_active
    assert user_id("brian@students.test") not in ids


def test_trends_include_check_ins_and_ratings(app, users):
    """Trends has check-in and rating sections, and the CSV has their columns."""
    page = text(users["lead"].get("/trends"))
    assert "Weekly check-ins" in page and "How students rated ticket help" in page
    csv_ = text(users["lead"].get("/trends.csv"))
    assert "Average confidence" in csv_.splitlines()[0]


def test_overview_late_follow_ups_only_show_the_chosen_cohort(app, users):
    """A late follow-up for another cohort's student doesn't appear on this cohort's Overview."""
    c9, c10 = cohort("Cohort 9"), cohort("Cohort 10")
    peter = user_id("peter@students.test")
    run("UPDATE users SET cohort_id = ? WHERE id = ?", c10["id"], peter)
    run("""INSERT INTO followups (kind, owner_id, student_id, next_action, due_at, created_at)
           VALUES ('catch_up', ?, ?, 'Late follow-up for Cohort 10 only', '2020-01-01T00:00:00.000Z', '2020-01-01T00:00:00.000Z')""",
        user_id("lead@luxdevhq.test"), peter)
    assert "Late follow-up for Cohort 10 only" not in text(users["lead"].get(f"/overview?cohort={c9['id']}"))
    assert "Late follow-up for Cohort 10 only" in text(users["lead"].get(f"/overview?cohort={c10['id']}"))
