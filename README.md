# LuxDevHQ Progress & Support

A standalone portal, with its own login, that tracks **what each student owes, what's blocking them, and who needs to act next**. Squad stays the LMS for classes, recordings, briefs, and Project Lab submissions. Students still submit once, in Squad.

Written in Python: Flask, SQLite, and the standard library for email and CSV.

## Deploy (free demo on Render)

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/machua1234/luxbound)

Uses `render.yaml`. The free plan has no persistent disk: the app sleeps after 15 minutes idle (the next visit takes about a minute), and the database resets on every restart or deploy, so it reloads the Cohort 9 demo automatically (`SEED_DEMO_IF_EMPTY`). For the real pilot, switch to a paid instance, add a disk, and set `DB_PATH` and `UPLOAD_DIR` to paths on the disk.

## Quick start

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt

python -m luxbound seed            # resets the DB and loads a Cohort 9 demo with deadlines relative to now
python -m luxbound                 # http://localhost:3000
pytest                             # rules-engine + end-to-end tests (31)
```

You need Python 3.12 or later.

| Command | What it does |
|---|---|
| `python -m luxbound` | Start the portal (waitress server) with the rules scheduler |
| `python -m luxbound dev` | Same, with auto-reload when code changes |
| `python -m luxbound seed` | Reset the database and load the demo data |
| `python -m luxbound rules` | Run the early-warning rules once (for an external cron) |
| `python -m luxbound mail-test you@example.com` | Check your SMTP settings |

Demo password: `luxdev123`

| Role | Email |
|---|---|
| Cohort lead | `lead@luxdevhq.test` |
| Tutors | `david@luxdevhq.test`, `wanjiru@luxdevhq.test` |
| Students | `achieng@students.test` (overdue item, open ticket), `kevin@…` (2 overdue → catch-up), `faith@…` (revision), `daniel@…` (project overdue), `grace@…`, `samuel@…`, `mercy@…`, `ian@students.test` |
| Archived Cohort 8 | `brian@students.test`, `lucy@…`, `peter@…` (read-only) |

## Portal areas

| Area | Who | Route |
|---|---|---|
| My Progress | Student | `/progress` and `/progress/<id>`, the assignment record that every notice links to |
| Technical Support | Student | `/support/new`: skill, what they were trying to do, error, screenshot, what they tried, linked assignment |
| Tutor Queue | Tutor / lead | `/queue`: follow-ups (owner, next action, due date), items to verify, items awaiting review, overdue work, open tickets |
| Cohort Overview | Lead | `/overview`: completion rates, overdue work, unanswered tickets, recurring issues by skill |
| Tutor workload | Lead | `/workload`: each tutor's students, overdue work, items to verify and review, waiting tickets, follow-ups, and first-reply times over the last 30 days. Move students between tutors |
| Help articles | Everyone | `/help`: fixes written up by tutors, searchable by error text. The support form suggests matching articles while a student types |
| Attendance | Tutor / lead | `/attendance`: live classes from Squad, with tutors confirming who attended |
| Activity timeline | Tutor / lead | `/students/<id>/timeline`: everything that happened for one student, newest first, filterable |
| Office hours | Everyone | `/office-hours`: tutors publish 1:1 slots, students book one with their own tutor (optionally about a ticket or catch-up plan), and tutors mark who came |
| Weekly check-in | Student | `/checkin` and a card on My Progress: confidence (1–5), time available, anything in the way, and “I'd like my tutor to get in touch”. Tutors see it on the student record and the Students list |
| Cohorts | Lead | `/admin/cohorts`: start the next cohort from an earlier one, rename, archive and reopen. Staff pick the cohort they're looking at in the header |
| Trends | Tutor / lead | `/trends`: week by week, the share of required work submitted, live class attendance, first tutor replies within one working day, tickets raised, early-warning flags and office hours. Tutors see their own students; the lead can filter by cohort and tutor. CSV download |

Submission status and support status are kept separate and shown **side by side** on every student-facing record.

Everyone can open **Your account** (`/account`, from their name in the header) to see their details and tutor, change their password (this signs out their other devices), or sign out other devices.

**Email notices** (on the same page): each person chooses which notices are also emailed. Everything always appears in the portal. Some are always emailed because they carry a deadline or a commitment, or because they're how people sign in: overdue notices, revision requests, catch-up plans, and invites or password resets. Notices someone chose not to receive by email show as *portal only* on their notifications page and on the student record.

**Moving a student to another tutor** (from Workload or the student record) also moves the old tutor's open follow-ups and tickets for that student. The new tutor and the student are both told, and the change is recorded on the timeline.

**The activity timeline** brings together submission status changes, notices sent (with email and read status), tickets, replies, flags and resolutions, catch-up plans, follow-ups, and account events (added, tutor changed, deactivated or reactivated).

## Managing the cohort in the portal

CSV imports still work, but the cohort lead can also do everything in the portal:

- **Assignments → Add assignment / Edit assignment**: code, title, week, kind, skill, required, deadline (EAT), Squad link and deliverables. Every active student in the cohort gets the new item straight away. Changing a deadline moves reminders, but students with an approved extension keep their own deadline.
- **Students → Add a student**: name, email, cohort, tutor. They're emailed an invite to set a password and aren't chased for deadlines that passed before they joined.
- **Deactivate / Reactivate** a student (on their record) or a staff member (Admin → Staff). Deactivated people are signed out everywhere, can't sign in, get no reminders, and their open follow-ups are closed. **Students → Show deactivated** lists them.
- **Send sign-in link**: an invite if they've never set a password, otherwise a reset link. Tutors can send one to their own students.

## Reports and weekly summary

- **CSV downloads** (Students and Cohort Overview): `/reports/progress.csv` (every required item per student: deadline, why it changed, status, revision items, student note) and `/reports/tickets.csv`. Tutors get their own students, and the lead gets everyone. Cells that start with `= + - @` are escaped so spreadsheet apps don't run them as formulas.
- **Weekly summary** every Monday from 08:00 EAT, in the portal and by email, sent once per week (`luxbound/digest.py`):
  - **Tutors** get their students' overdue work, items to verify in Squad, items awaiting review, tickets waiting for a reply, late follow-ups and the week's deadlines.
  - **The lead** gets the completion rate, overdue work by student, unanswered and flagged tickets, recurring issues and late follow-ups.
  - **Admin → Send weekly summary now** sends one immediately. Set `WEEKLY_DIGEST=off` to turn it off.

## Accessibility and mobile

There's a skip link, visible keyboard focus, labelled form fields and icons, `aria-current` on the active page, and screen-reader text for progress bars and unread notifications. Errors are announced as alerts. On phones the navigation scrolls sideways, tables scroll inside their card, touch targets are at least 40–44px, and inputs use a 16px font so iOS doesn't zoom in.

## Early-warning rules (`luxbound/rules.py`)

Rules run every 15 minutes (`RULES_INTERVAL_MIN`) and after every status change. Every notice and follow-up has a dedupe key, so each one fires once.

| Signal | Follow-up |
|---|---|
| Required item due within 24h, still outstanding | 24h reminder (email + portal) |
| Deadline passed and a tutor or Squad export **confirmed** no submission | Overdue notice with links to the task and the support form |
| Deadline passed but **not checked** | Asks the student to confirm (“I already submitted” / “Report a blocker”). Nothing is marked overdue |
| 2 required assignments overdue, or 1 required project overdue | Catch-up follow-up for the assigned tutor. The tutor proposes a plan (with optional new deadlines and a check-in date), the student gets it as a message from the tutor and selects Agree |
| Ticket with no tutor reply after 1 working day (Mon–Fri, EAT) | Flagged to the cohort lead to follow up or reassign |
| ≥3 students (`RECURRING_THRESHOLD`) with open tickets on the same skill within 14 days | Recurring issue and a shared-fix follow-up. The fix goes to every affected student with a “Can you proceed?” check |
| Missed 2 live classes in a row (`MISSED_CLASSES_THRESHOLD`; excused ones don't count) | Check-in follow-up for the tutor, and a private “we missed you” notice pointing to the recordings. Closed automatically when the student next attends |
| Office hours booking starts in 2 hours | Reminder to the student (unless they booked inside those 2 hours) |
| Booked office hours ended over an hour ago and nobody marked them | Follow-up for the tutor to mark attended or didn't come. A no-show gets a private note asking them to cancel next time |
| Weekly check-in at confidence 1–2, or the student asks to be contacted | Follow-up for the tutor to reach out within a working day |
| No check-in for two weeks in a row (after the Thursday 16:00 EAT reminder) | Follow-up for the tutor to send a personal message. Closed when the student checks in |
| Student rates the help on a resolved ticket 1–2 out of 5 | Follow-up for the cohort lead to read the thread and follow up with the student and tutor |
| Tutor requests a revision | Message listing the exact missing deliverables and the resubmission deadline |

The deadline used for reminders is `due_override_at` (approved extension, resubmission, or catch-up date) if one is set, otherwise the original. Students added mid-cohort aren't chased for deadlines that passed before they joined. All notice wording is in `luxbound/messages.py`.

## Cohort 9 pilot workflow

1. **Admin → Weekly roster**: CSV `email, first_name, last_name, tutor_email, role`. New people get an invite email.
2. **Admin → Assignments**: CSV `code, title, week, kind, skill, required, due_at, squad_url, deliverables`. Dates are in EAT and rows are matched by `code`.
3. Tutors check Squad and confirm status per assignment (bulk) or per student. Once a submission is confirmed, it shows as *Awaiting tutor review*.
4. **Admin → Class attendance**: CSV `email, session_code, session_date, session_title, status` (`present`, `late`, `absent` or `excused`). New classes are created from the code. If the export lists only attendees, tick *Students not listed were absent*. What a tutor marks on the Attendance page always wins over an import.
5. Later, if Squad provides a reliable export, use **Admin → Squad status export** (`email, assignment_code, status`) instead. It never overwrites a tutor's review.

Sample CSVs are in `luxbound/static/samples/`.

## Configuration

Copy `.env.example` to `.env` and fill it in. `python -m luxbound` reads it automatically.

| Env var | Default | |
|---|---|---|
| `PORT` | 3000 | |
| `HOST` | 127.0.0.1 | Set `0.0.0.0` to allow other devices on your network |
| `PORTAL_URL` | `http://localhost:$PORT` | Base URL used for links in emails |
| `BREVO_API_KEY` | — | Send email with Brevo's API (free, 300 a day). Use this on Render's free plan, which blocks SMTP. `MAIL_FROM` must be a sender verified in Brevo |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `SMTP_SECURE`, `MAIL_FROM` | — | Without `BREVO_API_KEY` or `SMTP_HOST`, emails are only recorded in **Admin → Outbox** |
| `DB_PATH` | `data/portal.db` | |
| `UPLOAD_DIR` | `uploads` | Screenshots, served only to people who can see the ticket |
| `SESSION_SECRET` | random per start | Set it so sign-in forms survive restarts |
| `COOKIE_SECURE` | false | Set `true` behind HTTPS |
| `RULES_INTERVAL_MIN` | 15 | |
| `RECURRING_THRESHOLD` | 3 | |
| `MISSED_CLASSES_THRESHOLD` | 2 | Live classes missed in a row before a check-in |
| `TRUST_PROXY` | false | `true` behind one HTTPS reverse proxy, so the real client IP and scheme are used |
| `BACKUP_DIR` / `BACKUP_KEEP` | `data/backups` / 14 | |
| `AUDIT_KEEP_DAYS` | 365 | |
| `REQUIRE_EMAIL_VERIFICATION` | on when email is set up | New sign-ups must click an emailed link first. `true` or `false` overrides |
| `WEEKLY_CHECKINS` | on | `off` stops the Thursday check-in reminder and the silent-weeks follow-up |
| `WEEKLY_DIGEST` | on | `off` stops the Monday summary for tutors and the lead |
| `FLASK_ENV=production` | | Hides the demo accounts on the login page |

