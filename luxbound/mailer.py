"""Sending email: through Brevo's web API, or over SMTP. With neither set up, mail is only recorded in the outbox
(Admin → Outbox).

This is the only place that talks to a mail service. notify.py records every email in the `outbox` table and then calls
`send_mail`; `python -m luxbound mail-test` and the readiness check use `transport_name` / `is_live`.
- BREVO_API_KEY: send with Brevo's HTTPS API (free plan: 300 emails a day). Works on hosts that block SMTP ports,
  such as Render's free plan. MAIL_FROM must be a sender you've verified in Brevo. Used first when set.
- SMTP_HOST, SMTP_PORT (default 587), SMTP_SECURE, SMTP_USER, SMTP_PASS, MAIL_FROM: any SMTP server, e.g. Gmail.
"""
import json
import os
import smtplib
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import parseaddr

BREVO_URL = "https://api.brevo.com/v3/smtp/email"


def transport_name() -> str:
    """"brevo" or "smtp" when email is set up, otherwise "outbox-only"."""
    if os.environ.get("BREVO_API_KEY"):
        return "brevo"
    return "smtp" if os.environ.get("SMTP_HOST") else "outbox-only"


def is_live() -> bool:
    """True when emails actually go out (Brevo or SMTP), not just into the outbox."""
    return transport_name() != "outbox-only"


def mail_from() -> str:
    """The From address (MAIL_FROM, or a placeholder for the demo)."""
    return os.environ.get("MAIL_FROM") or "LuxDevHQ Progress & Support <progress@luxdevhq.test>"


def send_brevo(to: str, subject: str, text: str) -> str:
    """Send one plain-text email with Brevo's API. Raises RuntimeError with Brevo's message if it refuses."""
    name, addr = parseaddr(mail_from())
    body = json.dumps({"sender": {"name": name or "LuxDevHQ Progress & Support", "email": addr},
                       "to": [{"email": to}], "subject": subject, "textContent": text}).encode()
    req = urllib.request.Request(BREVO_URL, data=body, method="POST", headers={
        "api-key": os.environ["BREVO_API_KEY"], "content-type": "application/json", "accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read()
    except urllib.error.HTTPError as err:
        # Brevo explains the problem in the body, e.g. an unverified sender or an invalid key.
        detail = err.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"Brevo refused the email ({err.code}): {detail}") from None
    return "sent"


def send_mail(to: str, subject: str, text: str) -> str:
    """Returns 'sent', or 'logged' when no email service is set up. Raises if the service refuses or can't be reached."""
    if os.environ.get("BREVO_API_KEY"):
        return send_brevo(to, subject, text)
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
