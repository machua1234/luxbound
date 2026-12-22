"""Self sign-up with join codes (signup.py, /signup, Admin → Sign-ups).

A student code puts the student in that cohort with the least-busy tutor and signs them in; the tutor code makes an
account that can't sign in until the lead approves it; wrong, turned-off, rotated and archived-cohort codes are refused;
an existing email can't be signed up again; and sign-ups from one IP are rate-limited.

The `app` and `users` fixtures come from test_e2e (module-scoped: this file gets its own freshly seeded database,
which has the demo codes COHORT-9JOIN and TUTOR-JOIN).
"""
from luxbound.db import run
from luxbound.signup import normalise
from test_e2e import Client, app, q, text, user_id, users  # noqa: F401  (fixtures)


def sign_up(app, email, code, first="New", password="secret123"):
    """Submit the sign-up form from a fresh browser. Clears earlier attempts so the rate limit doesn't kick in."""
    run("DELETE FROM login_attempts WHERE key LIKE 'signup:%'")
    c = Client(app)
    r = c.post("/signup", {"first_name": first, "last_name": "Person", "email": email, "password": password,
                           "code": code}, "/signup")
    return c, r


def test_login_page_links_to_sign_up_and_code_can_be_prefilled(app):
    c = Client(app)
    assert 'href="/signup"' in text(c.get("/login"))
    assert 'value="COHORT-9JOIN"' in text(c.get("/signup?code=COHORT-9JOIN"))


def test_student_signs_up_with_cohort_code_and_is_signed_in(app):
    c, r = sign_up(app, "Zawadi@Students.test", "cohort-9join ", first="Zawadi")  # case and spaces don't matter
    assert r.status_code == 302 and r.headers["Location"] == "/"
    u = q("SELECT * FROM users WHERE email = 'zawadi@students.test'")
    assert u["role"] == "student" and u["active"] == 1
    assert u["cohort_id"] == q("SELECT id FROM cohorts WHERE name = 'Cohort 9'")["id"]
    # Cohort 9 has David and Wanjiru with 4 students each: the tie goes to the first tutor.
    assert u["tutor_id"] == user_id("david@luxdevhq.test")
    assert "Zawadi" in text(c.c.get("/", follow_redirects=True))
    assert q("SELECT 1 FROM notifications WHERE user_id = ? AND title LIKE 'New student: Zawadi%'", u["tutor_id"])
    assert q("SELECT 1 FROM activity WHERE student_id = ? AND kind = 'signed_up'", u["id"])
    # The next student goes to Wanjiru, who now has fewer students.
    sign_up(app, "baraka@students.test", "COHORT-9JOIN", first="Baraka")
    assert q("SELECT tutor_id FROM users WHERE email = 'baraka@students.test'")["tutor_id"] == user_id("wanjiru@luxdevhq.test")


def test_wrong_code_existing_email_and_short_password_are_refused(app):
    for email, code, pw, msg in [("x1@students.test", "NOPE-NOPE", "secret123", "join code doesn"),
                                 ("achieng@students.test", "COHORT-9JOIN", "secret123", "already an account"),
                                 ("x2@students.test", "COHORT-9JOIN", "short", "at least 8")]:
        _, r = sign_up(app, email, code, password=pw)
        assert r.status_code == 400 and msg in text(r).replace("’", "'").replace("'", "")
    assert not q("SELECT 1 FROM users WHERE email IN ('x1@students.test', 'x2@students.test')")
    # Achieng's existing account is untouched.
    assert Client(app).login("achieng@students.test")


