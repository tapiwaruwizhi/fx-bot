"""Send email through an SMTP account (Gmail by default).

Gmail setup (once):
  1. Turn on 2-step verification for the Google account.
  2. Create an app password at https://myaccount.google.com/apppasswords.
  3. In .env: SMTP_USER=<the Gmail address>, SMTP_PASSWORD=<the app password>,
     and optionally EMAIL_TO=<where to send; default SMTP_USER>.

The app password is a password: keep it in .env only.
"""
from __future__ import annotations

import smtplib
from email.message import EmailMessage

from config import settings


def configured() -> bool:
    return bool(settings.smtp_host and settings.smtp_user and settings.smtp_password)


def recipient() -> str:
    return settings.email_to or settings.smtp_user


def send(subject: str, text: str) -> None:
    """Send a plain-text email to EMAIL_TO. Raises if it can't."""
    if not configured():
        raise RuntimeError("email not configured (SMTP_USER / SMTP_PASSWORD)")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.smtp_user
    msg["To"] = recipient()
    msg.set_content(text)
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as s:
        s.starttls()
        s.login(settings.smtp_user, settings.smtp_password)
        s.send_message(msg)
