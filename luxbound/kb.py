"""Help articles: search and suggestions shown before a student opens a ticket.

Used by the /help pages (`views/help.py`) for searching, and by the support form (`views/support.py`), which calls
`suggest()` as the student types so they may find a fix before opening a ticket.

The search is deliberately simple and runs in Python over all published articles (there are only a few dozen):
the query is split into keywords (common words dropped), each keyword found in an article adds points, a pasted
error message whose first line appears in the article's symptoms adds a big bonus, and a matching skill adds a bonus.
Results are ordered by score, then by how many people marked the article helpful.
"""
import re

from .db import all_

# Stop words: too common to say anything about which article matches.
STOP = set("""a an and are as at be but by can do does for from get got have how i if in into is it its just me my
no not of on or so that the then this to try trying tried was were what when where which while why with you your
using use used want work works working error errors cant can't dont don't im i'm""".split())


def tokens(text: str) -> list[str]:
    """Lower-cased keywords from `text`: words of 3+ characters that aren't stop words.
    Dots, dashes and a leading backslash are kept inside words, so "\\copy", "pg_dump" and "read.csv" stay whole."""
    words = re.findall(r"[\\\w][\w.\-]*", (text or "").lower())
    return [w.strip(".-") for w in words if len(w.strip(".-")) >= 3 and w.strip(".-") not in STOP]


def _first_error_line(text: str) -> str:
    """First line of at least 12 characters, lower-cased: usually the key line of a pasted error message.
    Returns "" if there is none."""
    for line in (text or "").splitlines():
        line = line.strip()
        if len(line) >= 12:
            return line.lower()
    return ""


def search(query: str = "", skill: str = "", limit: int = 20, min_score: int = 0, include_archived=False):
    """Simple ranked search over title, symptoms and fix. Skill match counts extra."""
    # Each article with its helpful / not-helpful vote counts; archived articles only when asked for (staff views).
    rows = all_(f"""SELECT a.*, (SELECT COUNT(*) FROM article_feedback f WHERE f.article_id = a.id AND f.helpful = 1) AS helped,
                           (SELECT COUNT(*) FROM article_feedback f WHERE f.article_id = a.id AND f.helpful = 0) AS not_helped
                    FROM articles a {'' if include_archived else "WHERE a.status = 'published'"}""")
    words = set(tokens(query))
    err = _first_error_line(query)
    out = []
    for a in rows:
        title, symptoms, body = a["title"].lower(), a["symptoms"].lower(), a["body"].lower()
        score = 0
        for w in words:
            # Weights: a keyword in the title counts most, then the symptoms (error text), then the fix itself.
            score += 3 * (w in title) + 2 * (w in symptoms) + (w in body)
        # Pasted error text matches the symptoms (whole line, or its first 60 characters when the tail differs).
        if err and (err in symptoms or err[:60] in symptoms):
            score += 8
        if skill and a["skill"].lower() == skill.lower():
            score += 4
        # No query and no skill: list every article (score 1 so it passes the default min_score of 0).
        if not words and not skill:
            score = 1
        if score > min_score:
            a["score"] = score
            a["snippet"] = snippet(a["body"])
            out.append(a)
    # Best score first, then most "helpful" votes, then alphabetical.
    out.sort(key=lambda a: (-a["score"], -a["helped"], a["title"]))
    return out[:limit]


def suggest(skill: str, text: str, limit: int = 3):
    """Only reasonably close matches, so students aren't shown noise."""
    has_text = bool(tokens(text))
    return search(text, skill, limit=limit, min_score=5 if has_text else 3)


def snippet(body: str, n: int = 160) -> str:
    """The article body flattened to one line and cut to `n` characters (with "…") for result lists."""
    flat = " ".join((body or "").split())
    return flat if len(flat) <= n else flat[: n - 1] + "…"