## Code layout

```
luxbound/
  __main__.py     command line (run, dev, seed, rules, mail-test) + rules scheduler
  __init__.py     app factory
  rules.py        early-warning rules
  messages.py     wording of every notice
  status.py       what a submission's status means; next steps
  notify.py       portal notification + email, once per dedupe key
  mailer.py       SMTP
  imports.py      roster / assignments / Squad status CSV imports
  accounts.py     invites, reset links, deactivate / reactivate
  digest.py       Monday weekly summary for tutors and the lead
  prefs.py        which notices each person gets by email (some always are)
  kb.py           help article search and suggestions
  officehours.py  office hours slots, bookings, reminders, no-shows, calendar files
  cohorts.py      cohort switcher, copying a cohort, archiving (read-only)
  checkins.py     weekly check-ins and ticket ratings, and their follow-ups
  trends.py       week-by-week figures and the SVG charts
  security.py     sign-in limits, audit log, production readiness check
  backup.py       nightly / on-demand SQLite backups
  auth.py         sessions, passwords, CSRF, who can see what
  db.py           SQLite schema and helpers
  views/          routes for each area
  templates/      Jinja pages
tests/            pytest: rules engine, end-to-end, management / account / reports / digest,
                  workload / timeline / email preferences, help articles / attendance / security,
                  office hours / trends, cohorts / check-ins
```

