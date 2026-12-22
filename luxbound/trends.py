"""Week-by-week trends for a group of students: submissions, attendance, ticket replies, warning flags, office hours.

Weeks run Monday 00:00 to Sunday 23:59 EAT. The current week only counts what has already happened.
"""
from datetime import datetime, timedelta
from statistics import median

from markupsafe import Markup, escape

from .db import all_
from .status import SUBMITTED
from .timeutil import EAT, add_working_days, iso, parse

FLAG_KINDS = [("catch_up", "Catch-up needed", "c1"), ("attendance", "Missed classes", "c2"), ("ticket_sla", "Unanswered ticket", "c3"),
              ("checkin_low", "Low check-in", "c4")]


def week_buckets(n: int, at: datetime) -> list[dict]:
    local = at.astimezone(EAT)
    monday = (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    out = []
    for i in range(n - 1, -1, -1):
        start = monday - timedelta(weeks=i)
        out.append(dict(start=iso(start), end=iso(start + timedelta(weeks=1)), current=i == 0, day=start.strftime("%Y-%m-%d"),
                        label="This week" if i == 0 else f"{start.day} {start:%b}"))
    return out


def _bucket(weeks, value):
    if not value:
        return None
    for i, w in enumerate(weeks):
        if w["start"] <= value < w["end"]:
            return i
    return None


def _in(ids):
    return f"({','.join('?' * len(ids)) or 'NULL'})"


def compute(student_ids: list[int], n_weeks: int, at: datetime) -> dict:
    weeks = week_buckets(n_weeks, at)
    first, now = weeks[0]["start"], iso(at)
    ids = list(student_ids)

    # ── Required work that fell due each week, and where it stands now ──
    work = [dict(due=0, submitted=0, outstanding=0, unchecked=0) for _ in weeks]
    for r in all_(f"""SELECT s.status, a.due_at, u.created_at AS joined FROM submissions s
                      JOIN assignments a ON a.id = s.assignment_id JOIN users u ON u.id = s.student_id
                      WHERE a.required = 1 AND s.student_id IN {_in(ids)} AND a.due_at >= ? AND a.due_at <= ?""",
                  *ids, first, now):
        if r["due_at"] < r["joined"] and r["status"] == "not_checked":
            continue  # joined after it was due; never chased
        i = _bucket(weeks, r["due_at"])
        if i is None:
            continue
        w = work[i]
        w["due"] += 1
        if r["status"] in SUBMITTED:
            w["submitted"] += 1
        elif r["status"] == "outstanding":
            w["outstanding"] += 1
        else:
            w["unchecked"] += 1
    for w in work:
        w["rate"] = round(w["submitted"] / w["due"] * 100) if w["due"] else None

    # ── Live classes ──
    att = [dict(classes=set(), attended=0, counted=0) for _ in weeks]
    for r in all_(f"""SELECT cs.id, cs.held_at, a.status FROM attendance a JOIN class_sessions cs ON cs.id = a.session_id
                      WHERE a.student_id IN {_in(ids)} AND cs.held_at >= ? AND cs.held_at <= ?""", *ids, first, now):
        i = _bucket(weeks, r["held_at"])
        if i is None:
            continue
        att[i]["classes"].add(r["id"])
        if r["status"] in ("present", "late", "absent"):
            att[i]["counted"] += 1
            att[i]["attended"] += r["status"] != "absent"
    for a in att:
        a["classes"] = len(a["classes"])
        a["rate"] = round(a["attended"] / a["counted"] * 100) if a["counted"] else None

    # ── Tickets raised, and how fast a tutor first replied ──
    tick = [dict(raised=0, in_sla=0, missed=0, hours=[]) for _ in weeks]
    for t in all_(f"SELECT created_at, first_reply_at FROM tickets WHERE student_id IN {_in(ids)} AND created_at >= ? AND created_at <= ?",
                  *ids, first, now):
        i = _bucket(weeks, t["created_at"])
        if i is None:
            continue
        x = tick[i]
        x["raised"] += 1
        deadline = add_working_days(t["created_at"], 1)
        if t["first_reply_at"]:
            x["hours"].append((parse(t["first_reply_at"]) - parse(t["created_at"])).total_seconds() / 3600)
            if parse(t["first_reply_at"]) <= deadline:
                x["in_sla"] += 1
            else:
                x["missed"] += 1
        elif deadline <= at:
            x["missed"] += 1
    for x in tick:
        judged = x["in_sla"] + x["missed"]
        x["sla"] = round(x["in_sla"] / judged * 100) if judged else None
        x["median_h"] = round(median(x["hours"]), 1) if x["hours"] else None
        x["replied"] = len(x.pop("hours"))

    # ── Early-warning flags raised ──
    flags = [{k: 0 for k, _, _ in FLAG_KINDS} for _ in weeks]
    kinds = [k for k, _, _ in FLAG_KINDS]
    for f in all_(f"""SELECT kind, created_at FROM followups WHERE student_id IN {_in(ids)} AND kind IN {_in(kinds)}
                      AND created_at >= ? AND created_at <= ?""", *ids, *kinds, first, now):
        i = _bucket(weeks, f["created_at"])
        if i is not None:
            flags[i][f["kind"]] += 1
    for f in flags:
        f["total"] = sum(f[k] for k in kinds)

    # ── Office hours held ──
    office = [dict(attended=0, no_show=0, cancelled=0, booked=0) for _ in weeks]
    for b in all_(f"""SELECT b.status, sl.starts_at FROM bookings b JOIN office_slots sl ON sl.id = b.slot_id
                      WHERE b.student_id IN {_in(ids)} AND sl.starts_at >= ? AND sl.starts_at <= ?""", *ids, first, now):
        i = _bucket(weeks, b["starts_at"])
        if i is not None:
            office[i][b["status"]] += 1
    for o in office:
        o["held"] = o["attended"] + o["no_show"]
        o["show_rate"] = round(o["attended"] / o["held"] * 100) if o["held"] else None

    # ── Weekly check-ins ──
    by_day = {w["day"]: i for i, w in enumerate(weeks)}
    pulse = [dict(responses=0, confident=0, contact=0, total=0) for _ in weeks]
    for c in all_(f"SELECT week, confidence, wants_contact FROM checkins WHERE student_id IN {_in(ids)} AND week >= ?",
                  *ids, weeks[0]["day"]):
        i = by_day.get(c["week"])
        if i is None:
            continue
        p = pulse[i]
        p["responses"] += 1
        p["total"] += c["confidence"]
        p["confident"] += c["confidence"] >= 4
        p["contact"] += c["wants_contact"]
    for p in pulse:
        n = p["responses"]
        p["response_rate"] = round(n / len(ids) * 100) if ids and n else None
        p["avg"] = round(p.pop("total") / n, 1) if n else None
        p["confident_pct"] = round(p["confident"] / n * 100) if n else None

    # ── How students rated the help on their tickets ──
    ratings = [dict(rated=0, helpful=0, total=0) for _ in weeks]
    for r in all_(f"SELECT rating, created_at FROM ticket_feedback WHERE student_id IN {_in(ids)} AND created_at >= ? AND created_at <= ?",
                  *ids, first, now):
        i = _bucket(weeks, r["created_at"])
        if i is not None:
            ratings[i]["rated"] += 1
            ratings[i]["helpful"] += r["rating"] >= 4
            ratings[i]["total"] += r["rating"]
    for r in ratings:
        n = r["rated"]
        r["avg"] = round(r.pop("total") / n, 1) if n else None
        r["helpful_pct"] = round(r["helpful"] / n * 100) if n else None

    attention = all_(f"""SELECT DISTINCT student_id FROM followups WHERE status = 'open' AND student_id IN {_in(ids)}
                         AND kind IN ('catch_up','check_in','attendance','checkin_low','checkin_silent')
                         UNION SELECT student_id FROM catchup_plans WHERE status IN ('proposed','agreed') AND student_id IN {_in(ids)}""",
                     *ids, *ids)
    return dict(weeks=weeks, work=work, attendance=att, tickets=tick, flags=flags, office=office, pulse=pulse, ratings=ratings,
                attention=len(attention), students=len(ids))


def latest_change(values: list) -> tuple:
    """(latest value, change vs the previous week that had data) from a list with Nones."""
    have = [v for v in values if v is not None]
    if not have:
        return None, None
    return have[-1], (have[-1] - have[-2]) if len(have) > 1 else None


# ── SVG charts (drawn on the server, so no scripts are needed) ──────────────────────────

def chart(labels, series, pct=False, title="", unit=""):
    """Bar chart. `series` is [(name, css_class, values)]; more than one series is stacked."""
    n = len(labels)
    w, h, left, top, bottom = 640, 200, 34, 16, 34
    plot_h = h - top - bottom
    totals = [sum((s[2][i] or 0) for s in series) if any(s[2][i] is not None for s in series) else None for i in range(n)]
    top_val = 100 if pct else max([t for t in totals if t is not None] + [1])
    if not pct:
        step = 1 if top_val <= 5 else 2 if top_val <= 10 else 5 if top_val <= 25 else 10
        top_val = ((top_val + step - 1) // step) * step
    slot = (w - left - 8) / n
    bw = min(44, slot * 0.6)
    y = lambda v: top + plot_h - (v / top_val * plot_h)  # noqa: E731
    parts = [f'<svg class="chart" viewBox="0 0 {w} {h}" role="img" aria-label="{escape(title)}" preserveAspectRatio="xMidYMid meet">']
    for g in ([0, 50, 100] if pct else [0, top_val // 2, top_val]):
        parts.append(f'<line class="grid" x1="{left}" x2="{w - 4}" y1="{y(g):.1f}" y2="{y(g):.1f}"/>'
                     f'<text class="axis" x="{left - 6}" y="{y(g) + 4:.1f}" text-anchor="end">{g}{"%" if pct else ""}</text>')
    for i, label in enumerate(labels):
        cx = left + slot * i + slot / 2
        x0 = cx - bw / 2
        base = 0
        for name, cls, values in series:
            v = values[i]
            if not v:
                continue
            y1, y0 = y(base + v), y(base)
            parts.append(f'<rect class="{cls}" x="{x0:.1f}" y="{y1:.1f}" width="{bw:.1f}" height="{max(y0 - y1, 0):.1f}" rx="3">'
                         f'<title>{escape(label)}: {escape(name)} {v}{"%" if pct else ""}</title></rect>')
            base += v
        t = totals[i]
        text = "–" if t is None else f"{t}{'%' if pct else unit}"
        ty = y(t or 0) - 5
        parts.append(f'<text class="val" x="{cx:.1f}" y="{ty:.1f}" text-anchor="middle">{text}</text>')
        parts.append(f'<text class="axis{" cur" if label == "This week" else ""}" x="{cx:.1f}" y="{h - 12}" text-anchor="middle">{escape(label)}</text>')
    parts.append("</svg>")
    return Markup("".join(parts))
