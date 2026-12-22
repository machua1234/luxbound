"""Help articles, attendance from Squad, and security hardening (rate limits, audit log, backups, readiness).

Covers: help article search and the suggestions shown on the support form, writing articles from a recurring issue,
"didn't help" leading to a ticket; the missed-classes rule, tutors marking attendance and the Squad attendance
import; sign-in and reset rate limits, signing out other devices, the audit log, security headers, backups and the
production readiness check.

The `app` and `users` fixtures are imported from test_e2e. They are module-scoped, so this file gets its own fresh
temp database with the demo seed and its own signed-in clients. Tests share that database and run in file order.
"""
import os
from datetime import datetime, timezone

from luxbound import backup as backup_mod
from luxbound.db import all_, run
from luxbound.kb import suggest
from luxbound.rules import run_rules
from luxbound.security import readiness
from test_e2e import Client, app, local_in, q, text, user_id, users  # noqa: F401  (fixtures)


def upload_csv(client, path, csv_text, fields, frm="/admin"):
    """Upload `csv_text` as a CSV file to an admin import form, with extra form fields."""
    return client.upload(path, fields, frm, files={"file": (csv_text.encode(), "file.csv", "text/csv")})


# ── Knowledge base ──────────────────────────────────────────────────────────────────────
def test_search_and_suggestions_match_errors(app, users):
    """Searching by an error message finds the matching seeded article (and not unrelated ones), the suggest endpoint
    ranks the right article first, unrelated text suggests nothing, and the support form has the suggestions box.
    """
    page = text(users["achieng"].get("/help?q=" + 'ERROR: syntax error at or near "WITH"'))
    assert "Chaining CTEs" in page and "pip install" not in page
    hits = users["achieng"].get("/help/suggest?skill=Python&text=pip%20install%20externally-managed-environment").get_json()
    assert hits and hits[0]["title"].startswith("pip install fails")
    assert suggest("Power BI", "my dashboard colours look wrong") == []
    form = text(users["achieng"].get("/support/new"))
    assert "Before you send" in form and 'id="kb-list"' in form


def test_staff_write_articles_from_issues_and_students_cannot(app, users):
    """A tutor writes an article from a recurring issue (pre-filled from it); students can't. Invalid forms are rejected.
    The new article is linked from the issue and suggested for the same error. Only the author or the lead can edit it,
    and archiving hides it from students and suggestions until it is restored.
    """
    issue = q("SELECT * FROM issues LIMIT 1")
    pre = text(users["david"].get(f"/help/new?issue={issue['id']}"))
    assert issue["skill"] in pre and issue["title"] in pre
    assert users["achieng"].get("/help/new").status_code == 403

    bad = users["david"].post("/help/new", {"skill": "", "title": "", "body": "x"}, "/help/new")
    assert bad.status_code == 400 and "Please fix" in text(bad)
    r = users["david"].post("/help/new", {
        "skill": "PostgreSQL imports", "title": "COPY fails on dates like 31/01/2024",
        "symptoms": 'ERROR:  invalid input syntax for type date: "31/01/2024"',
        "body": "Run SET datestyle = 'ISO, DMY'; before \\copy, or convert the column with to_date(order_date, 'DD/MM/YYYY').",
        "issue_id": issue["id"]}, "/help/new")
    assert r.status_code == 302
    aid = q("SELECT id FROM articles WHERE title LIKE 'COPY fails%'")["id"]
    assert f"/help/{aid}" in text(users["david"].get(f"/issues/{issue['id']}"))
    hits = suggest("PostgreSQL imports", 'ERROR:  invalid input syntax for type date: "31/01/2024"')
    assert hits and hits[0]["id"] == aid

    # Only the author or the lead can edit; archiving hides it from students.
    assert users["wanjiru"].get(f"/help/{aid}/edit").status_code == 403
    assert users["lead"].get(f"/help/{aid}/edit").status_code == 200
    users["david"].post(f"/help/{aid}/archive", {}, f"/help/{aid}")
    assert users["achieng"].get(f"/help/{aid}").status_code == 404
    assert not any(a["id"] == aid for a in suggest("PostgreSQL imports", "invalid input syntax for type date"))
    users["david"].post(f"/help/{aid}/archive", {}, f"/help/{aid}")
    assert users["achieng"].get(f"/help/{aid}").status_code == 200


