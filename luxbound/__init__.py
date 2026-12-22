"""LuxDevHQ Progress & Support — a standalone student accountability portal alongside Squad."""
import os
import secrets

from flask import Flask, flash, g, redirect, render_template, request

from . import ui
from .auth import check_csrf, load_user
from .cohorts import guard_staff_writes, load_view
from .security import audit_staff_writes


def upload_dir() -> str:
    return os.path.abspath(os.environ.get("UPLOAD_DIR") or "uploads")


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SESSION_SECRET") or secrets.token_hex(32),
        MAX_CONTENT_LENGTH=6 * 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_NAME="lp_flash",
        COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "").lower() == "true",
        SHOW_DEMO_LOGINS=os.environ.get("FLASK_ENV", os.environ.get("NODE_ENV", "")) != "production",
    )
    app.config["SESSION_COOKIE_SECURE"] = app.config["COOKIE_SECURE"]
    if test_config:
        app.config.update(test_config)
    os.makedirs(upload_dir(), exist_ok=True)
    if os.environ.get("TRUST_PROXY", "").lower() == "true":
        # Behind one HTTPS reverse proxy (Render, nginx): use the real client IP and scheme.
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    app.jinja_env.globals.update(ui.GLOBALS)
    app.jinja_env.filters.update(ui.FILTERS)

    app.before_request(load_user)
    app.before_request(check_csrf)
    app.before_request(load_view)
    app.before_request(guard_staff_writes)

    @app.before_request
    def archived_is_read_only():
        # A finished cohort's students can still sign in and look, but not change anything.
        if (request.method == "POST" and g.get("cohort_archived") and request.endpoint
                and not request.endpoint.startswith(("auth.", "account."))):
            flash(f"{g.student_cohort['name']} has finished, so your record is read-only now.", "error")
            return redirect(request.referrer if (request.referrer or "").startswith(request.host_url) else "/progress")

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        resp.headers.setdefault("Content-Security-Policy",
                                "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; "
                                "form-action 'self'; base-uri 'self'; object-src 'none'")
        if app.config["COOKIE_SECURE"]:
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if g.get("user") and request.endpoint != "static":
            resp.headers.setdefault("Cache-Control", "no-store")  # private pages shouldn't sit in shared caches
        return resp

    app.after_request(audit_staff_writes)

    from .views import (account, attendance, auth as auth_views, checkins as checkin_views, help as help_views, lead, manage, office_hours, reports, staff,
                        student, support, timeline, trends, workload)
    for bp in (auth_views.bp, account.bp, manage.bp, reports.bp, workload.bp, timeline.bp, attendance.bp, help_views.bp, trends.bp, office_hours.bp, checkin_views.bp, lead.bp, staff.bp, support.bp, student.bp):
        app.register_blueprint(bp)

    @app.get("/")
    def home():
        if not g.user:
            return redirect("/login")
        return redirect({"student": "/progress", "tutor": "/queue", "lead": "/overview"}[g.user["role"]])

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    def message(title, text, code):
        return render_template("message.html", title=title, text=text), code

    app.register_error_handler(403, lambda e: message("No access", e.description if e.description and "expired" in e.description
                                                      else "You don’t have access to this page.", 403))
    app.register_error_handler(404, lambda e: message("Not found", "That page doesn’t exist, or you don’t have access to it.", 404))
    app.register_error_handler(413, lambda e: message("File too large", "Files must be under 5 MB.", 413))
    app.register_error_handler(500, lambda e: message("Something went wrong", "Please try again. If it keeps happening, tell your tutor.", 500))
    return app
