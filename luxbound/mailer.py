"""Email over SMTP. With SMTP_HOST unset, mail is only recorded in the outbox (Admin → Outbox).

This is the only place that talks to a mail server. notify.py records every email in the `outbox` table and then calls
`send_mail`; `python -m luxbound mail-test` and the readiness check use `transport_name`. Settings come from
SMTP_HOST, SMTP_PORT (default 587), SMTP_SECURE, SMTP_USER, SMTP_PASS and MAIL_FROM.
"""
import os
import smtplib
from email.message import EmailMessage


def transport_name() -> str:
    """"smtp" when a mail server is configured, otherwise "outbox-only"."""
    return "smtp" if os.environ.get("SMTP_HOST") else "outbox-only"


def mail_from() -> str:
    """The From address (MAIL_FROM, or a placeholder for the demo)."""
    return os.environ.get("MAIL_FROM") or "LuxDevHQ Progress & Support <progress@luxdevhq.test>"


def send_mail(to: str, subject: str, text: str) -> str:
    """Returns 'sent', or 'logged' when no SMTP server is configured. Raises on SMTP errors."""
    host = os.environ.get("SMTP_HOST")
    if not host:
        return "logged"
    msg = EmailMessage()
    msg["From"] = mail_from()
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)

    port = int(os.environ.get("SMTP_PORT") or 587)
    secure = os.environ.get("SMTP_SECURE", "").lower() == "true"
    user, password = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASS")
    # SMTP_SECURE=true means TLS from the first byte (usually port 465). Otherwise connect in plain text and
    # upgrade with STARTTLS when the server offers it (usually port 587).
    smtp_cls = smtplib.SMTP_SSL if secure else smtplib.SMTP
    with smtp_cls(host, port, timeout=20) as smtp:
        if not secure:
            smtp.ehlo()
            if smtp.has_extn("starttls"):
                smtp.starttls()
                smtp.ehlo()
        if user:
            smtp.login(user, password or "")
        smtp.send_message(msg)
    return "sent"
