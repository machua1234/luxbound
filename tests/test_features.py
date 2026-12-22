"""Lead management, account settings, CSV reports, weekly summaries and accessibility basics.

Covers: the lead adding and editing assignments and students, deactivating and reactivating accounts, sending
sign-in links; the Your account page and password changes; the progress and tickets CSV downloads (scoping and
CSV-injection escaping); the Monday weekly summary (timing, once per week, content, the off switch); and the
accessibility markup on a few pages.

The `app` and `users` fixtures are imported from test_e2e. They are module-scoped, so this file gets its own fresh
temp database with the demo seed and its own signed-in clients. Tests share that database and run in file order.
"""
import csv
import io
from datetime import datetime, timezone

import pytest

from luxbound.db import all_, run
from luxbound.digest import due_now, send_weekly_digests
from test_e2e import Client, app, local_in, q, text, user_id, users  # noqa: F401  (fixtures)


def rows(r):
    """Parse a CSV download into a list of rows, dropping the byte order mark the reports add for Excel."""
    body = r.get_data(as_text=True).lstrip("﻿")
    return list(csv.reader(io.StringIO(body)))


# ── Manage in the portal ────────────────────────────────────────────────────────────────
def test_lead_adds_and_edits_an_assignment(app, users):
    """The lead adds an assignment: the code is normalised (W13-WIN), deliverables become one line, and every active
    student in the cohort gets a submission row. A duplicate code is refused, editing works, and tutors can't add one.
    """
    lead = users["lead"]
    cohort = q("SELECT id FROM cohorts WHERE name = 'Cohort 9'")["id"]
    data = {"cohort_id": cohort, "code": "w13 win", "title": "Week 13 Window functions", "week": "13",
            "kind": "assignment", "skill": "SQL", "required": "1", "due_at": local_in(9),
            "squad_url": "https://squad.example/w13", "deliverables": "query.sql\nREADME"}
    r = lead.post("/assignments/new", data, "/assignments/new")
    assert r.status_code == 302
    a = q("SELECT * FROM assignments WHERE code = 'W13-WIN'")
    assert a and a["deliverables"] == "query.sql; README"
    n_students = q("SELECT COUNT(*) AS n FROM users WHERE role = 'student' AND active = 1 AND cohort_id = ?", cohort)["n"]
    assert q("SELECT COUNT(*) AS n FROM submissions WHERE assignment_id = ?", a["id"])["n"] == n_students

    dup = lead.post("/assignments/new", data, "/assignments/new")
    assert dup.status_code == 400 and "already used" in text(dup)

    r = lead.post(f"/assignments/{a['id']}/edit", {**data, "title": "Week 13 Window functions (v2)", "required": ""},
                  f"/assignments/{a['id']}/edit")
    assert r.status_code == 302
    assert q("SELECT title, required FROM assignments WHERE id = ?", a["id"]) == {"title": "Week 13 Window functions (v2)", "required": 0}

    assert users["david"].get("/assignments/new").status_code == 403


def test_lead_adds_a_student_who_gets_an_invite(app, users):
    """A bad email is refused. A new student gets their tutor, their submission rows and an invite email, and isn't sent
    any notices about deadlines that passed before they joined.
    """
    lead = users["lead"]
    cohort = q("SELECT id FROM cohorts WHERE name = 'Cohort 9'")["id"]
    bad = lead.post("/students/new", {"email": "nope", "first_name": "", "cohort_id": cohort}, "/students/new")
    assert bad.status_code == 400 and "valid email" in text(bad)
    r = lead.post("/students/new", {"email": "Zawadi@Students.test", "first_name": "Zawadi", "last_name": "Kibet",
                                    "cohort_id": cohort, "tutor_id": user_id("david@luxdevhq.test")}, "/students/new")
    assert r.status_code == 302
    sid = user_id("zawadi@students.test")
    assert q("SELECT tutor_id FROM users WHERE id = ?", sid)["tutor_id"] == user_id("david@luxdevhq.test")
    assert q("SELECT COUNT(*) AS n FROM submissions WHERE student_id = ?", sid)["n"] > 0
    mail = q("SELECT * FROM outbox WHERE to_email = 'zawadi@students.test' ORDER BY id DESC LIMIT 1")
    assert mail and "/set-password?token=" in mail["text"]
    # Joined today, so not chased for deadlines that passed before they joined.
    assert not q("""SELECT 1 FROM notifications WHERE user_id = ? AND kind != 'account'""", sid)


