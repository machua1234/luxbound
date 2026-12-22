"""Reset the database and load a realistic Cohort 9 pilot, with deadlines relative to now.

Run by `python -m luxbound seed`, on start-up when SEED_DEMO_IF_EMPTY=true and the DB is empty (Render demo), and by
the tests. `seed()` deletes the SQLite file, lets the schema be recreated on the next connection, then inserts:
a lead, two tutors and eight students, each set up to show one situation in the portal (see the README's demo table);
assignments, tickets, live-class attendance, help articles, office hours, weekly check-ins and ticket ratings;
some resolved history so Trends has weeks to chart; and an archived Cohort 8. All times are relative to now, so the
demo always looks current. Finally it runs the early-warning rules once so the queue and notices are populated.
"""
import os
from datetime import timedelta

from . import db
from .auth import hash_password
from .db import ensure_submission_rows, run
from .rules import run_rules
from .timeutil import DAY, HOUR, iso, now_iso, utcnow

PASSWORD = "luxdev123"


def seed() -> dict:
    """Wipe the database and load the demo data. Every account's password is PASSWORD.
    Returns the summary from the closing `run_rules()` call (what notices and follow-ups the demo produced)."""
    path = db.db_path()
    db.close()
    # Remove the database and its WAL side files; db.forget makes the schema get created again.
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(path + suffix):
            os.remove(path + suffix)
    db.forget(path)

    pw = hash_password(PASSWORD)
    now = utcnow()
    # Shorthands for timestamps relative to now, e.g. ago(3 * DAY) or ahead(18 * HOUR).
    ago = lambda d: iso(now - d)  # noqa: E731
    ahead = lambda d: iso(now + d)  # noqa: E731

    # Demo join codes (shown on the sign-up page in demo mode). A real cohort gets a random code on Admin → Sign-ups.
    cohort_id = run("INSERT INTO cohorts (name, created_at, join_code) VALUES (?, ?, ?)",
                    "Cohort 9", now_iso(), "COHORT-9JOIN").lastrowid
    run("INSERT INTO settings (key, value) VALUES ('tutor_join_code', 'TUTOR-JOIN')")

    def user(email, first, last, role, tutor_id=None):
        """Insert a Cohort 9 user who joined 60 days ago (before every deadline). Returns the new id."""
        return run("""INSERT INTO users (email, first_name, last_name, role, cohort_id, tutor_id, password_hash, created_at)
                      VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                   email, first, last, role, cohort_id, tutor_id, pw, ago(60 * DAY)).lastrowid

    user("lead@luxdevhq.test", "Amina", "Otieno", "lead")
    david = user("david@luxdevhq.test", "David", "Mbogo", "tutor")
    wanjiru = user("wanjiru@luxdevhq.test", "Wanjiru", "Njeri", "tutor")
    S = {
        "achieng": user("achieng@students.test", "Achieng", "Odhiambo", "student", david),
        "kevin": user("kevin@students.test", "Kevin", "Mwangi", "student", david),
        "faith": user("faith@students.test", "Faith", "Wambui", "student", david),
        "daniel": user("daniel@students.test", "Daniel", "Kiprop", "student", david),
        "grace": user("grace@students.test", "Grace", "Atieno", "student", wanjiru),
        "samuel": user("samuel@students.test", "Samuel", "Omondi", "student", wanjiru),
        "mercy": user("mercy@students.test", "Mercy", "Chebet", "student", wanjiru),
        "ian": user("ian@students.test", "Ian", "Mutua", "student", wanjiru),
    }

    # Assignments: three past weeks, a project due yesterday, one due in 18 hours (→ 24h reminder) and one next week.
    A = {}
    for key, code, title, week, kind, skill, due, deliverables in [
        ("w08", "W08-SQL", "Week 8 SQL joins assignment", 8, "assignment", "Joins", ago(17 * DAY), "GitHub link"),
        ("w09", "W09-CTE", "Week 9 CTEs assignment", 9, "assignment", "CTEs", ago(10 * DAY), "GitHub link"),
        ("w10", "W10-SQL", "Week 10 SQL assignment", 10, "assignment", "PostgreSQL imports", ago(3 * DAY), "GitHub link"),
        ("p1", "P1", "Project 1: Sales data pipeline", 10, "project", "Python", ago(1 * DAY),
         "GitHub link; README with setup steps; dashboard screenshot"),
        ("w11", "W11-PY", "Week 11 Python assignment", 11, "assignment", "Python", ahead(18 * HOUR), "GitHub link"),
        ("w12", "W12-PD", "Week 12 pandas assignment", 12, "assignment", "pandas", ahead(6 * DAY), "GitHub link; notebook export"),
    ]:
        A[key] = run("""INSERT INTO assignments (cohort_id, code, title, week, kind, skill, due_at, squad_url, deliverables, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                     cohort_id, code, title, week, kind, skill, due,
                     f"https://squad.example.com/luxdevhq/cohort-9/project-lab/{code.lower()}", deliverables, now_iso()).lastrowid
    ensure_submission_rows(cohort_id)

    def set_(student, a, status, **extra):
        """Set one student's submission for assignment key `a`, as if David had checked it 2 hours ago.
        Keyword arguments override or add columns (e.g. due_override_at, revision_items)."""
        fields = {"status": status, "verified_by": david, "verified_at": ago(2 * HOUR), "status_source": "tutor",
                  "updated_at": now_iso()} | extra
        cols = ", ".join(f"{k} = ?" for k in fields)
        run(f"UPDATE submissions SET {cols} WHERE student_id = ? AND assignment_id = ?", *fields.values(), student, A[a])

    unchecked = dict(verified_by=None, verified_at=None)
    # Default: everything past due is approved, the project awaits review, future work not checked yet.
    for sid in S.values():
        for a in ("w08", "w09", "w10"):
            set_(sid, a, "approved")
        set_(sid, "p1", "awaiting_review")
    # Achieng: one confirmed overdue assignment, project unchecked, Python due tomorrow, and a ticket open.
    set_(S["achieng"], "w10", "outstanding")
    set_(S["achieng"], "p1", "not_checked", **unchecked)
    # Kevin: two assignments overdue → catch-up flag for David.
    set_(S["kevin"], "w09", "outstanding")
    set_(S["kevin"], "w10", "outstanding")
    # Faith: revision requested with a resubmission deadline.
    set_(S["faith"], "w10", "revision_requested", revision_items="Query for question 4; README explaining the import steps",
         due_override_at=ahead(2 * DAY), override_reason="resubmission")
    # Daniel: project overdue → catch-up flag. Says he submitted Week 10.
    set_(S["daniel"], "p1", "outstanding")
    set_(S["daniel"], "w10", "student_claimed", student_note="Submitted on Sunday night, the link is in Project Lab.",
         status_source="student", **unchecked)
    # Grace & Mercy: Week 10 awaiting review / not yet checked.
    set_(S["grace"], "w10", "awaiting_review")
    set_(S["mercy"], "w10", "not_checked", **unchecked)
    # Ian has an extension on the project.
    set_(S["ian"], "p1", "outstanding", due_override_at=ahead(3 * DAY), override_reason="extension")

    def ticket(student, skill, a, created, trying, error, tried, assignee, status="awaiting_tutor"):
        """Insert a support ticket (optionally linked to assignment key `a`). Returns the ticket id."""
        return run("""INSERT INTO tickets (student_id, cohort_id, skill, trying_to_do, error_text, tried, assignment_id,
                      status, assignee_id, created_at, awaiting_since) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                   student, cohort_id, skill, trying, error, tried, A[a] if a else None, status, assignee, created, created).lastrowid

    # Three students hit the same PostgreSQL date error: enough to open a recurring issue (default threshold 3).
    copy_err = ('ERROR:  invalid input syntax for type date: "31/01/2024"\n'
                'CONTEXT:  COPY sales, line 2, column order_date: "31/01/2024"')
    ticket(S["achieng"], "PostgreSQL imports", "w10", ago(2 * HOUR), "Import sales.csv into the sales table with \\copy for the Week 10 assignment.",
           copy_err, "Re-saved the CSV as UTF-8 and checked the column order.", david)
    # Grace's ticket has waited four days with no reply → unanswered-ticket flag for the lead.
    ticket(S["grace"], "PostgreSQL imports", "w10", ago(4 * DAY), "Load the orders CSV into PostgreSQL using pgAdmin’s import tool.",
           copy_err, "Changed the column type to text — it imports but then I can’t filter by date.", wanjiru)
    ticket(S["samuel"], "PostgreSQL imports", None, ago(5 * HOUR), "Running COPY from the course dataset.",
           copy_err, "Searched the error, tried SET datestyle but not sure what value.", wanjiru)
    # A resolved ticket with a tutor reply; the CTE help article below is linked to it.
    resolved = ticket(S["ian"], "CTEs", "w09", ago(9 * DAY), "Chain two CTEs to compute monthly revenue growth.",
                      'ERROR:  syntax error at or near "WITH"', "Checked commas.", wanjiru, status="resolved")
    replied = ago(9 * DAY - 3 * HOUR)
    run("INSERT INTO ticket_messages (ticket_id, author_id, body, created_at) VALUES (?, ?, ?, ?)", resolved, wanjiru,
        "You only need one WITH — separate CTEs with commas: WITH a AS (...), b AS (...) SELECT ...", replied)
    run("UPDATE tickets SET first_reply_at = ?, resolved_at = ? WHERE id = ?", replied, ago(8 * DAY), resolved)

    # Live classes: everyone attends, except Mercy has missed the last two (→ check-in follow-up for Wanjiru),
    # Samuel missed the latest one, and Ian sent apologies once.
    classes = [("W08-LIVE", "Week 8 live class: SQL joins", 24), ("W09-LIVE", "Week 9 live class: CTEs", 17),
               ("W10-LIVE", "Week 10 live class: importing data", 10), ("W11-LIVE", "Week 11 live class: Python functions", 3)]
    exceptions = {("mercy", "W10-LIVE"): "absent", ("mercy", "W11-LIVE"): "absent", ("samuel", "W11-LIVE"): "absent",
                  ("ian", "W09-LIVE"): "excused", ("kevin", "W10-LIVE"): "late"}
    for code, title, days in classes:
        cs = run("INSERT INTO class_sessions (cohort_id, code, title, held_at, squad_url, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                 cohort_id, code, title, ago(days * DAY - 15 * HOUR),
                 f"https://squad.example.com/luxdevhq/cohort-9/recordings/{code.lower()}", now_iso()).lastrowid
        for name, sid in S.items():
            tutor = david if name in ("achieng", "kevin", "faith", "daniel") else wanjiru
            run("""INSERT INTO attendance (session_id, student_id, status, source, recorded_by, updated_at)
                   VALUES (?, ?, ?, 'tutor', ?, ?)""", cs, sid, exceptions.get((name, code), "present"), tutor, ago(days * DAY - 18 * HOUR))

    # Help articles students can find before opening a ticket.
    for skill, title, symptoms, body, author, ticket_id in [
        ("CTEs", "Chaining CTEs: use one WITH, separated by commas",
         'ERROR:  syntax error at or near "WITH"',
         "You only need one WITH at the start. Separate each CTE with a comma, and don’t put a semicolon between them:\n\n"
         "WITH monthly AS (\n  SELECT date_trunc('month', order_date) AS month, SUM(amount) AS revenue FROM sales GROUP BY 1\n),\n"
         "growth AS (\n  SELECT month, revenue, revenue - LAG(revenue) OVER (ORDER BY month) AS change FROM monthly\n)\n"
         "SELECT * FROM growth;\n\nThe Week 9 recording in Squad walks through this from 00:42:10.", wanjiru, resolved),
        ("Python", "pip install fails with “externally-managed-environment”",
         "error: externally-managed-environment\n× This environment is externally managed",
         "Your system Python is protected, so install packages into a virtual environment for the project instead:\n\n"
         "python3 -m venv .venv\nsource .venv/bin/activate      (Windows: .venv\\Scripts\\activate)\npip install pandas\n\n"
         "Activate the environment each time you open a new terminal. In VS Code, choose the .venv interpreter "
         "(Ctrl+Shift+P → Python: Select Interpreter).", david, None),
    ]:
        run("""INSERT INTO articles (skill, title, symptoms, body, ticket_id, author_id, views, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""", skill, title, symptoms, body, ticket_id, author, 6, ago(8 * DAY), ago(8 * DAY))
    run("INSERT INTO article_feedback (article_id, user_id, helpful, created_at) VALUES (1, ?, 1, ?), (1, ?, 1, ?)",
        S["samuel"], ago(6 * DAY), S["grace"], ago(5 * DAY))

    # Earlier tickets, all resolved, so Trends has a few weeks of reply times to show.
    for student, skill, days, reply_h, tutor, trying in [
        ("kevin", "Joins", 45, 3, david, "LEFT JOIN returns duplicate rows for customers with several orders."),
        ("grace", "Environment setup", 40, 30, wanjiru, "pgAdmin won’t connect to the local server."),
        ("faith", "Git & GitHub", 33, 5, david, "git push is rejected with ‘non-fast-forward’."),
        ("samuel", "Joins", 31, 52, wanjiru, "Self join to find each employee’s manager."),
        ("daniel", "Excel", 26, 4, david, "XLOOKUP returns #N/A for values that are there."),
        ("mercy", "Window functions", 19, 20, wanjiru, "Running total resets every month by mistake."),
        ("achieng", "CTEs", 12, 2, david, "Recursive CTE never stops."),
    ]:
        created = ago(days * DAY - 9 * HOUR)
        tid = ticket(S[student], skill, None, created, trying, "", "Searched the error and re-read the notes.", tutor, status="resolved")
        # reply_h = hours to the first reply; slow ones (over 30h) are marked as escalated to the lead.
        replied_at = iso(now - days * DAY + 9 * HOUR + reply_h * HOUR)
        run("INSERT INTO ticket_messages (ticket_id, author_id, body, created_at) VALUES (?, ?, ?, ?)", tid, tutor,
            "Here’s what’s going on, and how to fix it. Try it and tell me if it works.", replied_at)
        run("UPDATE tickets SET first_reply_at = ?, resolved_at = ?, escalated_at = ? WHERE id = ?",
            replied_at, iso(now - days * DAY + 9 * HOUR + (reply_h + 20) * HOUR), replied_at if reply_h > 30 else None, tid)

    # Earlier early-warning flags, now closed.
    for student, kind, days, owner, action in [
        ("daniel", "catch_up", 38, david, "2 required assignments overdue. Agree a catch-up plan."),
        ("samuel", "catch_up", 30, wanjiru, "1 required project overdue. Agree a catch-up plan."),
        ("samuel", "ticket_sla", 30, wanjiru, "Ticket had no tutor reply for over a working day."),
        ("ian", "attendance", 23, wanjiru, "Missed 2 live classes in a row. Check in."),
    ]:
        run("""INSERT INTO followups (kind, owner_id, student_id, next_action, due_at, status, created_at, done_at, done_note)
               VALUES (?, ?, ?, ?, ?, 'done', ?, ?, 'Resolved')""",
            kind, owner, S[student], action, ago((days - 2) * DAY), ago(days * DAY), ago((days - 3) * DAY))

    # Office hours: two weeks of free slots for each tutor, some booked, and a history of past ones.
    from . import officehours as oh
    from .timeutil import EAT
    # Slots start on the next weekday (in EAT), with a second session two weekdays after that.
    local = now.astimezone(EAT) + DAY
    while local.weekday() >= 5:
        local += DAY
    day = local.strftime("%Y-%m-%d")
    for tutor, start, end, where in [(david, "14:00", "16:00", "https://meet.google.com/lux-david-oh"),
                                     (wanjiru, "17:00", "18:30", "https://meet.google.com/lux-wanjiru-oh")]:
        oh.create_slots(tutor, day, start, end, 30, where, 2, at=now)
        # A second weekly session two days later.
        later = (local + 2 * DAY)
        while later.weekday() >= 5:
            later += DAY
        oh.create_slots(tutor, later.strftime("%Y-%m-%d"), start, end, 30, where, 2, at=now)

    def first_free(tutor):
        """Id of the tutor's earliest open slot with no active booking."""
        return db.get("""SELECT sl.id FROM office_slots sl WHERE sl.tutor_id = ? AND sl.status = 'open'
                         AND NOT EXISTS (SELECT 1 FROM bookings b WHERE b.slot_id = sl.id AND b.status != 'cancelled')
                         ORDER BY sl.starts_at LIMIT 1""", tutor)["id"]

    users_by_id = {r["id"]: r for r in db.all_("SELECT * FROM users")}
    oh.book(users_by_id[S["daniel"]], first_free(david), "Going through Project 1 feedback before I resubmit.", at=now)
    oh.book(users_by_id[S["mercy"]], first_free(wanjiru), "Catching up on the Week 10 and 11 classes I missed.", at=now)

    def past_booking(tutor, student, days_ago, status, topic, note=None):
        """Insert a slot at 14:00 EAT `days_ago` days back and a booking for it with the given status
        (attended / no_show / booked); non-booked ones are marked by the tutor an hour after the start."""
        start = (now - days_ago * DAY).astimezone(EAT).replace(hour=14, minute=0, second=0, microsecond=0)
        sl = run("INSERT INTO office_slots (tutor_id, starts_at, ends_at, location, created_at) VALUES (?, ?, ?, ?, ?)",
                 tutor, iso(start), iso(start + timedelta(minutes=30)), "https://meet.google.com/lux-oh",
                 iso(start - 7 * DAY)).lastrowid
        run("""INSERT INTO bookings (slot_id, student_id, topic, status, created_at, marked_at, marked_by, outcome_note)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", sl, S[student], topic, status, iso(start - 2 * DAY),
            None if status == "booked" else iso(start + HOUR), None if status == "booked" else tutor, note)

    past_booking(wanjiru, "grace", 26, "attended", "Setting up pgAdmin", "Fixed the connection settings together.")
    past_booking(david, "kevin", 19, "attended", "Week 8 joins questions", "Walked through LEFT vs INNER join.")
    past_booking(wanjiru, "samuel", 12, "no_show", "Self joins")
    past_booking(david, "achieng", 6, "attended", "\\copy fails on the date column", "Showed SET datestyle = 'DMY'.")
    past_booking(david, "kevin", 5, "no_show", "Catching up Weeks 9 and 10")
    past_booking(david, "faith", 1, "booked", "Week 10 revision: question 4")  # not marked yet → follow-up for David

    # Cohort 8 finished two months ago and is archived: read-only, no reminders, hidden from staff lists by default.
    c8 = run("INSERT INTO cohorts (name, created_at, status, archived_at) VALUES (?, ?, 'archived', ?)",
             "Cohort 8", ago(200 * DAY), ago(60 * DAY)).lastrowid
    old = []
    for email, first, last in [("brian@students.test", "Brian", "Kamau"), ("lucy@students.test", "Lucy", "Wanjiku"),
                               ("peter@students.test", "Peter", "Ochieng")]:
        old.append(run("""INSERT INTO users (email, first_name, last_name, role, cohort_id, tutor_id, password_hash, created_at)
                          VALUES (?, ?, ?, 'student', ?, ?, ?, ?)""", email, first, last, c8, david, pw, ago(200 * DAY)).lastrowid)
    for code, title, days in [("W01-XL", "Week 1 Excel basics", 180), ("W02-SQL", "Week 2 SQL select", 173), ("P1", "Project 1: Sales report", 120)]:
        aid = run("""INSERT INTO assignments (cohort_id, code, title, week, kind, skill, due_at, squad_url, deliverables, created_at)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", c8, code, title, int(code[1:3]) if code.startswith("W") else 10,
                  "project" if code == "P1" else "assignment", "Excel" if "XL" in code else "Joins", ago(days * DAY),
                  f"https://squad.example.com/luxdevhq/cohort-8/project-lab/{code.lower()}", "GitHub link", ago(200 * DAY)).lastrowid
        db.ensure_submission_rows(c8)
        run("UPDATE submissions SET status = 'approved', verified_by = ?, verified_at = ?, status_source = 'tutor' WHERE assignment_id = ?",
            david, ago((days - 3) * DAY), aid)

    # Weekly check-ins for the last three weeks and this one. Kevin is struggling and asks for contact (→ follow-up
    # for David); Mercy has gone quiet for two weeks (→ follow-up for Wanjiru).
    from . import checkins as ci
    from .timeutil import parse
    this_week = ci.week_of(now)
    weeks = [ci.week_of(now - w * 7 * DAY) for w in (3, 2, 1)]
    pulses = {
        "achieng": ([4, 3, 3], (3, "6–10 hours", "The \\copy date problem is slowing me down.", False)),
        "kevin": ([3, 2, 2], None),
        "faith": ([4, 4, 4], None),
        "daniel": ([3, 3, 4], (4, "6–10 hours", "", False)),
        "grace": ([5, 4, 4], (4, "Over 10 hours", "", False)),
        "samuel": ([3, 3, 3], None),
        "mercy": ([4, None, None], None),
        "ian": ([4, 5, 4], (5, "6–10 hours", "", False)),
    }
    for name, (past, current) in pulses.items():
        for week, score in zip(weeks, past):
            when = iso(parse(week + "T16:00:00+00:00") + 2 * DAY)  # Wednesday evening EAT
            # A missed week: store only the check-in reminder, so the rules see two weeks asked and unanswered.
            if score is None:
                run("""INSERT INTO notifications (user_id, kind, title, body, link, dedupe_key, created_at, email_status)
                       VALUES (?, 'checkin', 'How’s your week going? 30-second check-in', 'Weekly check-in reminder.', '/checkin', ?, ?, 'logged')""",
                    S[name], f"checkin-ask:{week}:{S[name]}", iso(parse(week + "T13:00:00+00:00") + 3 * DAY))
                continue
            run("INSERT INTO checkins (student_id, week, confidence, hours, created_at) VALUES (?, ?, ?, ?, ?)",
                S[name], week, score, "3–6 hours" if score <= 3 else "6–10 hours", when)
        if current:
            score, hours, blockers, contact = current
            run("""INSERT INTO checkins (student_id, week, confidence, hours, blockers, wants_contact, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""", S[name], this_week, score, hours, blockers or None, int(contact), ago(3 * HOUR))
    users_by_id = {r["id"]: r for r in db.all_("SELECT * FROM users")}
    # Kevin's check-in goes through the real code path so his low confidence and request for contact raise a follow-up.
    ci.record(users_by_id[S["kevin"]], 2, "Under 3 hours", "I’m behind on Weeks 9 and 10 and work has been busy.", True, at=now)

    # Ratings for help on resolved tickets. Samuel waited two days and says so (→ follow-up for the lead).
    for name, skill, rating, comment in [("ian", "CTEs", 5, "Clear and quick, thank you."), ("kevin", "Joins", 4, ""),
                                         ("faith", "Git & GitHub", 5, ""), ("daniel", "Excel", 4, ""),
                                         ("samuel", "Joins", 2, "It took two days to get an answer and I lost time on the assignment.")]:
        t = db.get("SELECT * FROM tickets WHERE student_id = ? AND skill = ? AND status = 'resolved'", S[name], skill)
        # The low rating is dated now (it raises a follow-up for the lead); the others an hour after the ticket was resolved.
        ci.rate_ticket(t, users_by_id[S[name]], rating, comment, at=now if rating <= 2 else parse(t["resolved_at"]) + HOUR)

    return run_rules()
