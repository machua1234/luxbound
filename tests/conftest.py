"""Shared pytest setup for every test file.

Only one fixture lives here: an autouse guard that removes the SMTP settings from the environment, so no test can
send real email. Without SMTP_HOST the mailer just records messages in the `outbox` table, which is what the tests
check. Each test file builds its own temporary database in its own module-scoped fixture.
"""

import pytest


@pytest.fixture(autouse=True)
def _no_real_email(monkeypatch):
    """Tests never send real email, even if a .env with SMTP settings exists."""
    for var in ("SMTP_HOST", "SMTP_USER", "SMTP_PASS", "BREVO_API_KEY"):
        monkeypatch.delenv(var, raising=False)
