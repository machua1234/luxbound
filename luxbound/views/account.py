"""Account settings at /account, for every signed-in user (student, tutor or lead).

- GET /account shows their details (with their tutor and cohort, for students), how many other devices are signed in,
  and their email preferences (from prefs.py: which notice kinds are emailed, and which are always emailed).
- POST routes change the password, save email preferences, and sign out other devices. Each one flashes a message
  and redirects back to /account.
Sessions are rows in the `sessions` table; the current browser is identified by its session cookie (auth.COOKIE).
"""
from flask import Blueprint, flash, g, redirect, render_template, request

from ..auth import COOKIE, hash_password, login_required, verify_password
from ..db import get, run, tx
from ..security import audit
from ..prefs import choices_for, email_prefs, mandatory_for, save_prefs
from . import form

bp = Blueprint("account", __name__)
MIN_PASSWORD = 8


@bp.get("/account")
@login_required
def account():
    """Show the account settings page. Read-only; any signed-in user."""
    tutor = get("SELECT first_name, last_name, email FROM users WHERE id = ?", g.user["tutor_id"]) if g.user.get("tutor_id") else None
    cohort = get("SELECT name FROM cohorts WHERE id = ?", g.user["cohort_id"]) if g.user.get("cohort_id") else None
    others = get("SELECT COUNT(*) AS n FROM sessions WHERE user_id = ? AND token != ?",
                 g.user["id"], request.cookies.get(COOKIE, ""))["n"]
    prefs = email_prefs(g.user["id"])
    return render_template("account.html", active="/account", tutor=tutor, cohort=cohort, others=others,
                           min_password=MIN_PASSWORD, errors=[],
                           choices=[(k, label, prefs.get(k, True)) for k, label in choices_for(g.user["role"])],
                           mandatory=mandatory_for(g.user["role"]))


@bp.post("/account/password")
@login_required
def change_password():
    """Change the signed-in user's password after checking the current one.
    On success: saves the new hash, deletes every other session (other devices are signed out, this one stays),
    and writes audit entries. Errors are flashed and nothing changes."""
    current, new, confirm = form("current"), request.form.get("new", ""), request.form.get("confirm", "")
    stored = get("SELECT password_hash FROM users WHERE id = ?", g.user["id"])["password_hash"]
    errors = []
    if not verify_password(request.form.get("current", ""), stored):
        errors.append("Your current password is not right.")
        audit("account.password_change_failed", g.user["email"])
    if len(new) < MIN_PASSWORD:
        errors.append(f"The new password needs at least {MIN_PASSWORD} characters.")
    elif new != confirm:
        errors.append("The two new passwords don't match.")
    # Compare against the raw field (not the stripped `current`) so this matches what verify_password checked.
    elif current and new == request.form.get("current"):
        errors.append("Choose a password that is different from your current one.")
    if errors:
        for e in errors:
            flash(e, "error")
        return redirect("/account")
    token = request.cookies.get(COOKIE, "")
    with tx():
        run("UPDATE users SET password_hash = ? WHERE id = ?", hash_password(new), g.user["id"])
        run("DELETE FROM sessions WHERE user_id = ? AND token != ?", g.user["id"], token)
    audit("account.password_changed", g.user["email"])
    flash("Password changed. Any other devices you were signed in on have been signed out.", "ok")
    return redirect("/account")


@bp.post("/account/notifications")
@login_required
def notification_prefs():
    """Save which notice kinds the user wants by email (ticked boxes named "email"). Portal notices always appear."""
    save_prefs(g.user["id"], g.user["role"], set(request.form.getlist("email")))
    flash("Saved. You’ll still see every notice here in the portal.", "ok")
    return redirect("/account#notices")


@bp.post("/account/sign-out-others")
@login_required
def sign_out_others():
    """Delete every session for this user except the current browser's, signing out their other devices."""
    run("DELETE FROM sessions WHERE user_id = ? AND token != ?", g.user["id"], request.cookies.get(COOKIE, ""))
    flash("Signed out of every other device.", "ok")
    return redirect("/account")
