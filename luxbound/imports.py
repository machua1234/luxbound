"""Weekly roster, assignment and (later) Squad status imports from CSV.

Used by the lead's import pages (`views/lead.py`): the uploaded file goes through `parse_csv()`, then one of the
`import_*` functions, which each return (created, updated, errors). Errors are per-row messages ("row 3: ...", counting
the header as row 1) and bad rows are skipped while the rest still import. Each import runs in one transaction.
- Roster: creates or updates students/tutors (matched by email) and emails invites to new accounts.
- Assignments: creates or updates assignments (matched by cohort + code).
- Squad statuses: moves submissions to awaiting_review / outstanding / approved, never undoing a tutor's review.
- Attendance: records who came to each live class, creating the class session the first time its code is seen.
After roster and assignment imports, `ensure_submission_rows()` gives every student a row for every assignment.
"""
import csv
import io
import re

from .accounts import send_invite  # noqa: F401 — re-exported for older imports
from .db import all_, ensure_submission_rows, get, run, tx
from .timeutil import now_iso, parse_import_date

# Loose sanity check (something@something.tld), not full RFC validation.
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Squad export status → portal submission status. A Squad "submitted" still needs a tutor review.
EXPORT_STATUS = {"submitted": "awaiting_review", "not_submitted": "outstanding", "missing": "outstanding",
                 "approved": "approved"}


def parse_csv(data: bytes | str) -> list[dict]:
    """Rows as dicts keyed by lower-cased, underscored header. Handles a UTF-8 BOM."""
    # Excel often saves CSVs with a byte-order mark; strip it so the first header name matches.
    text = data.decode("utf-8-sig") if isinstance(data, bytes) else data.lstrip("﻿")
    reader = csv.reader(io.StringIO(text))
    # Drop blank lines, then normalise headers: "First Name" → "first_name".
    rows = [r for r in reader if any(c.strip() for c in r)]
    if not rows:
        return []
    header = [re.sub(r"\s+", "_", h.strip().lower()) for h in rows[0]]
    return [{h: (r[i].strip() if i < len(r) else "") for i, h in enumerate(header)} for r in rows[1:]]


def import_roster(rows, cohort, deactivate_missing=False):
    """Create or update users from a roster CSV (email, first_name, last_name, role, tutor_email) in `cohort`.
    With `deactivate_missing`, active students in the cohort who aren't in the file are deactivated.
    Invites are emailed to new accounts after the transaction commits. Returns (created, updated, errors)."""
    created = updated = 0
    errors, invites = [], []
    with tx():
        seen = set()
        for i, row in enumerate(rows, start=2):
            email = row.get("email", "").lower()
            if not EMAIL_RE.match(email) or not row.get("first_name"):
                errors.append(f"row {i}: email and first_name required")
                continue
            # Anything other than tutor/lead (including blank) is treated as a student.
            role = row.get("role") if row.get("role") in ("tutor", "lead") else "student"
            tutor = None
            if row.get("tutor_email"):
                tutor = get("SELECT id FROM users WHERE email = ? AND role IN ('tutor','lead')", row["tutor_email"])
                if not tutor:
                    errors.append(f"row {i}: tutor {row['tutor_email']} not found (import tutors first)")
            tutor_id = tutor["id"] if tutor else None
            seen.add(email)
            existing = get("SELECT * FROM users WHERE email = ?", email)
            if existing:
                # Existing user: update details and reactivate; keep their current tutor if the row names none.
                run("""UPDATE users SET first_name = ?, last_name = ?, cohort_id = ?, tutor_id = COALESCE(?, tutor_id),
                       active = 1 WHERE id = ?""",
                    row["first_name"], row.get("last_name", ""), cohort["id"], tutor_id, existing["id"])
                updated += 1
            else:
                cur = run("""INSERT INTO users (email, first_name, last_name, role, cohort_id, tutor_id, created_at)
                             VALUES (?, ?, ?, ?, ?, ?, ?)""",
                          email, row["first_name"], row.get("last_name", ""), role, cohort["id"], tutor_id, now_iso())
                invites.append(cur.lastrowid)
                created += 1
        if deactivate_missing and seen:
            for u in all_("SELECT id, email FROM users WHERE cohort_id = ? AND role = 'student' AND active = 1", cohort["id"]):
                if u["email"].lower() not in seen:
                    run("UPDATE users SET active = 0 WHERE id = ?", u["id"])
        ensure_submission_rows(cohort["id"])
    # Sent outside the transaction so emails only go out once the new accounts are saved.
    for uid in invites:
        send_invite(uid)
    return created, updated, errors


