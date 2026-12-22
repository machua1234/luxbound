"""Small HTML helpers available in every template. All values are escaped.

`create_app()` registers GLOBALS as Jinja globals (called like functions: `{{ pill("good", "Done") }}`) and FILTERS
as Jinja filters (`{{ t.created_at|fmt }}`). Each helper builds its HTML with `Markup(...).format(...)`, which escapes
the inserted values, so user text can't inject HTML. CSS classes they use are in the static stylesheet.
"""
from markupsafe import Markup, escape

from .auth import csrf_token
from .timeutil import fmt, fmt_date, fmt_time, relative, waited


def csrf_field():
    """Hidden `_csrf` input for a form. Every POST form needs one or auth.check_csrf rejects it."""
    return Markup('<input type="hidden" name="_csrf" value="{}">').format(csrf_token())


def pill(tone, label):
    """A small coloured status label. `tone` is a CSS class such as good, warn, bad or info."""
    return Markup('<span class="pill {}">{}</span>').format(tone, label)


def due(value, at=None):
    """A deadline shown as the EAT date/time plus how far away it is, e.g. "Fri 20 Nov, 23:59 EAT (in 2 days)"."""
    return Markup('<span class="due" title="{0}">{0} <small>({1})</small></span>').format(fmt(value), relative(value, at))


def ticket_pill(t):
    """Status pill for a ticket: resolved, waiting on the student, or waiting on the tutor (red when escalated)."""
    if t["status"] == "resolved":
        return pill("good", "Resolved")
    if t["status"] == "awaiting_student":
        return pill("info", "Waiting on student")
    if t.get("escalated_at"):
        return pill("bad", "Waiting on tutor · flagged")
    return pill("warn", "Waiting on tutor")


def empty(text):
    """The paragraph shown when a list or table has nothing in it."""
    return Markup('<p class="empty">{}</p>').format(text)


def stat(label, value, tone="", sub=""):
    """A dashboard number tile: big value, label underneath, and an optional small line of extra text."""
    sub_html = Markup('<div class="s">{}</div>').format(sub) if sub else ""
    return Markup('<div class="stat {}"><div class="v">{}</div><div class="l">{}</div>{}</div>').format(tone, value, label, sub_html)


def bar(n, total):
    """Progress bar for `n` of `total` done, with an accessible label. Under 50% is "low", under 80% is "mid".

    With nothing due yet (total 0) it shows full rather than empty.
    """
    pct = round(n / total * 100) if total else 100
    cls = "low" if pct < 50 else "mid" if pct < 80 else ""
    label = f"{n} of {total} done ({pct}%)" if total else "Nothing due yet"
    return Markup('<div class="bar {0}" title="{1}%" role="img" aria-label="{2}"><i style="width:{1}%"></i></div>').format(cls, pct, label)


def nl2br(value):
    """Filter: escape text, then turn newlines into <br> so multi-line messages keep their line breaks."""
    if not value:
        return ""
    return escape(value).replace("\n", Markup("<br>"))


def cap(value):
    """Filter: capitalise the first letter only (unlike str.capitalize, the rest is left alone)."""
    return str(value)[:1].upper() + str(value)[1:]


# Registered on the Jinja environment in create_app().
GLOBALS = dict(csrf_field=csrf_field, pill=pill, due=due, ticket_pill=ticket_pill, empty=empty, stat=stat, bar=bar,
               fmt=fmt, relative=relative, waited=waited)
FILTERS = dict(nl2br=nl2br, fmt=fmt, cap=cap, fmt_day=fmt_date, fmt_clock=fmt_time)
