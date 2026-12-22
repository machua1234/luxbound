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


# ── Email confirmation (REQUIRE_EMAIL_VERIFICATION or SMTP set up) ───────────────────────
import re  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture
def confirm_on(monkeypatch):
    """Turn email confirmation on for one test (without SMTP, mail only goes to the outbox)."""
    monkeypatch.setenv("REQUIRE_EMAIL_VERIFICATION", "true")


def open_code(users):
    """Make sure Cohort 9 and tutors can sign up again (earlier tests turn codes off). Returns the Cohort 9 code."""
    run("UPDATE cohorts SET join_code = 'CONF-IRM9' WHERE name = 'Cohort 9'")
    run("INSERT INTO settings (key, value) VALUES ('tutor_join_code', 'TUTR-CONF') "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value")
    return "CONF-IRM9"


def link_for(email):
    """The token in the newest confirmation email sent to `email`."""
    row = q("SELECT text FROM outbox WHERE to_email = ? AND subject LIKE 'Confirm your email%' ORDER BY id DESC LIMIT 1", email)
    return re.search(r"/verify\?token=([0-9a-f]+)", row["text"]).group(1) if row else None


def test_student_must_confirm_email_before_the_account_works(app, users, confirm_on):
    code = open_code(users)
    c, r = sign_up(app, "imani@students.test", code, first="Imani", password="imani-pass-1")
    assert r.status_code == 200 and "Check your email" in text(r) and "imani@students.test" in text(r)
    u = q("SELECT * FROM users WHERE email = 'imani@students.test'")
    assert (u["active"], u["email_verified"], u["tutor_id"]) == (0, 0, None)
    assert c.get("/progress").status_code == 302  # not signed in
    assert not q("SELECT 1 FROM activity WHERE student_id = ?", u["id"])
    # Signing in with the right password explains what to do.
    r = Client(app).post("/login", {"email": "imani@students.test", "password": "imani-pass-1"}, "/login")
    assert r.status_code == 403 and "Confirm your email first" in text(r)
    token = link_for("imani@students.test")
    assert token
    # Opening the link only shows a button; a mail app's link scanner can't confirm it.
    b = Client(app)
    r = b.get(f"/verify?token={token}")
    assert r.status_code == 200 and "Confirm my email" in text(r)
    assert q("SELECT email_verified FROM users WHERE id = ?", u["id"])["email_verified"] == 0
    r = b.post("/verify", {"token": token}, f"/verify?token={token}")
    assert r.status_code == 302 and r.headers["Location"] == "/"
    u = q("SELECT * FROM users WHERE id = ?", u["id"])
    assert (u["active"], u["email_verified"]) == (1, 1) and u["tutor_id"]
    assert "Imani" in text(b.c.get("/progress"))
    assert q("SELECT 1 FROM activity WHERE student_id = ? AND kind = 'signed_up'", u["id"])
    assert q("SELECT 1 FROM notifications WHERE user_id = ? AND title = 'New student: Imani Person'", u["tutor_id"])
    # The link works once.
    assert "expired" in text(Client(app).get(f"/verify?token={token}"))
    Client(app).login("imani@students.test", "imani-pass-1")


def test_unconfirmed_sign_up_can_be_redone_and_link_resent(app, users, confirm_on):
    code = open_code(users)
    sign_up(app, "typo@students.test", code, first="Typo")
    first = link_for("typo@students.test")
    # Signing up again with the same, still unconfirmed, email replaces the account and kills the old link.
    _, r = sign_up(app, "typo@students.test", code, first="Fixed")
    assert r.status_code == 200
    assert q("SELECT COUNT(*) AS n FROM users WHERE email = 'typo@students.test'")["n"] == 1
    assert q("SELECT first_name FROM users WHERE email = 'typo@students.test'")["first_name"] == "Fixed"
    second = link_for("typo@students.test")
    assert second != first and "expired" in text(Client(app).get(f"/verify?token={first}"))
    # Resend: a new link, and the same answer for an email that never signed up.
    c = Client(app)
    r = c.post("/verify/resend", {"email": "typo@students.test"}, "/signup")
    assert "a new link is on its way" in text(r)
    assert link_for("typo@students.test") not in (first, second)
    before = q("SELECT COUNT(*) AS n FROM outbox")["n"]
    r = c.post("/verify/resend", {"email": "nobody@students.test"}, "/signup")
    assert "a new link is on its way" in text(r) and q("SELECT COUNT(*) AS n FROM outbox")["n"] == before
    # A confirmed account still can't be signed up over.
    _, r = sign_up(app, "achieng@students.test", code)
    assert r.status_code == 400


def test_tutor_confirms_email_then_waits_for_the_lead(app, users, confirm_on):
    open_code(users)
    sign_up(app, "halima@luxdevhq.test", "TUTR-CONF", first="Halima")
    uid = user_id("halima@luxdevhq.test")
    lead_id = user_id("lead@luxdevhq.test")
    lead = users["lead"]
    # Before confirming: not in the approval list, no alert to the lead, and approving does nothing.
    assert not q("SELECT 1 FROM notifications WHERE user_id = ? AND title LIKE 'Tutor sign-up waiting: Halima%'", lead_id)
    page = text(lead.get("/admin/signups"))
    assert "Waiting for email confirmation" in page and f"/admin/signups/{uid}/approve" not in page
    lead.post(f"/admin/signups/{uid}/approve", frm="/admin/signups")
    assert q("SELECT active FROM users WHERE id = ?", uid)["active"] == 0
    token = link_for("halima@luxdevhq.test")
    r = Client(app).post("/verify", {"token": token}, f"/verify?token={token}")
    assert r.status_code == 302 and "/login" in r.headers["Location"]
    assert q("SELECT 1 FROM notifications WHERE user_id = ? AND title LIKE 'Tutor sign-up waiting: Halima%'", lead_id)
    assert f"/admin/signups/{uid}/approve" in text(lead.get("/admin/signups"))
    lead.post(f"/admin/signups/{uid}/approve", frm="/admin/signups")
    Client(app).login("halima@luxdevhq.test", "secret123")


def test_lead_can_confirm_an_email_for_someone(app, users, confirm_on):
    code = open_code(users)
    sign_up(app, "nomail@students.test", code, first="Nomail")
    uid = user_id("nomail@students.test")
    assert users["david"].post(f"/admin/signups/{uid}/confirm", frm="/progress").status_code in (302, 403)
    assert q("SELECT email_verified FROM users WHERE id = ?", uid)["email_verified"] == 0
    users["lead"].post(f"/admin/signups/{uid}/confirm", frm="/admin/signups")
    assert q("SELECT active, email_verified FROM users WHERE id = ?", uid) == {"active": 1, "email_verified": 1}
    Client(app).login("nomail@students.test", "secret123")


def test_confirmation_is_off_without_email_and_on_with_smtp(monkeypatch):
    from luxbound.signup import verification_required
    monkeypatch.delenv("REQUIRE_EMAIL_VERIFICATION", raising=False)
    assert not verification_required()
    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
    assert verification_required()
    monkeypatch.setenv("REQUIRE_EMAIL_VERIFICATION", "false")
    assert not verification_required()


def test_brevo_sends_over_https_and_turns_confirmation_on(monkeypatch):
    """With BREVO_API_KEY set, mail goes to Brevo's API (no SMTP), and a refusal is reported with Brevo's reason."""
    import io
    import json
    import urllib.error

    from luxbound import mailer
    from luxbound.signup import verification_required

    sent = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout):
        sent.append((req.full_url, dict(req.header_items()), json.loads(req.data)))
        return Resp(b'{"messageId": "x"}')

    monkeypatch.delenv("REQUIRE_EMAIL_VERIFICATION", raising=False)
    monkeypatch.setenv("BREVO_API_KEY", "test-key")
    monkeypatch.setenv("MAIL_FROM", "LuxDevHQ Progress <progress@example.test>")
    monkeypatch.setattr(mailer.urllib.request, "urlopen", fake_urlopen)
    assert mailer.transport_name() == "brevo" and verification_required()
    assert mailer.send_mail("student@example.test", "Hello", "Body text") == "sent"
    url, headers, body = sent[0]
    assert url == mailer.BREVO_URL and headers["Api-key"] == "test-key"
    assert body == {"sender": {"name": "LuxDevHQ Progress", "email": "progress@example.test"},
                    "to": [{"email": "student@example.test"}], "subject": "Hello", "textContent": "Body text"}

    def refuse(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"message":"sender not valid"}'))

    monkeypatch.setattr(mailer.urllib.request, "urlopen", refuse)
    with pytest.raises(RuntimeError, match="sender not valid"):
        mailer.send_mail("student@example.test", "Hello", "Body text")