def test_not_helpful_leads_to_a_ticket_that_mentions_the_article(app, users):
    """Marking an article "not helpful" sends the student to the support form linked to the article, and the ticket notes
    that they already read it. Changing their vote to helpful updates the same feedback row.
    """
    a = q("SELECT * FROM articles WHERE skill = 'Python'")
    r = users["kevin"].post(f"/help/{a['id']}/feedback", {"helpful": "0"}, f"/help/{a['id']}")
    assert r.status_code == 302 and f"article={a['id']}" in r.headers["Location"]
    assert "already tried" in text(users["kevin"].get(r.headers["Location"]))
    users["kevin"].upload("/support", {"skill": "Python", "trying_to_do": "pip install pandas",
                                       "tried": "Followed the venv steps", "article_id": a["id"]}, "/support/new")
    t = q("SELECT * FROM tickets WHERE student_id = ? ORDER BY id DESC LIMIT 1", user_id("kevin@students.test"))
    assert a["title"] in t["tried"]

    users["kevin"].post(f"/help/{a['id']}/feedback", {"helpful": "1"}, f"/help/{a['id']}")
    assert q("SELECT helpful FROM article_feedback WHERE article_id = ? AND user_id = ?", a["id"], user_id("kevin@students.test"))["helpful"] == 1


# ── Attendance ──────────────────────────────────────────────────────────────────────────
def test_two_missed_classes_flag_the_tutor_and_tell_the_student(app, users):
    """From the seed, Mercy missed two live classes in a row: her tutor gets a check-in follow-up and she gets a notice;
    Samuel (one miss) doesn't. Re-running the rules adds nothing, and her record shows a 50% attendance rate.
    """
    mercy, wanjiru = user_id("mercy@students.test"), user_id("wanjiru@luxdevhq.test")
    f = q("SELECT * FROM followups WHERE kind = 'attendance' AND student_id = ? AND status = 'open'", mercy)
    assert f and f["owner_id"] == wanjiru and "2 live classes in a row" in f["next_action"]
    assert q("SELECT 1 FROM notifications WHERE user_id = ? AND kind = 'attendance'", mercy)
    assert not q("SELECT 1 FROM followups WHERE kind = 'attendance' AND student_id = ?", user_id("samuel@students.test"))
    assert run_rules()["attendanceFlags"] == 0  # once per run of absences
    assert "50%" in text(users["wanjiru"].get(f"/students/{mercy}"))


def test_tutor_marks_attendance_and_attending_closes_the_check_in(app, users):
    """The lead adds a class; Wanjiru marks her students. A mark for another tutor's student is ignored. Mercy attending
    closes her missed-classes follow-up, and the class appears on her timeline. Students can't open attendance.
    """
    lead, mercy, grace = users["lead"], user_id("mercy@students.test"), user_id("grace@students.test")
    cohort = q("SELECT id FROM cohorts WHERE name = 'Cohort 9'")["id"]
    lead.post("/attendance/new", {"cohort_id": cohort, "code": "w12 live", "title": "Week 12 live class",
                                  "held_at": local_in(-2, "18:00")}, "/attendance")
    s = q("SELECT * FROM class_sessions WHERE code = 'W12-LIVE'")
    assert s
    kevin = user_id("kevin@students.test")  # David's student
    users["wanjiru"].post(f"/attendance/{s['id']}", {f"st_{mercy}": "present", f"st_{grace}": "late", f"st_{kevin}": "absent"},
                          f"/attendance/{s['id']}")
    assert q("SELECT status, source FROM attendance WHERE session_id = ? AND student_id = ?", s["id"], mercy) == {"status": "present", "source": "tutor"}
    assert not q("SELECT 1 FROM attendance WHERE session_id = ? AND student_id = ?", s["id"], kevin)  # not hers
    assert not q("SELECT 1 FROM followups WHERE kind = 'attendance' AND student_id = ? AND status = 'open'", mercy)
    assert "Week 12 live class" in text(users["wanjiru"].get(f"/students/{mercy}/timeline?show=attendance"))
    assert users["achieng"].get("/attendance").status_code == 403