## Sign-up with join codes

Students and tutors can create their own accounts at `/signup`, but only with a join code from the cohort lead (**Admin → Sign-ups**):

- **Student code** (one per cohort): the student joins that cohort, is given the tutor with the fewest students there, and is signed in straight away. Their tutor gets an alert. Share the code, or the ready-made link `…/signup?code=…`.
- **Tutor code** (one for the portal): the account waits for the lead to **Approve** or **Decline** it, and can't sign in until then. Leads get an alert for each one.
- **New code** stops the old one working at once. **Turn off** stops sign-ups. Archived cohorts never take sign-ups.
- An email that already has an account can't sign up again (use Forgot password). Sign-up attempts are limited to 10 an hour per IP.

The demo seed turns on `COHORT-9JOIN` (Cohort 9 students) and `TUTOR-JOIN`. Production readiness fails until you replace them.

### Email confirmation

When real email is set up (`BREVO_API_KEY` or `SMTP_HOST`), a new sign-up must click a link emailed to them before the account works, so nobody can sign up with someone else's email. Until then, the account is switched off: the student has no tutor and gets no reminders, and a tutor doesn't reach the lead's approval list. The link opens a **Confirm my email** button rather than confirming on its own, so mail apps that open links to scan them can't confirm by accident. It works once and expires after 2 days, and **Send a new link** on the sign-in and sign-up pages sends another. Signing up again with an unconfirmed email replaces that account, so a typo or a stranger can't lock an address. On Admin → Sign-ups the lead sees who hasn't confirmed and can **Confirm for them** if the email never arrives.

