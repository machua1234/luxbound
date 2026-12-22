"""Signing in and out, and setting or resetting a password. These pages work without being signed in.

- /login (GET shows the form, POST checks the password). Repeated failures are rate-limited per email and IP
  (security.py) and get a 429. Success starts a session cookie and redirects to a safe "next" page.
- /logout ends this browser's session.
- /set-password?token=… is the link in invite and reset emails (tokens table, from accounts.py). Setting a password
  marks the token used, signs out all other sessions and signs the user in.
- /forgot sends a reset link. It always shows the same message so it can't reveal which emails have accounts.
- /signup creates an account with a join code from the lead (signup.py): students are signed in straight away,
  tutors wait for the lead's approval. When email confirmation is on, both first get a /verify link by email.
- /verify?token=… shows a "confirm my email" button (a POST, so link scanners in mail apps can't confirm by opening it).
- /verify/resend sends a new confirmation link, with the same answer whether or not the email has an account.
All sign-in events are written to the audit log.
"""
from urllib.parse import quote

from flask import Blueprint, current_app, flash, g, make_response, redirect, render_template, request

from .. import signup as su
from ..accounts import send_reset
from ..auth import consume_token, end_session, hash_password, start_session, verify_password
from ..db import get, run
from ..security import (audit, clear_login_failures, client_ip, login_blocked, record_login_failure,
                        reset_allowed)
from ..timeutil import now_iso
from . import form, safe_back

bp = Blueprint("auth", __name__)

# Example early-warning rules shown beside the sign-in form: (what happens, what the portal does about it).
SCENES = [
    ("A required assignment passes its deadline with no submission", "Private reminder with links to the task and the support form"),
    ("Two assignments overdue, or a project overdue", "Assigned tutor checks the record and agrees a catch-up plan"),
    ("A ticket has no tutor reply after one working day", "Flagged for the cohort lead to follow up or reassign"),
    ("Several students report the same issue", "Tutor shares a fix or runs a walkthrough, then checks everyone can proceed"),
]


def auth_page(mode, **ctx):
    """Render auth.html in one of its modes ("login", "signup", "check_email", "verify", "forgot", "set_password",
    "expired").
    Demo sign-in buttons appear only when SHOW_DEMO_LOGINS is set."""
    return render_template("auth.html", mode=mode, scenes=SCENES,
                           show_demo=current_app.config["SHOW_DEMO_LOGINS"], **ctx)


@bp.get("/login")
def login():
    """Show the sign-in form, or go home if already signed in. Keeps ?next= and ?email= so they can be refilled."""
    if g.user:
        return redirect("/")
    return auth_page("login", next=request.args.get("next", ""), email=request.args.get("email", ""))


@bp.post("/login")
def login_post():
    """Check the email and password. Blocked attempts get 429 with Retry-After; a wrong password records a failure and
    redirects back with the email kept. On success the failure count is cleared, a session cookie is set and the user
    is redirected to `next` (same site only) or home."""
    email = form("email")[:254]
    wait = login_blocked(email)
    if wait:
        audit("auth.login_blocked", email)
        flash(f"Too many sign-in attempts. Wait {wait} minute{'s' if wait != 1 else ''} and try again, "
              "or use Forgot password.", "error")
        resp = make_response(auth_page("login", next=request.form.get("next", ""), email=email), 429)
        resp.headers["Retry-After"] = str(wait * 60)
        return resp
    user = get("SELECT * FROM users WHERE email = ? AND active = 1", email)
    if not user or not verify_password(request.form.get("password", ""), user["password_hash"]):
        waiting = get("SELECT * FROM users WHERE email = ? AND (email_verified = 0 OR signup_pending = 1)", email)
        if waiting and verify_password(request.form.get("password", ""), waiting["password_hash"]):
            if not waiting["email_verified"]:
                # Right password, but they never clicked the confirmation link.
                flash("Confirm your email first: open the link we sent you. Can’t find it? Send a new one below.", "error")
                return auth_page("check_email", email=email), 403
            # Right password, but the lead hasn't approved this tutor sign-up yet.
            flash("Your tutor account is waiting for the cohort lead to approve it. You’ll get an email when it’s ready.", "error")
            return redirect("/login?email=" + quote(email))
        record_login_failure(email)
        audit("auth.login_failed", email, actor_id=user["id"] if user else None)
        flash("That email and password don’t match. If you haven’t set a password yet, use the link in your invite email.", "error")
        return redirect("/login?email=" + quote(email))
    clear_login_failures(email)
    audit("auth.login", user["email"], actor_id=user["id"])
    resp = make_response(redirect(safe_back(request.form.get("next"), "/")))
    start_session(resp, user["id"])
    return resp