def test_squad_attendance_import(app, users):
    """The Squad attendance CSV creates missing classes, records marks, and with "students not listed were absent" marks
    everyone else absent. It doesn't overwrite a tutor's mark, skips unknown emails and bad statuses, and Samuel's new
    absences flag him.
    """
    lead = users["lead"]
    cohort = q("SELECT id FROM cohorts WHERE name = 'Cohort 9'")["id"]
    w12_date, w13_date = local_in(-2, "18:00").replace("T", " "), local_in(-1, "18:00").replace("T", " ")
    # Rows: two valid marks, an unknown email and a bad status (the last two are skipped).
    csv_text = ("email,session_code,session_date,session_title,status\n"
                f"achieng@students.test,W13-LIVE,{w13_date},Week 13 live class,present\n"
                f"mercy@students.test,W12-LIVE,{w12_date},Week 12 live class,absent\n"
                f"nobody@students.test,W13-LIVE,{w13_date},Week 13 live class,present\n"
                "faith@students.test,W13-LIVE,,,maybe\n")
    r = upload_csv(lead, "/admin/import/attendance", csv_text, {"cohort_id": cohort, "absent_missing": "1"})
    assert r.status_code == 302
    s13 = q("SELECT * FROM class_sessions WHERE code = 'W13-LIVE'")
    assert s13 and s13["title"] == "Week 13 live class"
    marks = {r["student_id"]: r["status"] for r in all_("SELECT * FROM attendance WHERE session_id = ?", s13["id"])}
    assert marks[user_id("achieng@students.test")] == "present"
    assert marks[user_id("samuel@students.test")] == "absent"  # not listed → absent
    # The tutor marked Mercy present for W12: the import doesn't overwrite that.
    w12 = q("SELECT id FROM class_sessions WHERE code = 'W12-LIVE'")["id"]
    assert q("SELECT status FROM attendance WHERE session_id = ? AND student_id = ?", w12, user_id("mercy@students.test"))["status"] == "present"
    assert "2 rows skipped" in text(lead.get("/admin"))
    # Samuel: absent W11 (seed), then marked absent for W12 and W13 as he isn't listed → flagged.
    assert q("SELECT 1 FROM followups WHERE kind = 'attendance' AND student_id = ?", user_id("samuel@students.test"))


# ── Security ────────────────────────────────────────────────────────────────────────────
def test_login_is_rate_limited_per_email(app):
    """After 5 failed sign-ins for one email, even the right password gets a 429 with Retry-After. Other accounts still
    work. Failures and the block are in the audit log.
    """
    c = Client(app)
    for _ in range(5):
        r = c.post("/login", {"email": "daniel@students.test", "password": "wrong"}, "/login")
        assert r.status_code == 302
    r = c.post("/login", {"email": "daniel@students.test", "password": "luxdev123"}, "/login")
    assert r.status_code == 429 and "Too many sign-in attempts" in text(r) and r.headers["Retry-After"]
    Client(app).login("faith@students.test")  # other accounts unaffected
    assert q("SELECT COUNT(*) AS n FROM audit_log WHERE action = 'auth.login_failed' AND target = 'daniel@students.test'")["n"] == 5
    assert q("SELECT 1 FROM audit_log WHERE action = 'auth.login_blocked'")
    # Clear the limiter so later tests can sign in as Daniel.
    run("DELETE FROM login_attempts")


def test_password_reset_requests_are_limited(app):
    """Five reset requests in a row for one email send only three emails."""
    c = Client(app)
    before = q("SELECT COUNT(*) AS n FROM outbox WHERE to_email = 'ian@students.test'")["n"]
    for _ in range(5):
        assert c.post("/forgot", {"email": "ian@students.test"}, "/forgot").status_code == 302
    assert q("SELECT COUNT(*) AS n FROM outbox WHERE to_email = 'ian@students.test'")["n"] == before + 3


def test_setting_a_password_from_a_link_signs_out_other_devices(app):
    """Setting a password from a reset link signs the user in and signs out their other sessions."""
    from luxbound.auth import issue_token
    other = Client(app)
    other.login("daniel@students.test")
    token = issue_token(user_id("daniel@students.test"), "reset", 1)
    fresh = Client(app)
    r = fresh.c.post("/set-password", data={"_csrf": fresh.csrf(f"/set-password?token={token}"), "token": token,
                                            "password": "brand-new-pass"})
    assert r.status_code == 302
    assert other.get("/progress").status_code == 302
    assert fresh.get("/progress").status_code == 200