`REQUIRE_EMAIL_VERIFICATION=true` forces confirmation on, and `false` forces it off. Without email set up it's off by default, because nobody could receive the link (the email still appears in Admin → Outbox).

## Several cohorts

Each cohort has its own students, assignments and live classes. Staff choose what they see with the cohort switcher in the header. By default it's **All active cohorts**, and the choice is remembered in that browser. Pages that show a single cohort (Overview, Attendance) use the switcher's cohort, or the newest active one.

**Starting the next cohort.** In **Admin → Cohorts**, choose the cohort to copy and the date of its first deadline or live class. Every assignment and class moves by the same number of days, keeping its time of day and the gaps between items. You can also replace text in the Squad links (for example `cohort-9` → `cohort-10`). Then import the new roster in Admin.

**Archiving a finished cohort.** Type its name to confirm. Archiving:
- stops reminders, flags, check-in nudges and the weekly summary for that cohort
- closes its open follow-ups and cancels its upcoming office hours
- makes its records read-only for staff and students

Students can still sign in to see their record. Archived cohorts are hidden from staff lists until picked in the switcher, and **Reopen** undoes archiving.

## Weekly check-ins and ticket ratings

Each week (Monday to Sunday, EAT) students get a 30-second check-in on My Progress. Anyone who hasn't done it gets one reminder from Thursday 16:00 EAT; set `WEEKLY_CHECKINS=off` to turn this off. Low confidence, a request for contact, or two silent weeks each create a follow-up for the tutor (see the rules above). Check-ins appear on the student record, the Students list, the timeline and Trends.

