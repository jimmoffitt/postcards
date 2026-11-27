"""Send a short alert email through Gmail. Used by feed_monitor.py (from
GitHub Actions) and poster.py (on the Pi, when a feed starts rerunning).

Environment (on the Pi, from app/.local.env):
    GMAIL_ADDRESS, GMAIL_APP_PASSWORD  sender (a Gmail app password, not the account password)
    ALERT_TO                           default comma-separated recipients
"""

from __future__ import annotations

import os
import smtplib
from email.message import EmailMessage


def recipients(env_var: str = "ALERT_TO") -> list[str]:
    """Addresses in env_var, falling back to ALERT_TO."""
    raw = os.environ.get(env_var) or os.environ.get("ALERT_TO") or ""
    return [a.strip() for a in raw.split(",") if a.strip()]


def send(subject: str, body: str, to: list[str] = None) -> None:
    """Raises KeyError if the Gmail settings are missing, ValueError with no
    recipients, smtplib/OSError errors if sending fails."""
    sender = os.environ["GMAIL_ADDRESS"]
    password = os.environ["GMAIL_APP_PASSWORD"]
    to = to if to is not None else recipients()
    if not to:
        raise ValueError("no recipients (set ALERT_TO)")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, ", ".join(to), subject
    msg.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(sender, password)
        smtp.send_message(msg)
