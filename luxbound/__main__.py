"""Command line: python -m luxbound [run|dev|seed|rules|backup|check|mail-test EMAIL]. With no command, runs the portal.

Loads .env first, then either runs a one-off command (seed the demo, run the rules once, take a backup, print the
production readiness checklist, send a test email) and exits, or starts the web server:
- `run` (default) serves the app with waitress and starts a background thread that runs the early-warning rules
  (rules.run_rules) and the nightly backup check (backup.maybe_nightly) every RULES_INTERVAL_MIN minutes.
- `dev` uses Flask's reloading debug server instead.
Imports of app modules happen inside functions so .env is loaded before any of them read environment variables.
"""
import argparse
import json
import os
import sys
import threading
import time

from dotenv import load_dotenv


def start_scheduler():
    """Run the early-warning rules every RULES_INTERVAL_MIN minutes (and once shortly after start)."""
    from .rules import run_rules

    every = float(os.environ.get("RULES_INTERVAL_MIN") or 15) * 60

    def loop():
        """Thread body: forever run the rules, then maybe take the nightly backup, then sleep. Errors are printed, not raised."""
        time.sleep(3)  # give the server a moment to start before the first run
        while True:
            try:
                print("[rules]", json.dumps(run_rules()), flush=True)
            except Exception as err:  # noqa: BLE001 — keep the scheduler alive
                print("[rules] failed:", err, file=sys.stderr, flush=True)
            try:
                from .backup import maybe_nightly
                done = maybe_nightly()
                if done:
                    print("[backup] saved", done["path"], flush=True)
            except Exception as err:  # noqa: BLE001
                print("[backup] failed:", err, file=sys.stderr, flush=True)
            time.sleep(every)

    # Daemon thread, so it stops when the server process exits.
    threading.Thread(target=loop, name="rules", daemon=True).start()


def main(argv=None):
    """Parse the command line and run the chosen command; with no command, start the portal server."""
    load_dotenv()
    parser = argparse.ArgumentParser(prog="python -m luxbound", description="LuxDevHQ Progress & Support")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("run", help="start the portal (default)")
    sub.add_parser("dev", help="start with auto-reload on code changes")
    sub.add_parser("seed", help="reset the database and load the Cohort 9 demo")
    sub.add_parser("rules", help="run the early-warning rules once")
    sub.add_parser("backup", help="save a backup of the database now")
    sub.add_parser("check", help="production readiness checklist (exit code 1 if anything must be fixed)")
    mt = sub.add_parser("mail-test", help="send a test email using your SMTP settings")
    mt.add_argument("email")
    args = parser.parse_args(argv)

    from . import create_app

    if args.cmd == "seed":
        from .seed import PASSWORD, seed

        print("Seeded Cohort 9. Rules:", json.dumps(seed(), indent=2))
        print(f'\nSign in with password "{PASSWORD}":')
        print("  Cohort lead  lead@luxdevhq.test")
        print("  Tutor        david@luxdevhq.test  /  wanjiru@luxdevhq.test")
        print("  Students     achieng@students.test, kevin@…, faith@…, daniel@…, grace@…, samuel@…, mercy@…, ian@students.test")
        return
    if args.cmd == "rules":
        from .rules import run_rules

        print(json.dumps(run_rules(), indent=2))
        return
    if args.cmd == "backup":
        from .backup import backup_now

        b = backup_now()
        print(f"Saved {b['path']} ({b['size'] // 1024} KB).")
        return
    if args.cmd == "check":
        from .security import readiness

        checks = readiness()
        for level, title, advice in checks:
            print({"ok": "  ok  ", "warn": " WARN ", "fail": " FAIL "}[level], title)
            if advice:
                print("        " + advice)
        failing = sum(1 for c in checks if c[0] == "fail")
        print(f"\n{failing} to fix, {sum(1 for c in checks if c[0] == 'warn')} to review.")
        sys.exit(1 if failing else 0)
    if args.cmd == "mail-test":
        from .mailer import send_mail, transport_name

        if transport_name() == "outbox-only":
            sys.exit("Neither BREVO_API_KEY nor SMTP_HOST is set — emails are only recorded in the outbox.")
        try:
            send_mail(args.email, "LuxDevHQ Progress & Support — test email", "If you can read this, email sending works.")
        except Exception as err:  # noqa: BLE001
            sys.exit(f"Sending failed: {err}")
        print(f"Sent to {args.email}.")
        return

    # Used on the free Render demo, where the database is wiped on every restart.
    if os.environ.get("SEED_DEMO_IF_EMPTY", "").lower() == "true":
        from .db import get
        from .seed import seed

        if not get("SELECT 1 FROM users LIMIT 1"):
            print("Empty database: loading the Cohort 9 demo.", json.dumps(seed()), flush=True)

    port = int(os.environ.get("PORT") or 3000)
    host = os.environ.get("HOST") or "127.0.0.1"
    app = create_app()
    if args.cmd == "dev":
        # The reloader runs this code twice (a watcher and the real server). Only start the scheduler in the
        # real server process, which Werkzeug marks with WERKZEUG_RUN_MAIN, so the rules don't run twice.
        if os.environ.get("WERKZEUG_RUN_MAIN") == "true":
            start_scheduler()
        app.run(host=host, port=port, debug=True)
        return
    start_scheduler()
    from waitress import serve

    print(f"LuxDevHQ Progress & Support → http://localhost:{port}", flush=True)
    serve(app, host=host, port=port, threads=8)


if __name__ == "__main__":
    main()