def test_tutor_code_needs_lead_approval_before_sign_in(app, users):
    c, r = sign_up(app, "otieno@luxdevhq.test", "TUTOR-JOIN", first="Otieno")
    assert r.status_code == 302 and r.headers["Location"].startswith("/login")
    t = q("SELECT * FROM users WHERE email = 'otieno@luxdevhq.test'")
    assert t["role"] == "tutor" and t["active"] == 0 and t["signup_pending"] == 1
    # Signing in with the right password explains why it doesn't work yet.
    r = Client(app).post("/login", {"email": "otieno@luxdevhq.test", "password": "secret123"}, "/login")
    assert r.status_code == 302 and not q("SELECT 1 FROM sessions WHERE user_id = ?", t["id"])
    lead = users["lead"]
    assert "Otieno" in text(lead.get("/admin/signups"))
    assert "1 waiting" in text(lead.get("/admin"))
    assert q("SELECT 1 FROM notifications WHERE user_id = ? AND title LIKE 'Tutor sign-up waiting%'",
             user_id("lead@luxdevhq.test"))
    # Only the lead can approve.
    assert users["david"].post(f"/admin/signups/{t['id']}/approve", frm="/progress").status_code in (302, 403)
    assert q("SELECT signup_pending FROM users WHERE id = ?", t["id"])["signup_pending"] == 1
    lead.post(f"/admin/signups/{t['id']}/approve", frm="/admin/signups")
    assert q("SELECT active, signup_pending FROM users WHERE id = ?", t["id"]) == {"active": 1, "signup_pending": 0}
    Client(app).login("otieno@luxdevhq.test", "secret123")


def test_declined_tutor_stays_switched_off(app, users):
    sign_up(app, "nope@luxdevhq.test", "TUTOR-JOIN")
    uid = user_id("nope@luxdevhq.test")
    users["lead"].post(f"/admin/signups/{uid}/decline", frm="/admin/signups")
    assert q("SELECT active, signup_pending FROM users WHERE id = ?", uid) == {"active": 0, "signup_pending": 0}
    _, r = sign_up(app, "nope@luxdevhq.test", "TUTOR-JOIN")
    assert r.status_code == 400


def test_lead_rotates_and_turns_off_codes(app, users):
    lead = users["lead"]
    c9 = q("SELECT id FROM cohorts WHERE name = 'Cohort 9'")["id"]
    lead.post(f"/admin/signups/cohort/{c9}/code", {"action": "new"}, "/admin/signups")
    new = q("SELECT join_code FROM cohorts WHERE id = ?", c9)["join_code"]
    assert new != "COHORT-9JOIN" and len(normalise(new)) == 8
    assert new in text(lead.get("/admin/signups"))
    assert sign_up(app, "late@students.test", "COHORT-9JOIN")[1].status_code == 400  # the old code is dead
    assert sign_up(app, "ontime@students.test", new)[1].status_code == 302
    lead.post(f"/admin/signups/cohort/{c9}/code", {"action": "off"}, "/admin/signups")
    assert sign_up(app, "off@students.test", new)[1].status_code == 400
    lead.post("/admin/signups/tutor-code", {"action": "off"}, "/admin/signups")
    assert sign_up(app, "t-off@luxdevhq.test", "TUTOR-JOIN")[1].status_code == 400


def test_archived_cohort_cannot_take_sign_ups(app, users):
    c8 = q("SELECT id FROM cohorts WHERE name = 'Cohort 8'")["id"]
    run("UPDATE cohorts SET join_code = 'OLDC-8888' WHERE id = ?", c8)
    assert sign_up(app, "old@students.test", "OLDC-8888")[1].status_code == 400
    users["lead"].post(f"/admin/signups/cohort/{c8}/code", {"action": "new"}, "/admin/signups")
    assert q("SELECT join_code FROM cohorts WHERE id = ?", c8)["join_code"] == "OLDC-8888"  # refused


def test_sign_up_is_rate_limited_per_ip(app):
    run("DELETE FROM login_attempts WHERE key LIKE 'signup:%'")
    c = Client(app)
    codes = []
    for i in range(11):
        r = c.post("/signup", {"first_name": "Spam", "email": f"spam{i}@x.test", "password": "secret123",
                               "code": "WRONG-CODE"}, "/signup")
        codes.append(r.status_code)
    assert codes[:10] == [400] * 10 and codes[10] == 429
