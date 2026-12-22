"""Trends: is the cohort improving week by week? Tutors see their own students, the lead sees everyone.

Routes (tutor or lead):
- GET /trends       week-by-week charts and tables: required work submitted, live class attendance, first tutor
                    replies within one working day, tickets raised, early-warning flags, office hours, check-in
                    confidence and ticket ratings
- GET /trends.csv   the same figures, one row per week

Query parameters: `cohort` (otherwise the cohort switcher), `tutor` (lead only) and `weeks` (4, 8 or 12).
The numbers come from `luxbound/trends.py` (`compute`) and the SVG charts from `trends.chart`.
"""
from flask import Blueprint, g, render_template, request

from .. import trends as tr
from ..auth import role_required
from ..db import all_
from ..timeutil import utcnow
from .reports import csv_response
from .staff import my_students

bp = Blueprint("trends", __name__)
staff_only = role_required("tutor", "lead")
WEEK_CHOICES = (4, 8, 12)


def _scope():
    """Read the filters and pick the students to report on.
    Returns (students, cohorts, tutors, cohort_id, tutor_id, weeks); unknown week counts fall back to 8.
    """
    cohort_id = request.args.get("cohort", type=int)
    # When a cohort is picked explicitly, ignore the switcher so archived cohorts can be looked at too.
    students = my_students(g.user, in_view=not cohort_id)
    cohorts = all_("SELECT * FROM cohorts ORDER BY status = 'archived', id DESC")
    tutors = all_("SELECT * FROM users WHERE role = 'tutor' AND active = 1 ORDER BY first_name") if g.user["role"] == "lead" else []
    tutor_id = request.args.get("tutor", type=int) if g.user["role"] == "lead" else None
    if cohort_id:
        students = [s for s in students if s["cohort_id"] == cohort_id]
    if tutor_id:
        students = [s for s in students if s["tutor_id"] == tutor_id]
    weeks = request.args.get("weeks", 8, type=int)
    return students, cohorts, tutors, cohort_id, tutor_id, weeks if weeks in WEEK_CHOICES else 8


@bp.get("/trends")
@staff_only
def index():
    """The Trends page. Builds one chart per measure, the latest week-on-week change for the three headline figures,
    and a table per section. `qs` keeps the filters for the CSV link.
    """
    at = utcnow()
    students, cohorts, tutors, cohort_id, tutor_id, n = _scope()
    d = tr.compute([s["id"] for s in students], n, at)
    labels = [w["label"] for w in d["weeks"]]
    # col: one value per week from a list of weekly dicts; pick: several values per week for a table.
    col = lambda rows, key: [r[key] for r in rows]  # noqa: E731
    charts = dict(
        work=tr.chart(labels, [("Submitted", "c-brand", col(d["work"], "rate"))], pct=True,
                      title="Share of required work submitted, by the week it was due"),
        attendance=tr.chart(labels, [("Attended", "c-good", col(d["attendance"], "rate"))], pct=True,
                            title="Live class attendance by week"),
        sla=tr.chart(labels, [("Within 1 working day", "c-info", col(d["tickets"], "sla"))], pct=True,
                     title="Tickets with a first tutor reply within one working day, by the week raised"),
        raised=tr.chart(labels, [("Tickets", "c-muted", [x["raised"] or None for x in d["tickets"]])],
                        title="Tickets raised by week"),
        flags=tr.chart(labels, [(name, cls, [f[k] or None for f in d["flags"]]) for k, name, cls in tr.FLAG_KINDS],
                       title="Early-warning flags raised by week"),
        office=tr.chart(labels, [("Attended", "c-good", [o["attended"] or None for o in d["office"]]),
                                 ("Didn’t come", "c-bad", [o["no_show"] or None for o in d["office"]])],
                        title="Office hours held by week"),
        pulse=tr.chart(labels, [("Confident (4–5)", "c-brand", col(d["pulse"], "confident_pct"))], pct=True,
                       title="Share of weekly check-ins at confidence 4 or 5"),
        ratings=tr.chart(labels, [("Helpful (4–5)", "c-good", col(d["ratings"], "helpful_pct"))], pct=True,
                         title="Share of ticket ratings at 4 or 5"),
    )
    headline = dict(
        work=tr.latest_change(col(d["work"], "rate")),
        attendance=tr.latest_change(col(d["attendance"], "rate")),
        sla=tr.latest_change(col(d["tickets"], "sla")),
    )
    pick = lambda rows, keys: [[r[k] for k in keys] for r in rows]  # noqa: E731
    tables = dict(
        work=pick(d["work"], ["due", "submitted", "outstanding", "unchecked", "rate"]),
        attendance=pick(d["attendance"], ["classes", "attended", "counted", "rate"]),
        tickets=pick(d["tickets"], ["raised", "replied", "median_h", "sla"]),
        flags=pick(d["flags"], [k for k, _, _ in tr.FLAG_KINDS]),
        office=pick(d["office"], ["attended", "no_show", "cancelled"]),
        pulse=pick(d["pulse"], ["responses", "response_rate", "avg", "confident_pct", "contact"]),
        ratings=pick(d["ratings"], ["rated", "avg", "helpful_pct"]),
    )
    args = {k: v for k, v in dict(cohort=cohort_id, tutor=tutor_id, weeks=n).items() if v}
    return render_template("trends.html", active="/trends", d=d, charts=charts, tables=tables, headline=headline, labels=labels,
                           cohorts=cohorts, tutors=tutors, cohort_id=cohort_id, tutor_id=tutor_id, n=n,
                           week_choices=WEEK_CHOICES, flag_kinds=tr.FLAG_KINDS,
                           qs="&".join(f"{k}={v}" for k, v in args.items()))


@bp.get("/trends.csv")
@staff_only
def download():
    """The Trends figures as CSV, with the same filters as the page. Missing percentages are left blank."""
    students, _, _, _, _, n = _scope()
    d = tr.compute([s["id"] for s in students], n, utcnow())
    rows = []
    for i, w in enumerate(d["weeks"]):
        wk, a, t, f, o = d["work"][i], d["attendance"][i], d["tickets"][i], d["flags"][i], d["office"][i]
        p, r = d["pulse"][i], d["ratings"][i]
        blank = lambda v: "" if v is None else v  # noqa: E731
        rows.append([w["day"], wk["due"], wk["submitted"], wk["outstanding"], wk["unchecked"],
                     "" if wk["rate"] is None else wk["rate"], a["classes"], "" if a["rate"] is None else a["rate"],
                     t["raised"], "" if t["median_h"] is None else t["median_h"], "" if t["sla"] is None else t["sla"],
                     f["catch_up"], f["attendance"], f["ticket_sla"], o["attended"], o["no_show"], o["cancelled"],
                     p["responses"], blank(p["avg"]), blank(p["confident_pct"]), p["contact"], r["rated"], blank(r["avg"]),
                     f["checkin_low"]])
    return csv_response("trends", ["Week starting Monday (EAT)", "Required work due", "Submitted", "Confirmed not submitted",
                                   "Not checked yet", "Submitted %", "Live classes", "Attendance %", "Tickets raised",
                                   "Median first reply (h)", "First reply within 1 working day %", "Catch-up flags",
                                   "Missed-class flags", "Unanswered-ticket flags", "Office hours attended",
                                   "Office hours missed", "Office hours cancelled", "Check-ins", "Average confidence",
                                   "Confident (4-5) %", "Asked for contact", "Ticket ratings", "Average ticket rating",
                                   "Low check-in flags"], rows)
