"""Tutor workload and rebalancing, the student activity timeline, and email preferences.

Workload: lead only; moving a student moves their open follow-ups and tickets, tells everyone and is logged;
inactive tutors can't receive students. Timeline: shows a student's history newest first, can be filtered, and only
their staff can open it. Email preferences: optional notices can be switched to portal only, while overdue and
account emails can't be.

The `app` and `users` fixtures are imported from test_e2e. They are module-scoped, so this file gets its own fresh
temp database with the demo seed and its own signed-in clients. Tests share that database and run in file order.
"""
from luxbound.db import all_, run
from luxbound.notify import notify
from luxbound.prefs import wants_email
from test_e2e import Client, app, q, sub_id, text, user_id, users  # noqa: F401  (fixtures)


# ── Tutor workload ──────────────────────────────────────────────────────────────────────
def test_workload_is_lead_only_and_counts_per_tutor(app, users):
    """Tutors and students get 403; the lead's page lists each tutor with the reply-time column."""
    assert users["david"].get("/workload").status_code == 403
    assert users["achieng"].get("/workload").status_code == 403
    page = text(users["lead"].get("/workload"))
    assert "David Mbogo" in page and "Wanjiru Njeri" in page
    assert "within 1 working day" in page
    assert 'href="/workload"' in page and 'aria-current="page"' in page


def test_moving_a_student_moves_their_open_work_and_tells_everyone(app, users):
    """Moving Kevin from David to Wanjiru: missing tutor or students give an error. A real move hands over his open
    follow-ups and tickets, notifies Wanjiru and Kevin, logs it on the timeline and changes who can open his record.
    Moving to the same tutor again does nothing; the record page's tutor picker moves him back.
    """
    kevin, david, wanjiru = user_id("kevin@students.test"), user_id("david@luxdevhq.test"), user_id("wanjiru@luxdevhq.test")
    # Give David an open follow-up and all of Kevin's tickets, so there is something to move.
    run("""INSERT INTO followups (kind, owner_id, student_id, next_action, due_at, created_at)
           VALUES ('verify', ?, ?, 'Check Kevin in Squad', '2030-01-01T00:00:00.000Z', '2026-01-01T00:00:00.000Z')""", david, kevin)
    run("UPDATE tickets SET assignee_id = ? WHERE student_id = ?", david, kevin)
    open_before = q("SELECT COUNT(*) AS n FROM followups WHERE student_id = ? AND owner_id = ? AND status = 'open'", kevin, david)["n"]
    assert open_before >= 1

    lead = users["lead"]
    lead.post("/workload/move", {"ids": [kevin]}, "/workload")
    assert "Choose the tutor" in text(lead.get("/workload"))
    lead.post("/workload/move", {"tutor_id": wanjiru}, "/workload")
    assert "Tick at least one" in text(lead.get("/workload"))

    r = lead.post("/workload/move", {"ids": [kevin], "tutor_id": wanjiru}, "/workload")
    assert r.status_code == 302
    assert q("SELECT tutor_id FROM users WHERE id = ?", kevin)["tutor_id"] == wanjiru
    assert not q("SELECT 1 FROM followups WHERE student_id = ? AND owner_id = ? AND status = 'open'", kevin, david)
    assert q("SELECT COUNT(*) AS n FROM followups WHERE student_id = ? AND owner_id = ? AND status = 'open'", kevin, wanjiru)["n"] >= open_before
    assert not q("SELECT 1 FROM tickets WHERE student_id = ? AND assignee_id = ? AND status != 'resolved'", kevin, david)
    assert q("SELECT 1 FROM notifications WHERE user_id = ? AND title LIKE 'New student: Kevin%'", wanjiru)
    assert q("SELECT 1 FROM notifications WHERE user_id = ? AND kind = 'tutor_change'", kevin)
    assert q("SELECT 1 FROM activity WHERE student_id = ? AND kind = 'tutor_changed'", kevin)

    # David no longer sees Kevin; Wanjiru does.
    assert users["david"].get(f"/students/{kevin}").status_code == 404
    assert users["wanjiru"].get(f"/students/{kevin}").status_code == 200

    # Moving to the same tutor again changes nothing and sends nothing.
    n = q("SELECT COUNT(*) AS n FROM notifications")["n"]
    lead.post("/workload/move", {"ids": [kevin], "tutor_id": wanjiru}, "/workload")
    assert q("SELECT COUNT(*) AS n FROM notifications")["n"] == n

    # The record page's tutor picker uses the same path.
    lead.post(f"/students/{kevin}/tutor", {"tutor_id": david}, f"/students/{kevin}")
    assert q("SELECT tutor_id FROM users WHERE id = ?", kevin)["tutor_id"] == david