When a ticket is resolved after a tutor has replied, the student can rate the help from 1 to 5, with an optional comment. Ratings show on the ticket, in **Workload** (average per tutor) and in Trends. A rating of 1 or 2 goes to the cohort lead.

## Office hours

Tutors add slots on **Office hours**: a date, a time range split into 15–60 minute slots, repeated weekly for up to 8 weeks, and a meeting link or room that only the booked student sees. Overlapping and past slots are skipped. Students book their own tutor's free slots up to 21 days ahead and until an hour before the start, and say what they want to go through. They can hold 2 upcoming bookings at once. Booking from a ticket or a catch-up plan links it, so the tutor sees the context. Both sides are told about bookings and cancellations, and the student can add the booking to their calendar (`.ics`). A tutor who can't make it cancels the slot with a reason, and the student is told. Attended / didn't come shows on the student record and timeline, and in Trends.

## Trends

**Trends** compares weeks (Monday to Sunday, EAT) so you can see whether things are getting better. Required work counts the share of items due that week that are submitted *now* (approved, awaiting review or the student says submitted), so earlier weeks fill in as tutors catch up. First replies are counted by the week the ticket was raised, and tickets still inside their first working day aren't counted yet. Each chart has a *Show the numbers* table, and `/trends.csv` downloads the same figures.

## Help articles

Tutors turn a shared fix (on the issue page) or a ticket reply (on the ticket) into a help article, or write one from scratch. Each article has a skill, a title, what the problem looks like (the error text, which is used for matching) and the fix. While a student fills in the support form, the three closest articles appear beside it. On an article, *No, I'm still stuck* opens the support form and tells the tutor which article the student already tried. Staff can see views and helped / didn't-help counts. The author or the lead can edit or archive an article.

## Security and running in production

- **Sign-in limits:** after 5 failed attempts for one email (or 20 from one IP) in 15 minutes, sign-in is paused and the page says for how long. Password reset emails are limited to 3 an hour per address, and the page says the same thing whether or not the account exists. Setting a password from a reset link signs out every other device.
- **Audit log** (Admin → Security → Audit log): sign-ins, failed and blocked sign-ins, password changes, and every change a tutor or lead makes (endpoint, target and form fields). Passwords, tokens and CSRF values are never stored. It can be filtered by person or text and downloaded as CSV. Entries are kept for `AUDIT_KEEP_DAYS` (365).
- **Backups:** taken nightly from 02:00 EAT while the portal runs, with SQLite's online backup, so they're safe while people are using it. They go to `BACKUP_DIR` (default `data/backups`, file mode 600), and the newest `BACKUP_KEEP` (14) are kept. You can also use Admin → Production readiness → *Back up now*, or `python -m luxbound backup`. To restore, stop the portal, copy a backup over `DB_PATH`, and start it again. Copy backups off the server: they contain password hashes.
- **Headers:** Content-Security-Policy, `X-Frame-Options: DENY`, `no-store` on signed-in pages, and HSTS when `COOKIE_SECURE=true`.

### Production checklist

Run `python -m luxbound check` (exit code 1 if anything must be fixed), or open **Admin → Production readiness**. Before real students sign in:

1. Serve it over **HTTPS** behind a reverse proxy. Set `PORTAL_URL=https://…`, `COOKIE_SECURE=true` and `TRUST_PROXY=true`.
2. Set a long random `SESSION_SECRET` (for example `python -c "import secrets; print(secrets.token_hex(32))"`).
3. Set `FLASK_ENV=production`, and don't set `SEED_DEMO_IF_EMPTY`.
4. Start from an **empty database**, with no demo accounts, then import the real roster. Nobody should use the demo password.
5. Configure **SMTP** and send yourself a test with `python -m luxbound mail-test you@example.com`.
6. Make sure backups land on a persistent disk and get copied off the server. Render's free plan has no persistent disk, so it's only suitable for the demo.

## Privacy

Individual records are visible only to the student, their assigned tutor, a tutor handling one of their tickets, and the cohort lead. The Cohort Overview shows aggregates and links to records. All forms are CSRF-protected.
