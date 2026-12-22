"""Help articles, attendance from Squad, and security hardening (rate limits, audit log, backups, readiness)."""
import os
from datetime import datetime, timezone

from luxbound import backup as backup_mod
from luxbound.db import all_, run
from luxbound.kb import suggest
from luxbound.rules import run_rules
from luxbound.security import readiness
from test_e2e import Client, app, local_in, q, text, user_id, users  # noqa: F401  (fixtures)


def upload_csv(client, path, csv_text, fields, frm="/admin"):
    return client.upload(path, fields, frm, files={"file": (csv_text.encode(), "file.csv", "text/csv")})


# ── Knowledge base ──────────────────────────────────────────────────────────────────────
def test_search_and_suggestions_match_errors(app, users):
    page = text(users["achieng"].get("/help?q=" + 'ERROR: syntax error at or near "WITH"'))
    assert "Chaining CTEs" in page and "pip install" not in page
    hits = users["achieng"].get("/help/suggest?skill=Python&text=pip%20install%20externally-managed-environment").get_json()
    assert hits and hits[0]["title"].startswith("pip install fails")
    assert suggest("Power BI", "my dashboard colours look wrong") == []
    form = text(users["achieng"].get("/support/new"))
    assert "Before you send" in form and 'id="kb-list"' in form


def test_staff_write_articles_from_issues_and_students_cannot(app, users):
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
    mercy, wanjiru = user_id("mercy@students.test"), user_id("wanjiru@luxdevhq.test")
    f = q("SELECT * FROM followups WHERE kind = 'attendance' AND student_id = ? AND status = 'open'", mercy)
    assert f and f["owner_id"] == wanjiru and "2 live classes in a row" in f["next_action"]
    assert q("SELECT 1 FROM notifications WHERE user_id = ? AND kind = 'attendance'", mercy)
    assert not q("SELECT 1 FROM followups WHERE kind = 'attendance' AND student_id = ?", user_id("samuel@students.test"))
    assert run_rules()["attendanceFlags"] == 0  # once per run of absences
    assert "50%" in text(users["wanjiru"].get(f"/students/{mercy}"))


def test_tutor_marks_attendance_and_attending_closes_the_check_in(app, users):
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
    lead = users["lead"]
    cohort = q("SELECT id FROM cohorts WHERE name = 'Cohort 9'")["id"]
    w12_date, w13_date = local_in(-2, "18:00").replace("T", " "), local_in(-1, "18:00").replace("T", " ")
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
    c = Client(app)
    for _ in range(5):
        r = c.post("/login", {"email": "daniel@students.test", "password": "wrong"}, "/login")
        assert r.status_code == 302
    r = c.post("/login", {"email": "daniel@students.test", "password": "luxdev123"}, "/login")
    assert r.status_code == 429 and "Too many sign-in attempts" in text(r) and r.headers["Retry-After"]
    Client(app).login("faith@students.test")  # other accounts unaffected
    assert q("SELECT COUNT(*) AS n FROM audit_log WHERE action = 'auth.login_failed' AND target = 'daniel@students.test'")["n"] == 5
    assert q("SELECT 1 FROM audit_log WHERE action = 'auth.login_blocked'")
    run("DELETE FROM login_attempts")


def test_password_reset_requests_are_limited(app):
    c = Client(app)
    before = q("SELECT COUNT(*) AS n FROM outbox WHERE to_email = 'ian@students.test'")["n"]
    for _ in range(5):
        assert c.post("/forgot", {"email": "ian@students.test"}, "/forgot").status_code == 302
    assert q("SELECT COUNT(*) AS n FROM outbox WHERE to_email = 'ian@students.test'")["n"] == before + 3


def test_setting_a_password_from_a_link_signs_out_other_devices(app):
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
    r = users["achieng"].get("/progress")
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["Cache-Control"] == "no-store"
    assert r.headers["X-Frame-Options"] == "DENY"


def test_backups_are_kept_and_pruned(app, users, monkeypatch):
    monkeypatch.setenv("BACKUP_KEEP", "2")
    for minute in range(3):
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
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "nightly"))
    early = datetime(2030, 2, 1, 22, 30, tzinfo=timezone.utc)   # 01:30 EAT on 2 Feb
    later = datetime(2030, 2, 1, 23, 30, tzinfo=timezone.utc)   # 02:30 EAT
    monkeypatch.setattr(backup_mod, "utcnow", lambda: later)
    assert backup_mod.maybe_nightly(early) is None
    assert backup_mod.maybe_nightly(later) is not None
    assert backup_mod.maybe_nightly(later) is None
    assert len(backup_mod.list_backups()) == 1


def test_readiness_flags_the_demo_setup(app, users):
    checks = {title: level for level, title, _ in readiness(check_demo_passwords=False)}
    assert checks["No demo accounts in the database"] == "fail"
    assert checks["SESSION_SECRET is set (32+ characters)"] == "fail"
    page = text(users["lead"].get("/admin/readiness"))
    assert "must be fixed" in page and "Back up now" in page
    assert users["achieng"].get("/admin/readiness").status_code == 403