def test_deactivate_signs_out_and_blocks_sign_in_then_reactivate(app, users):
    """Deactivating a student signs them out everywhere, closes their follow-ups, blocks sign-in and hides them from the
    Students list unless "show all" is on. Reactivating lets them sign in again. The lead can't deactivate themselves.
    """
    lead = users["lead"]
    kevin = Client(app)
    kevin.login("kevin@students.test")
    kid = user_id("kevin@students.test")
    r = lead.post(f"/users/{kid}/active", {"active": "0", "back": f"/students/{kid}"}, f"/students/{kid}")
    assert r.status_code == 302
    assert not q("SELECT 1 FROM sessions WHERE user_id = ?", kid)
    assert not q("SELECT 1 FROM followups WHERE student_id = ? AND status = 'open'", kid)
    assert kevin.get("/progress").status_code == 302  # bounced to sign-in
    again = Client(app)
    assert again.post("/login", {"email": "kevin@students.test", "password": "luxdev123"}, "/login").headers["Location"].startswith("/login")
    assert f'href="/students/{kid}"' not in text(lead.get("/students"))
    assert f'href="/students/{kid}"' in text(lead.get("/students?show=all"))

    lead.post(f"/users/{kid}/active", {"active": "1"}, f"/students/{kid}")
    # Kevin's shared client was signed out by the deactivation, so replace it for later tests.
    users["kevin"] = Client(app)
    users["kevin"].login("kevin@students.test")
    assert users["kevin"].get("/progress").status_code == 200

    me = user_id("lead@luxdevhq.test")
    # The lead tries to deactivate their own account, which must be refused.
    lead.post(f"/users/{me}/active", {"active": "0"}, "/admin")
    assert q("SELECT active FROM users WHERE id = ?", me)["active"] == 1


def test_send_link_scoping(app, users):
    """A tutor can send a sign-in link to their own student (a reset email, since they have a password) but not to
    another tutor's student, and students can't send links at all. Exactly one email is sent.
    """
    achieng, grace = user_id("achieng@students.test"), user_id("grace@students.test")
    before = q("SELECT COUNT(*) AS n FROM outbox")["n"]
    assert users["david"].post(f"/users/{achieng}/send-link", {}, f"/students/{achieng}").status_code == 302
    assert "reset" in q("SELECT subject FROM outbox ORDER BY id DESC LIMIT 1")["subject"].lower()
    assert users["david"].post(f"/users/{grace}/send-link", {}, "/students").status_code == 404  # Wanjiru's student
    assert users["achieng"].post(f"/users/{grace}/send-link", {}, "/progress").status_code == 403
    assert q("SELECT COUNT(*) AS n FROM outbox")["n"] == before + 1


# ── Account settings ────────────────────────────────────────────────────────────────────
def test_account_page_and_password_change(app, users):
    """The account page shows the user's details, tutor and other signed-in devices. Wrong current password, a short
    password and a mismatched confirmation are each rejected; a valid change keeps this device signed in and signs out
    the others, and the new password works.
    """
    faith = Client(app)
    faith.login("faith@students.test")
    other = Client(app)
    other.login("faith@students.test")
    page = text(faith.get("/account"))
    assert "faith@students.test" in page and "David Mbogo" in page and "1 other device" in page

    faith.post("/account/password", {"current": "wrong", "new": "newpass123", "confirm": "newpass123"}, "/account")
    assert "not right" in text(faith.get("/account"))
    faith.post("/account/password", {"current": "luxdev123", "new": "short", "confirm": "short"}, "/account")
    assert "at least 8" in text(faith.get("/account"))
    faith.post("/account/password", {"current": "luxdev123", "new": "newpass123", "confirm": "different1"}, "/account")
    assert "match" in text(faith.get("/account"))

    r = faith.post("/account/password", {"current": "luxdev123", "new": "newpass123", "confirm": "newpass123"}, "/account")
    assert r.status_code == 302
    assert faith.get("/progress").status_code == 200       # this device stays signed in
    assert other.get("/progress").status_code == 302       # other devices are signed out
    fresh = Client(app)
    fresh.login("faith@students.test", "newpass123")
    assert fresh.get("/progress").status_code == 200


def test_password_change_requires_csrf(app, users):
    """Changing the password without the CSRF token is refused with 403."""
    r = users["grace"].c.post("/account/password", data={"current": "luxdev123", "new": "x" * 10, "confirm": "x" * 10})
    assert r.status_code == 403


# ── Reports ─────────────────────────────────────────────────────────────────────────────
def test_progress_csv_is_scoped_and_sanitised(app, users):
    """A tutor's progress CSV only has their own students, and a note that looks like a spreadsheet formula is escaped
    with a leading apostrophe. The lead's download has everyone; students get 403.
    """
    run("UPDATE submissions SET student_note = '=HYPERLINK(\"http://evil\")' WHERE student_id = ?", user_id("achieng@students.test"))
    r = users["david"].get("/reports/progress.csv")
    assert r.status_code == 200 and r.mimetype == "text/csv"
    assert 'filename="progress-' in r.headers["Content-Disposition"]
    data = rows(r)
    names = {row[0] for row in data[1:]}
    assert any(n.startswith("Achieng") for n in names)
    assert not any(n.startswith("Grace") for n in names)          # Wanjiru's student
    notes = [row[9] for row in data[1:] if row[0].startswith("Achieng")]
    assert notes and all(n == "'=HYPERLINK(\"http://evil\")" for n in notes)

    lead_names = {row[0].split()[0] for row in rows(users["lead"].get("/reports/progress.csv"))[1:]}
    assert {"Achieng", "Grace"} <= lead_names
    assert users["achieng"].get("/reports/progress.csv").status_code == 403