def test_cannot_move_students_to_an_inactive_tutor(app, users):
    """Neither the Workload move nor the record page's picker accepts a deactivated tutor."""
    ghost = run("""INSERT INTO users (email, first_name, last_name, role, active, created_at)
                   VALUES ('ghost@luxdevhq.test', 'Ghost', 'Tutor', 'tutor', 0, '2026-01-01T00:00:00.000Z')""").lastrowid
    grace = user_id("grace@students.test")
    users["lead"].post("/workload/move", {"ids": [grace], "tutor_id": ghost}, "/workload")
    assert q("SELECT tutor_id FROM users WHERE id = ?", grace)["tutor_id"] == user_id("wanjiru@luxdevhq.test")
    assert users["lead"].post(f"/students/{grace}/tutor", {"tutor_id": ghost}, f"/students/{grace}").status_code == 400


# ── Activity timeline ───────────────────────────────────────────────────────────────────
def test_timeline_shows_the_whole_story_and_is_private(app, users):
    """Achieng's timeline has status changes, notices and tickets, newest first; the support filter hides notices and an
    unknown filter still loads. Other tutors get 404, students 403, and the record links to it.
    """
    achieng = user_id("achieng@students.test")
    sid = sub_id("achieng@students.test", "W09-CTE")
    users["david"].post(f"/submissions/{sid}/status", {"status": "approved", "back": f"/students/{achieng}"}, f"/progress/{sid}")

    page = text(users["david"].get(f"/students/{achieng}/timeline"))
    assert "activity timeline" in page
    assert "Approved" in page                       # submission status change
    assert "Notice: " in page                       # notices sent to her
    assert "Raised ticket #" in page                # her support ticket
    assert page.index("Approved") < page.index("Raised ticket #")  # newest first

    support = text(users["david"].get(f"/students/{achieng}/timeline?show=support"))
    assert "Raised ticket #" in support and "Notice: " not in support
    assert users["david"].get(f"/students/{achieng}/timeline?show=nonsense").status_code == 200

    assert users["wanjiru"].get(f"/students/{achieng}/timeline").status_code == 404
    assert users["achieng"].get(f"/students/{achieng}/timeline").status_code == 403
    assert f'href="/students/{achieng}/timeline"' in text(users["david"].get(f"/students/{achieng}"))


def test_timeline_records_account_changes(app, users):
    """The tutor change made in the earlier test shows under Account on Kevin's timeline."""
    kevin = user_id("kevin@students.test")
    page = text(users["lead"].get(f"/students/{kevin}/timeline?show=account"))
    assert "Tutor changed from David Mbogo to Wanjiru Njeri by Amina" in page


# ── Email preferences ───────────────────────────────────────────────────────────────────
def test_student_can_turn_off_optional_emails_but_not_overdue(app, users):
    """Grace unticks deadline reminders: a reminder is then portal only (nothing in the outbox), while an overdue notice is
    still emailed. Overdue is never stored as a preference. Ticking reminders again turns them back on.
    """
    grace = user_id("grace@students.test")
    page = text(users["grace"].get("/account"))
    assert "Deadline reminders" in page and "Always emailed:" in page and "Overdue notices" in page

    users["grace"].post("/account/notifications", {"email": ["extension", "ticket_reply", "overdue"]}, "/account")
    assert not wants_email(grace, "reminder_24h")
    assert wants_email(grace, "extension")
    assert wants_email(grace, "overdue")            # mandatory whatever is posted
    assert not q("SELECT 1 FROM notification_prefs WHERE user_id = ? AND kind = 'overdue'", grace)

    outbox = q("SELECT COUNT(*) AS n FROM outbox")["n"]
    # Send notices directly (not through the rules) to check how preferences affect the email.
    nid = notify(grace, "reminder_24h", "Reminder", "Due soon", "/progress", dedupe_key="pref-test-1")
    assert q("SELECT email_status FROM notifications WHERE id = ?", nid)["email_status"] == "portal_only"
    assert q("SELECT COUNT(*) AS n FROM outbox")["n"] == outbox
    assert "not emailed (your choice)" in text(users["grace"].get("/notifications"))

    nid = notify(grace, "overdue", "Overdue", "Overdue", "/progress", dedupe_key="pref-test-2")
    assert q("SELECT email_status FROM notifications WHERE id = ?", nid)["email_status"] != "portal_only"
    assert q("SELECT COUNT(*) AS n FROM outbox")["n"] == outbox + 1

    users["grace"].post("/account/notifications", {"email": ["reminder_24h", "extension"]}, "/account")
    assert wants_email(grace, "reminder_24h") and not wants_email(grace, "ticket_reply")


def test_staff_preferences_cover_staff_notices(app, users):
    """Staff see staff notice types (not student ones) and can turn off the weekly summary, but account emails stay on."""
    wanjiru = user_id("wanjiru@luxdevhq.test")
    page = text(users["wanjiru"].get("/account"))
    assert "Monday weekly summary" in page and "Deadline reminders" not in page
    users["wanjiru"].post("/account/notifications", {"email": ["staff_alert"]}, "/account")
    assert not wants_email(wanjiru, "staff_digest") and wants_email(wanjiru, "staff_alert")
    # Account emails can't be switched off: they're how people sign in.
    assert wants_email(wanjiru, "account")
    assert not all_("SELECT * FROM notification_prefs WHERE user_id = ? AND kind = 'account'", wanjiru)
