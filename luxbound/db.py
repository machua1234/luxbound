"""SQLite access. One connection per thread; the schema is created on first use.

Every other module uses the small helpers here instead of sqlite3 directly:
- `get(sql, *params)` returns one row as a dict (or None), `all_(...)` a list of dicts, `run(...)` the cursor
  (for INSERT/UPDATE/DELETE, `lastrowid` and `rowcount`).
- `tx()` wraps several writes in one transaction; nested `tx()` calls join the outer one.
The connection is in autocommit mode (isolation_level=None), so each statement outside `tx()` commits on its own.
The first connection to a database file turns on WAL mode, runs `_migrate` for columns added later, then runs
SCHEMA (all CREATE ... IF NOT EXISTS, so it's safe on an existing database). DB_PATH picks the file.
"""
import os
import sqlite3
import threading
from contextlib import contextmanager

from .timeutil import now_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS cohorts (
  id INTEGER PRIMARY KEY,
  name TEXT UNIQUE NOT NULL,
  created_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','archived')),  -- archived = finished, read-only
  archived_at TEXT,
  join_code TEXT  -- students sign up with this code (signup.py); NULL = sign-up turned off for this cohort
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_cohorts_join_code ON cohorts(join_code) WHERE join_code IS NOT NULL;

CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY,
  email TEXT UNIQUE NOT NULL COLLATE NOCASE,
  first_name TEXT NOT NULL,
  last_name TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL CHECK (role IN ('student','tutor','lead')),
  cohort_id INTEGER REFERENCES cohorts(id),
  tutor_id INTEGER REFERENCES users(id),
  password_hash TEXT,
  active INTEGER NOT NULL DEFAULT 1,
  signup_pending INTEGER NOT NULL DEFAULT 0,  -- 1 = signed up as a tutor, waiting for the lead to approve
  email_verified INTEGER NOT NULL DEFAULT 1,  -- 0 = signed up but hasn't clicked the confirmation link yet
  created_at TEXT NOT NULL
);

-- Small portal-wide settings, e.g. the tutor sign-up code.
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tokens (
  token TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  purpose TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  used_at TEXT
);

-- Required weekly assignments and projects. The brief and submission live in Squad.
CREATE TABLE IF NOT EXISTS assignments (
  id INTEGER PRIMARY KEY,
  cohort_id INTEGER NOT NULL REFERENCES cohorts(id),
  code TEXT NOT NULL,
  title TEXT NOT NULL,
  week INTEGER,
  kind TEXT NOT NULL CHECK (kind IN ('assignment','project')),
  skill TEXT NOT NULL DEFAULT '',
  required INTEGER NOT NULL DEFAULT 1,
  due_at TEXT NOT NULL,
  squad_url TEXT NOT NULL DEFAULT '',
  deliverables TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE (cohort_id, code)
);

-- Submission status: what the student owes. Kept separate from support status.
CREATE TABLE IF NOT EXISTS submissions (
  id INTEGER PRIMARY KEY,
  assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
  student_id INTEGER NOT NULL REFERENCES users(id),
  status TEXT NOT NULL DEFAULT 'not_checked' CHECK (status IN
    ('not_checked','student_claimed','outstanding','awaiting_review','revision_requested','approved')),
  due_override_at TEXT,          -- approved extension / resubmission / catch-up deadline; used for reminders
  override_reason TEXT,          -- extension | resubmission | catch_up
  revision_items TEXT,
  student_note TEXT,
  verified_by INTEGER REFERENCES users(id),
  verified_at TEXT,
  status_source TEXT,            -- tutor | student | squad_export
  updated_at TEXT NOT NULL,
  UNIQUE (assignment_id, student_id)
);