def test_staff_changes_are_audited_without_secrets(app, users):
    """Staff status changes and password changes are in the audit log with no passwords in the details, and students'
    own actions aren't logged as staff changes. The lead can search and download the log; tutors can't open it.
    """
    sid = q("""SELECT s.id FROM submissions s JOIN users u ON u.id = s.student_id
               WHERE u.email = 'achieng@students.test' LIMIT 1""")["id"]
    users["david"].post(f"/submissions/{sid}/status", {"status": "awaiting_review"}, f"/progress/{sid}")
    row = q("SELECT * FROM audit_log WHERE action = 'staff.submission_status' ORDER BY id DESC LIMIT 1")
    assert row and row["actor_id"] == user_id("david@luxdevhq.test") and "awaiting_review" in row["detail"]
    users["grace"].post("/account/password", {"current": "luxdev123", "new": "secret-value-1", "confirm": "secret-value-1"}, "/account")
    assert q("SELECT 1 FROM audit_log WHERE action = 'account.password_changed'")
    assert not q("SELECT 1 FROM audit_log WHERE detail LIKE '%secret-value-1%' OR detail LIKE '%luxdev123%'")
    # Students' own actions aren't logged as staff changes.
    assert not q("SELECT 1 FROM audit_log l JOIN users u ON u.id = l.actor_id WHERE u.role = 'student' AND l.action NOT LIKE 'auth.%' AND l.action NOT LIKE 'account.%'")

    page = text(users["lead"].get("/admin/audit?q=submission_status"))
    assert "staff.submission_status" in page
    csv_r = users["lead"].get("/admin/audit?format=csv")
    assert csv_r.mimetype == "text/csv" and "staff.submission_status" in csv_r.get_data(as_text=True)
    assert users["david"].get("/admin/audit").status_code == 403


def test_security_headers(app, users):
    """Pages are sent with a CSP that forbids framing, no-store caching and X-Frame-Options: DENY."""
    r = users["achieng"].get("/progress")
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["Cache-Control"] == "no-store"
    assert r.headers["X-Frame-Options"] == "DENY"


def test_backups_are_kept_and_pruned(app, users, monkeypatch):
    """With BACKUP_KEEP=2, three backups leave the newest two. Files are owner-only (600) and are real SQLite copies.
    Tutors can't make backups.
    """
    monkeypatch.setenv("BACKUP_KEEP", "2")
    for minute in range(3):
        # Give each backup a different timestamp so they get different file names.
        monkeypatch.setattr(backup_mod, "utcnow", lambda m=minute: datetime(2030, 1, 1, 0, m, tzinfo=timezone.utc))
        users["lead"].post("/admin/backup", {}, "/admin/readiness")
    items = backup_mod.list_backups()
    assert len(items) == 2
    assert all(oct(os.stat(b["path"]).st_mode)[-3:] == "600" for b in items)
    import sqlite3
    with sqlite3.connect(items[0]["path"]) as c:
        assert c.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 5
    assert users["david"].post("/admin/backup", {}, "/queue").status_code == 403


def test_nightly_backup_runs_once_a_day_after_2am(app, monkeypatch, tmp_path):
    """The nightly backup waits until 02:00 EAT and then runs once that day."""
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "nightly"))
    early = datetime(2030, 2, 1, 22, 30, tzinfo=timezone.utc)   # 01:30 EAT on 2 Feb
    later = datetime(2030, 2, 1, 23, 30, tzinfo=timezone.utc)   # 02:30 EAT
    monkeypatch.setattr(backup_mod, "utcnow", lambda: later)
    assert backup_mod.maybe_nightly(early) is None
    assert backup_mod.maybe_nightly(later) is not None
    assert backup_mod.maybe_nightly(later) is None
    assert len(backup_mod.list_backups()) == 1


def test_readiness_flags_the_demo_setup(app, users):
    """The readiness check fails the demo setup (demo accounts, no SESSION_SECRET), and the lead's page says so with a
    "Back up now" button. Students get 403.
    """
    checks = {title: level for level, title, _ in readiness(check_demo_passwords=False)}
    assert checks["No demo accounts in the database"] == "fail"
    assert checks["SESSION_SECRET is set (32+ characters)"] == "fail"
    page = text(users["lead"].get("/admin/readiness"))
    assert "must be fixed" in page and "Back up now" in page
    assert users["achieng"].get("/admin/readiness").status_code == 403
