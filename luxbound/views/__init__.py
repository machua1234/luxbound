"""Blueprints for each area of the portal.

Each module in this package defines one Flask Blueprint (`bp`) for an area: auth, account, manage, reports, workload,
timeline, attendance, help, trends, office hours, check-ins, lead, staff, support and student. They are all
registered in luxbound/__init__.py. This file only holds two small helpers the views share.
"""
from flask import request


def safe_back(value: str | None, default: str) -> str:
    """Only allow same-site relative redirects.
    Used for "next"/"back" values from forms and query strings, so a crafted link can't send someone to another site
    ("//evil.example" is a protocol-relative URL, so it is refused too)."""
    v = value or ""
    return v if v.startswith("/") and not v.startswith("//") else default


def form(name: str, default: str = "") -> str:
    """A submitted form field with surrounding spaces removed, or `default` when it is missing or empty."""
    return (request.form.get(name) or default).strip()