@bp.post("/logout")
def logout():
    """Sign out: delete this browser's session, clear the cookie and go to /login."""
    if g.user:
        audit("auth.logout", g.user["email"])
    resp = make_response(redirect("/login"))
    end_session(resp)
    return resp


@bp.get("/set-password")
def set_password():
    """Show the "choose a password" form for a valid invite/reset token, or the "link expired" page."""
    tok = consume_token(request.args.get("token", ""))
    if not tok:
        return auth_page("expired")
    user = get("SELECT * FROM users WHERE id = ?", tok["user_id"])
    return auth_page("set_password", token=tok["token"], user=user)


@bp.post("/set-password")
def set_password_post():
    """Save the new password for the token's user (at least 8 characters). Marks the token used so the link works
    only once, signs out every existing session, audits it, then signs this browser in. An invalid token goes to /forgot."""
    tok = consume_token(request.form.get("token", ""))
    pw = request.form.get("password", "")
    if not tok:
        return redirect("/forgot")
    if len(pw) < 8:
        flash("Use at least 8 characters.", "error")
        return redirect(f"/set-password?token={tok['token']}")
    run("UPDATE users SET password_hash = ? WHERE id = ?", hash_password(pw), tok["user_id"])
    run("UPDATE tokens SET used_at = ? WHERE token = ?", now_iso(), tok["token"])
    run("DELETE FROM sessions WHERE user_id = ?", tok["user_id"])  # a reset signs out every other device
    audit("auth.password_set", tok["purpose"], actor_id=tok["user_id"])
    resp = make_response(redirect("/"))
    start_session(resp, tok["user_id"])
    return resp


@bp.get("/forgot")
def forgot():
    """Show the "forgot password" form."""
    return auth_page("forgot")


@bp.post("/forgot")
def forgot_post():
    """Email a reset link if the address belongs to an active user and the reset rate limit allows it."""
    email = form("email")[:254]
    user = get("SELECT * FROM users WHERE email = ? AND active = 1", email)
    if user and reset_allowed(email):  # same message either way, so it can't be used to find accounts
        send_reset(user["id"])
        audit("auth.reset_requested", email, actor_id=user["id"])
    flash("If that email is registered, a reset link is on its way.", "ok")
    return redirect("/login")


# ── Sign-up ─────────────────────────────────────────────────────────────────────────────
@bp.get("/signup")
def signup():
    """Show the "create an account" form (or go home if already signed in). ?code= prefills the join code,
    so the lead can share a ready-made link."""
    if g.user:
        return redirect("/")
    return auth_page("signup", values={"code": request.args.get("code", "")})