CREATE TABLE IF NOT EXISTS submission_events (
  id INTEGER PRIMARY KEY,
  submission_id INTEGER NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
  actor_id INTEGER REFERENCES users(id),
  from_status TEXT,
  to_status TEXT,
  note TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issues (
  id INTEGER PRIMARY KEY,
  cohort_id INTEGER NOT NULL REFERENCES cohorts(id),
  skill TEXT NOT NULL,
  title TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','fix_shared','resolved')),
  owner_id INTEGER REFERENCES users(id),
  fix_text TEXT,
  fix_shared_at TEXT,
  created_at TEXT NOT NULL,
  resolved_at TEXT
);

-- Support status: what is blocking the student.
CREATE TABLE IF NOT EXISTS tickets (
  id INTEGER PRIMARY KEY,
  student_id INTEGER NOT NULL REFERENCES users(id),
  cohort_id INTEGER REFERENCES cohorts(id),
  skill TEXT NOT NULL,
  trying_to_do TEXT NOT NULL,
  error_text TEXT NOT NULL DEFAULT '',
  tried TEXT NOT NULL DEFAULT '',
  screenshot TEXT,
  assignment_id INTEGER REFERENCES assignments(id),
  status TEXT NOT NULL DEFAULT 'awaiting_tutor' CHECK (status IN ('awaiting_tutor','awaiting_student','resolved')),
  assignee_id INTEGER REFERENCES users(id),
  issue_id INTEGER REFERENCES issues(id),
  can_proceed TEXT,
  created_at TEXT NOT NULL,
  awaiting_since TEXT NOT NULL,
  first_reply_at TEXT,
  escalated_at TEXT,
  resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS ticket_messages (
  id INTEGER PRIMARY KEY,
  ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
  author_id INTEGER NOT NULL REFERENCES users(id),
  body TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS catchup_plans (
  id INTEGER PRIMARY KEY,
  student_id INTEGER NOT NULL REFERENCES users(id),
  tutor_id INTEGER NOT NULL REFERENCES users(id),
  plan TEXT NOT NULL,
  check_in_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','agreed','completed')),
  created_at TEXT NOT NULL,
  agreed_at TEXT,
  completed_at TEXT
);

-- Every follow-up has an owner, a next action and a due date.
CREATE TABLE IF NOT EXISTS followups (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,            -- catch_up | check_in | ticket_sla | shared_fix | proceed_check | verify
  owner_id INTEGER NOT NULL REFERENCES users(id),
  student_id INTEGER REFERENCES users(id),
  ticket_id INTEGER REFERENCES tickets(id),
  issue_id INTEGER REFERENCES issues(id),
  plan_id INTEGER REFERENCES catchup_plans(id),
  next_action TEXT NOT NULL,
  due_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','done')),
  rule_key TEXT UNIQUE,
  created_at TEXT NOT NULL,
  done_at TEXT,
  done_note TEXT
);

-- In-portal notifications. The dedupe key guarantees each notice is sent once.
CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  link TEXT,
  dedupe_key TEXT UNIQUE,
  created_at TEXT NOT NULL,
  read_at TEXT,
  email_status TEXT,             -- sent | logged | failed | skipped
  emailed_at TEXT,
  email_error TEXT
);

CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY,
  notification_id INTEGER REFERENCES notifications(id),
  to_email TEXT NOT NULL,
  subject TEXT NOT NULL,
  text TEXT NOT NULL,
  transport TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS imports (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  filename TEXT,
  actor_id INTEGER REFERENCES users(id),
  created INTEGER NOT NULL DEFAULT 0,
  updated INTEGER NOT NULL DEFAULT 0,
  errors TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rule_runs (
  id INTEGER PRIMARY KEY,
  started_at TEXT NOT NULL,
  summary TEXT NOT NULL
);

-- Things that happen to a student outside submissions/tickets/plans (tutor changes, added, deactivated…)
CREATE TABLE IF NOT EXISTS activity (
  id INTEGER PRIMARY KEY,
  student_id INTEGER NOT NULL REFERENCES users(id),
  actor_id INTEGER REFERENCES users(id),
  kind TEXT NOT NULL,
  text TEXT NOT NULL,
  created_at TEXT NOT NULL
);
-- Per-person choice of email + portal (email = 1, the default) or portal only (email = 0)
CREATE TABLE IF NOT EXISTS notification_prefs (
  user_id INTEGER NOT NULL REFERENCES users(id),
  kind TEXT NOT NULL,
  email INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (user_id, kind)
);

-- Knowledge base: shared fixes written up as help articles, suggested before a student opens a ticket
CREATE TABLE IF NOT EXISTS articles (
  id INTEGER PRIMARY KEY,
  skill TEXT NOT NULL,
  title TEXT NOT NULL,
  symptoms TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL,
  issue_id INTEGER REFERENCES issues(id),
  ticket_id INTEGER REFERENCES tickets(id),
  author_id INTEGER REFERENCES users(id),
  status TEXT NOT NULL DEFAULT 'published' CHECK (status IN ('published','archived')),
  views INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS article_feedback (
  article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id),
  helpful INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (article_id, user_id)
);
-- Live classes (from Squad) and who attended
CREATE TABLE IF NOT EXISTS class_sessions (
  id INTEGER PRIMARY KEY,
  cohort_id INTEGER NOT NULL REFERENCES cohorts(id),
  code TEXT NOT NULL,
  title TEXT NOT NULL,
  held_at TEXT NOT NULL,
  squad_url TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE (cohort_id, code)
);
CREATE TABLE IF NOT EXISTS attendance (
  session_id INTEGER NOT NULL REFERENCES class_sessions(id) ON DELETE CASCADE,
  student_id INTEGER NOT NULL REFERENCES users(id),
  status TEXT NOT NULL CHECK (status IN ('present','late','absent','excused')),
  source TEXT NOT NULL DEFAULT 'tutor',
  recorded_by INTEGER REFERENCES users(id),
  updated_at TEXT NOT NULL,
  PRIMARY KEY (session_id, student_id)
);
-- Security: failed sign-ins (rate limiting) and an audit trail of staff and account actions
CREATE TABLE IF NOT EXISTS login_attempts (
  id INTEGER PRIMARY KEY,
  key TEXT NOT NULL,
  at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY,
  actor_id INTEGER REFERENCES users(id),
  action TEXT NOT NULL,
  target TEXT,
  detail TEXT,
  ip TEXT,
  created_at TEXT NOT NULL
);

-- Office hours: tutors publish 1:1 slots, students book one (optionally about a ticket or catch-up plan)
CREATE TABLE IF NOT EXISTS office_slots (
  id INTEGER PRIMARY KEY,
  tutor_id INTEGER NOT NULL REFERENCES users(id),
  starts_at TEXT NOT NULL,
  ends_at TEXT NOT NULL,
  location TEXT NOT NULL DEFAULT '',   -- meeting link or room, shown only to the booked student and staff
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','cancelled')),
  cancel_reason TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bookings (
  id INTEGER PRIMARY KEY,
  slot_id INTEGER NOT NULL REFERENCES office_slots(id),
  student_id INTEGER NOT NULL REFERENCES users(id),
  topic TEXT NOT NULL,
  ticket_id INTEGER REFERENCES tickets(id),
  plan_id INTEGER REFERENCES catchup_plans(id),
  status TEXT NOT NULL DEFAULT 'booked' CHECK (status IN ('booked','cancelled','attended','no_show')),
  created_at TEXT NOT NULL,
  cancelled_at TEXT,
  cancelled_by INTEGER REFERENCES users(id),
  cancel_reason TEXT,
  marked_at TEXT,
  marked_by INTEGER REFERENCES users(id),
  outcome_note TEXT
);
-- One live booking per slot; cancelled bookings free the slot again.
CREATE UNIQUE INDEX IF NOT EXISTS idx_booking_slot ON bookings(slot_id) WHERE status != 'cancelled';
CREATE INDEX IF NOT EXISTS idx_booking_student ON bookings(student_id);
CREATE INDEX IF NOT EXISTS idx_slots_tutor ON office_slots(tutor_id, starts_at);

-- Weekly check-in: a 30-second pulse from each student (one per week, Monday to Sunday EAT)
CREATE TABLE IF NOT EXISTS checkins (
  id INTEGER PRIMARY KEY,
  student_id INTEGER NOT NULL REFERENCES users(id),
  week TEXT NOT NULL,                  -- Monday of the week, YYYY-MM-DD (EAT)
  confidence INTEGER NOT NULL CHECK (confidence BETWEEN 1 AND 5),
  hours TEXT,                          -- rough study time this week
  blockers TEXT,
  wants_contact INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  UNIQUE (student_id, week)
);
-- How helpful a student found the support on a resolved ticket
CREATE TABLE IF NOT EXISTS ticket_feedback (
  ticket_id INTEGER PRIMARY KEY REFERENCES tickets(id) ON DELETE CASCADE,
  student_id INTEGER NOT NULL REFERENCES users(id),
  rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
  comment TEXT,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_checkins_week ON checkins(week);
CREATE INDEX IF NOT EXISTS idx_sub_student ON submissions(student_id);
CREATE INDEX IF NOT EXISTS idx_attendance_student ON attendance(student_id);
CREATE INDEX IF NOT EXISTS idx_login_attempts ON login_attempts(key, at);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at);
CREATE INDEX IF NOT EXISTS idx_activity_student ON activity(student_id, created_at);
CREATE INDEX IF NOT EXISTS idx_notif_kind ON notifications(user_id, kind);
CREATE INDEX IF NOT EXISTS idx_ticket_student ON tickets(student_id);
CREATE INDEX IF NOT EXISTS idx_notif_user ON notifications(user_id, read_at);
CREATE INDEX IF NOT EXISTS idx_followup_owner ON followups(owner_id, status);
"""

_local = threading.local()        # this thread's connection and the path it was opened for
_initialised: set[str] = set()    # database files whose schema has been set up in this process
_init_lock = threading.Lock()     # so two threads don't set up the same file at once


def db_path() -> str:
    """Path of the SQLite file (DB_PATH, default data/portal.db)."""
    return os.environ.get("DB_PATH") or os.path.abspath("data/portal.db")


def _dict_factory(cursor, row):
    """Row factory that returns each row as a plain {column: value} dict."""
    return {col[0]: row[i] for i, col in enumerate(cursor.description)}


def conn() -> sqlite3.Connection:
    """This thread's connection, opened (and the schema set up) on first use.

    It reopens if DB_PATH changed since, which the tests rely on to give each test its own database.
    """
    path = db_path()
    c = getattr(_local, "conn", None)
    if c is None or _local.path != path:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        c = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
        c.row_factory = _dict_factory
        c.execute("PRAGMA foreign_keys = ON")  # SQLite ignores REFERENCES unless this is on, per connection
        c.execute("PRAGMA busy_timeout = 10000")
        with _init_lock:
            if path not in _initialised:
                # WAL lets readers carry on while a write is happening; the setting is stored in the file.
                c.execute("PRAGMA journal_mode = WAL")
                _migrate(c)
                c.executescript(SCHEMA)
                _initialised.add(path)
        _local.conn, _local.path = c, path
    return c


# Columns added after a table first shipped. CREATE TABLE IF NOT EXISTS won't add them to an existing database.
COLUMNS = [
    ("cohorts", "status", "TEXT NOT NULL DEFAULT 'active'"),
    ("cohorts", "archived_at", "TEXT"),
    ("cohorts", "join_code", "TEXT"),
    ("users", "signup_pending", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "email_verified", "INTEGER NOT NULL DEFAULT 1"),
]


def _migrate(c):
    """Add any COLUMNS missing from tables that already exist. New databases skip this and get them from SCHEMA."""
    for table, column, ddl in COLUMNS:
        cols = c.execute(f"PRAGMA table_info({table})").fetchall()
        if cols and column not in {col["name"] for col in cols}:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def close():
    """Close this thread's connection, if any. The next query opens a fresh one."""
    c = getattr(_local, "conn", None)
    if c is not None:
        c.close()
        _local.conn = None
        _local.path = None


def forget(path: str):
    """Used after deleting a database file so the schema is created again."""
    _initialised.discard(path)


def log_activity(student_id, actor_id, kind: str, text: str):
    """Add an entry to a student's activity timeline (/students/<id>/timeline). `actor_id` is None for the system."""
    from .timeutil import now_iso
    run("INSERT INTO activity (student_id, actor_id, kind, text, created_at) VALUES (?, ?, ?, ?, ?)",
        student_id, actor_id, kind, text, now_iso())


def get(sql: str, *params):
    """Run a query and return the first row as a dict, or None. Use ? placeholders for params."""
    return conn().execute(sql, params).fetchone()


def all_(sql: str, *params) -> list[dict]:
    """Run a query and return every row as a list of dicts."""
    return conn().execute(sql, params).fetchall()


def run(sql: str, *params) -> sqlite3.Cursor:
    """Run a write (or any statement) and return the cursor, for lastrowid and rowcount."""
    return conn().execute(sql, params)


@contextmanager
def tx():
    """Context manager for a transaction: commits at the end, rolls back if anything raises.

    Usage: `with tx(): run(...); run(...)`.
    """
    c = conn()
    if c.in_transaction:  # already inside a transaction: join it
        yield
        return
    c.execute("BEGIN")
    try:
        yield
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


def ensure_submission_rows(cohort_id: int):
    """Every active student in the cohort gets a submission row for every assignment."""
    # The (assignment, student) pair is unique, so OR IGNORE only fills the gaps: new students or new assignments.
    run(
        """INSERT OR IGNORE INTO submissions (assignment_id, student_id, status, updated_at)
           SELECT a.id, u.id, 'not_checked', ? FROM assignments a
           JOIN users u ON u.cohort_id = a.cohort_id AND u.role = 'student' AND u.active = 1
           WHERE a.cohort_id = ?""",
        now_iso(), cohort_id,
    )


def leads_for(cohort_id) -> list[dict]:
    """Active leads for a cohort: those tied to it plus those with no cohort (who oversee every cohort)."""
    return all_(
        "SELECT * FROM users WHERE role = 'lead' AND active = 1 AND (cohort_id = ? OR cohort_id IS NULL) ORDER BY id",
        cohort_id,
    )