def test_tickets_csv(app, users):
    """The lead's tickets CSV has every ticket; a tutor's has fewer (only the ones they can see)."""
    data = rows(users["lead"].get("/reports/tickets.csv"))
    assert data[0][:3] == ["Ticket", "Student", "Skill"]
    assert len(data) - 1 == q("SELECT COUNT(*) AS n FROM tickets")["n"]
    wanjiru = rows(users["wanjiru"].get("/reports/tickets.csv"))
    assert len(wanjiru) - 1 < len(data) - 1


# ── Weekly summary ──────────────────────────────────────────────────────────────────────
def test_digest_only_on_monday_morning():
    """The weekly summary is due from Monday 08:00 EAT, not before and not on Tuesday."""
    assert not due_now(datetime(2026, 12, 14, 4, 59, tzinfo=timezone.utc))   # Mon 07:59 EAT
    assert due_now(datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc))        # Mon 08:00 EAT
    assert not due_now(datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc))    # Tuesday


def test_weekly_digest_sends_once_per_week(app, users):
    """On Monday every active tutor and lead gets one summary; running again that week (or on Tuesday) sends nothing.
    David's summary covers his own students only, the lead's starts with completion, it is emailed, and students get none.
    """
    # Start clean: other tests (or the seed) may already have sent this week's summaries.
    run("DELETE FROM notifications WHERE kind = 'staff_digest'")
    monday = datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)
    staff = q("SELECT COUNT(*) AS n FROM users WHERE role IN ('tutor','lead') AND active = 1")["n"]
    assert send_weekly_digests(monday) == staff
    assert send_weekly_digests(monday) == 0
    tue = datetime(2026, 12, 15, 6, 0, tzinfo=timezone.utc)
    assert send_weekly_digests(tue) == 0

    david = q("SELECT * FROM notifications WHERE kind = 'staff_digest' AND user_id = ?", user_id("david@luxdevhq.test"))
    assert "overdue" in david["body"] and "Check in Squad and confirm" in david["body"]
    assert "Grace" not in david["body"]
    lead = q("SELECT * FROM notifications WHERE kind = 'staff_digest' AND user_id = ?", user_id("lead@luxdevhq.test"))
    assert lead["body"].startswith("Completion")
    mail = q("SELECT * FROM outbox WHERE notification_id = ?", lead["id"])
    assert "weekly summary" in mail["subject"].lower()
    assert not all_("SELECT 1 FROM notifications WHERE kind = 'staff_digest' AND user_id IN (SELECT id FROM users WHERE role = 'student')")


def test_send_weekly_summary_now_button(app, users):
    """Admin → Send weekly summary now sends more summaries; tutors get 403."""
    before = q("SELECT COUNT(*) AS n FROM notifications WHERE kind = 'staff_digest'")["n"]
    r = users["lead"].post("/admin/digest/send", {}, "/admin")
    assert r.status_code == 302
    assert q("SELECT COUNT(*) AS n FROM notifications WHERE kind = 'staff_digest'")["n"] > before
    assert users["david"].post("/admin/digest/send", {}, "/queue").status_code == 403


def test_weekly_digest_can_be_switched_off(app, monkeypatch):
    """With WEEKLY_DIGEST=off nothing is sent, even on a Monday."""
    monkeypatch.setenv("WEEKLY_DIGEST", "off")
    assert send_weekly_digests(datetime(2026, 12, 21, 6, 0, tzinfo=timezone.utc)) == 0


# ── Accessibility basics ────────────────────────────────────────────────────────────────
def test_accessibility_markup(app, users):
    """Spot-check accessibility markup: the skip link and main landmark, aria-current on the active nav item, labelled
    progress bars, labelled row checkboxes and the notifications link label.
    """
    page = text(users["lead"].get("/students"))
    assert 'class="skip" href="#main"' in page and 'id="main"' in page
    assert 'aria-current="page"' in page
    assert 'role="img" aria-label="' in page
    aid = q("SELECT id FROM assignments WHERE code = 'W10-SQL'")["id"]
    assert 'aria-label="Select ' in text(users["david"].get(f"/assignments/{aid}"))
    assert 'aria-label="Notifications' in text(users["achieng"].get("/progress"))