def import_assignments(rows, cohort):
    """Create or update assignments from a CSV (code, title, week, kind, skill, required, due_at, squad_url,
    deliverables). Rows match existing assignments by cohort + code. Returns (created, updated, errors)."""
    created = updated = 0
    errors = []
    with tx():
        for i, row in enumerate(rows, start=2):
            due = parse_import_date(row.get("due_at"))
            if not row.get("code") or not row.get("title") or not due:
                errors.append(f"row {i}: code, title and a valid due_at required")
                continue
            kind = "project" if row.get("kind") == "project" else "assignment"
            # Required unless the file explicitly says otherwise; only required work is chased by the rules.
            required = 0 if row.get("required", "").lower() in ("0", "no", "false", "optional") else 1
            week = int(row["week"]) if row.get("week", "").isdigit() else None
            values = (row["title"], week, kind, row.get("skill", ""), required, due, row.get("squad_url", ""),
                      row.get("deliverables", ""))
            existing = get("SELECT id FROM assignments WHERE cohort_id = ? AND code = ?", cohort["id"], row["code"])
            if existing:
                run("""UPDATE assignments SET title = ?, week = ?, kind = ?, skill = ?, required = ?, due_at = ?,
                       squad_url = ?, deliverables = ? WHERE id = ?""", *values, existing["id"])
                updated += 1
            else:
                run("""INSERT INTO assignments (title, week, kind, skill, required, due_at, squad_url, deliverables,
                       cohort_id, code, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    *values, cohort["id"], row["code"], now_iso())
                created += 1
        ensure_submission_rows(cohort["id"])
    return created, updated, errors


def import_statuses(rows, cohort, actor_id):
    """Squad export: email, assignment_code, status. Never downgrades something a tutor already reviewed."""
    updated = 0
    errors = []
    now = now_iso()
    with tx():
        for i, row in enumerate(rows, start=2):
            status = EXPORT_STATUS.get(row.get("status", "").lower())
            s = get("""SELECT s.* FROM submissions s JOIN assignments a ON a.id = s.assignment_id
                       JOIN users u ON u.id = s.student_id
                       WHERE u.email = ? AND a.code = ? AND a.cohort_id = ?""",
                    row.get("email", ""), row.get("assignment_code", ""), cohort["id"])
            if not s or not status:
                errors.append(f"row {i}: unknown student/assignment/status")
                continue
            # A tutor's review outranks the export: don't overwrite approved / revision requested with an older Squad state.
            if s["status"] in ("approved", "revision_requested") and status != "approved":
                continue
            # No change → no event row, so re-importing the same file is harmless.
            if s["status"] == status:
                continue
            run("UPDATE submissions SET status = ?, status_source = 'squad_export', verified_at = ?, updated_at = ? WHERE id = ?",
                status, now, now, s["id"])
            run("""INSERT INTO submission_events (submission_id, actor_id, from_status, to_status, note, created_at)
                   VALUES (?, ?, ?, ?, 'Squad export', ?)""", s["id"], actor_id, s["status"], status, now)
            updated += 1
    # Status imports never create rows, so "created" is always 0 (keeps the same return shape as the others).
    return 0, updated, errors


# Accepted spellings in an attendance CSV → stored attendance status.
ATTENDANCE_STATUS = {
    "present": "present", "attended": "present", "yes": "present", "y": "present", "1": "present", "joined": "present",
    "late": "late", "absent": "absent", "no": "absent", "n": "absent", "0": "absent", "missed": "absent",
    "excused": "excused", "apology": "excused",
}


def import_attendance(rows, cohort, actor_id, absent_missing=False):
    """Squad attendance: email, session_code, session_date, session_title, status (present/late/absent/excused).
    Never overwrites what a tutor recorded by hand. With absent_missing, students not listed for a class are absent."""
    created = updated = 0
    errors = []
    now = now_iso()
    # Cache of session code → class_sessions row (None if the code could not be created), so each is looked up once.
    sessions = {}
    with tx():
        for i, row in enumerate(rows, start=2):
            # Normalise codes like "w10 live" → "W10-LIVE" so they match sessions created earlier.
            code = re.sub(r"\s+", "-", row.get("session_code", "").strip().upper())
            if not code:
                errors.append(f"row {i}: session_code required")
                continue
            if code not in sessions:
                s = get("SELECT * FROM class_sessions WHERE cohort_id = ? AND code = ?", cohort["id"], code)
                if not s:
                    date = row.get("session_date", "").strip()
                    # A date without a time defaults to 18:00, the usual live-class time.
                    held = parse_import_date(date if " " in date or "T" in date or not date else date + " 18:00")
                    if not held:
                        errors.append(f"row {i}: new session {code} needs a session_date like 2026-12-10 18:00")
                        sessions[code] = None
                        continue
                    sid = run("""INSERT INTO class_sessions (cohort_id, code, title, held_at, created_at) VALUES (?, ?, ?, ?, ?)""",
                              cohort["id"], code, row.get("session_title") or code, held, now).lastrowid
                    s = get("SELECT * FROM class_sessions WHERE id = ?", sid)
                sessions[code] = s
            s = sessions[code]
            if not s:
                continue
            status = ATTENDANCE_STATUS.get(row.get("status", "").strip().lower())
            student = get("SELECT * FROM users WHERE email = ? AND role = 'student' AND cohort_id = ?",
                          row.get("email", "").strip(), cohort["id"])
            if not student or not status:
                errors.append(f"row {i}: unknown student or status")
                continue
            created_n, updated_n = _record_attendance(s["id"], student["id"], status, "import", actor_id, now)
            created += created_n
            updated += updated_n
        # Students who were in the cohort when the class was held but have no row for it get marked absent.
        if absent_missing:
            for s in (x for x in sessions.values() if x):
                for st in all_("""SELECT id FROM users WHERE role = 'student' AND active = 1 AND cohort_id = ? AND created_at <= ?
                                  AND id NOT IN (SELECT student_id FROM attendance WHERE session_id = ?)""",
                               cohort["id"], s["held_at"], s["id"]):
                    run("""INSERT INTO attendance (session_id, student_id, status, source, recorded_by, updated_at)
                           VALUES (?, ?, 'absent', 'import', ?, ?)""", s["id"], st["id"], actor_id, now)
                    created += 1
    return created, updated, errors


def _record_attendance(session_id, student_id, status, source, actor_id, now):
    """Insert or update one attendance mark. Returns (created, updated) as 0/1 counts.
    A mark a tutor entered by hand is never overwritten by an import; unchanged marks are left alone.
    Also used by the attendance page in `views/attendance.py` with source "tutor"."""
    old = get("SELECT * FROM attendance WHERE session_id = ? AND student_id = ?", session_id, student_id)
    if not old:
        run("""INSERT INTO attendance (session_id, student_id, status, source, recorded_by, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)""", session_id, student_id, status, source, actor_id, now)
        return 1, 0
    if (old["source"] == "tutor" and source != "tutor") or old["status"] == status:
        return 0, 0
    run("UPDATE attendance SET status = ?, source = ?, recorded_by = ?, updated_at = ? WHERE session_id = ? AND student_id = ?",
        status, source, actor_id, now, session_id, student_id)
    return 0, 1