@bp.post("/signup")
def signup_post():
    """Create an account from a join code. Checks, in order: the per-IP rate limit, the fields, the code, and whether
    the email already has an account. A cohort code makes a student and signs them in; the tutor code makes a tutor
    who waits for the lead's approval. Errors re-show the form with what was typed (never the password)."""
    v = {k: form(k) for k in ("first_name", "last_name", "email", "code")}
    v["email"] = v["email"][:254].lower()
    pw = request.form.get("password", "")

    def again(msg, code=400):
        flash(msg, "error")
        return auth_page("signup", values=v), code

    if not su.signup_allowed(client_ip()):
        return again("Too many sign-up attempts from this network. Wait an hour and try again, or ask the cohort lead.", 429)
    if not v["first_name"] or "@" not in v["email"] or "." not in v["email"].split("@")[-1]:
        return again("Enter your first name and a valid email address.")
    if len(v["first_name"]) > 60 or len(v["last_name"]) > 60:
        return again("Names can be at most 60 characters.")
    if len(pw) < 8:
        return again("Choose a password of at least 8 characters.")
    role, cohort = su.match_code(v["code"])
    if not role:
        audit("auth.signup_bad_code", v["email"])
        return again("That join code doesn’t work. Check it with your cohort lead; it may have been changed.")
    # An account that never confirmed its email doesn't block the address: signing up again replaces it.
    if get("SELECT 1 FROM users WHERE email = ? AND email_verified = 1", v["email"]):
        return again("There’s already an account for that email. Sign in, or use Forgot password to set a new password.")
    verified = not su.verification_required()
    if not verified:
        if role == "student":
            uid = su.create_student(cohort, v["first_name"], v["last_name"], v["email"], hash_password(pw), verified=False)
        else:
            uid = su.create_pending_tutor(v["first_name"], v["last_name"], v["email"], hash_password(pw), verified=False)
        audit("auth.signup", v["email"], {"role": role, "cohort": cohort["name"] if cohort else None,
                                          "confirmed": False}, actor_id=uid)
        return auth_page("check_email", email=v["email"])
    if role == "student":
        uid = su.create_student(cohort, v["first_name"], v["last_name"], v["email"], hash_password(pw))
        audit("auth.signup", v["email"], {"role": "student", "cohort": cohort["name"]}, actor_id=uid)
        flash(f"Welcome, {v['first_name']}! You’re in {cohort['name']}. Your work and deadlines are below.", "ok")
        resp = make_response(redirect("/"))
        start_session(resp, uid)
        return resp
    uid = su.create_pending_tutor(v["first_name"], v["last_name"], v["email"], hash_password(pw))
    audit("auth.signup", v["email"], {"role": "tutor", "pending": True}, actor_id=uid)
    flash("Thanks! Your tutor account is waiting for the cohort lead to approve it. You’ll get an email, then you can sign in.", "ok")
    return redirect("/login?email=" + quote(v["email"]))


# ── Email confirmation ──────────────────────────────────────────────────────────────────
def _verify_token(value):
    """The unused, unexpired confirmation token row, or None."""
    tok = consume_token(value or "")
    return tok if tok and tok["purpose"] == "verify" else None


@bp.get("/verify")
def verify():
    """Show the "confirm my email" button for a valid link, or a "link expired" page with a resend form."""
    tok = _verify_token(request.args.get("token"))
    if not tok:
        flash("That confirmation link has expired or was already used. Send yourself a new one.", "error")
        return auth_page("check_email", email="")
    user = get("SELECT * FROM users WHERE id = ?", tok["user_id"])
    return auth_page("verify", token=tok["token"], user=user)


@bp.post("/verify")
def verify_post():
    """Confirm the email. A student is switched on, given a tutor and signed in; a tutor waits for the lead's approval."""
    tok = _verify_token(request.form.get("token"))
    if not tok:
        flash("That confirmation link has expired or was already used. Send yourself a new one.", "error")
        return auth_page("check_email", email=""), 400
    user = get("SELECT * FROM users WHERE id = ?", tok["user_id"])
    result = su.complete_verification(user["id"])
    audit("auth.email_confirmed", user["email"], actor_id=user["id"])
    if result == "student":
        flash(f"Thanks, {user['first_name']}, your email is confirmed. Your work and deadlines are below.", "ok")
        resp = make_response(redirect("/"))
        start_session(resp, user["id"])
        return resp
    if result == "tutor":
        flash("Email confirmed. Your tutor account is now waiting for the cohort lead to approve it. You’ll get an "
              "email when it’s ready.", "ok")
    return redirect("/login?email=" + quote(user["email"]))


@bp.post("/verify/resend")
def verify_resend():
    """Send a new confirmation link to an unconfirmed sign-up, within the reset-email rate limits. The reply is the
    same either way, so it can't be used to find out which emails have signed up."""
    email = form("email")[:254].lower()
    user = su.unconfirmed(email)
    if user and reset_allowed(email):
        su.send_verification(user["id"])
        audit("auth.verify_resent", email, actor_id=user["id"])
    flash("If that email is waiting to be confirmed, a new link is on its way. Check your spam folder too.", "ok")
    return auth_page("check_email", email=email)
