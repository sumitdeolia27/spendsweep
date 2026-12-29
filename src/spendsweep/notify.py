"""One short message about a scan, to Slack or by email. Settings come from the environment only."""

import json
import os
import smtplib
import ssl
from email.message import EmailMessage
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

from spendsweep.engine import Scan
from spendsweep.report import amount, short_id, summary

TIMEOUT = 30
NOT_SET_UP = (
    "No alert sent: set SPENDSWEEP_SLACK_WEBHOOK, or SPENDSWEEP_SMTP_URL and SPENDSWEEP_EMAIL_TO."
)


class NotifyError(Exception):
    """The alert did not go out. The text never holds the webhook, the password or the address."""


def message(scan: Scan) -> str:
    account = f"account ••••{scan.account_id[-4:]}"
    lines = [f"SpendSweep, {account}, {', '.join(scan.regions)}", summary(scan)]
    if scan.lab:
        lines.append("Using lab thresholds: ages and waiting times are shortened.")
    for f in scan.findings[:3]:
        price = "price unknown" if f.monthly_usd is None else f"${amount(f)} a month"
        lines.append(f"• {f.title}, {short_id(f.resource_id)}: {price}")
    lines.extend(f"FAILED {c.rule_id} in {c.region}: {c.error}" for c in scan.failed)
    return "\n".join(lines)


def send(text: str) -> str:
    """Send to everything that is set up, and say where it went."""
    slack = os.environ.get("SPENDSWEEP_SLACK_WEBHOOK")
    smtp = os.environ.get("SPENDSWEEP_SMTP_URL")
    sent, problems = [], []
    if slack:
        try:
            _to_slack(slack, text)
            sent.append("Slack")
        except NotifyError as error:
            problems.append(str(error))
    if smtp:
        try:
            _to_email(smtp, os.environ.get("SPENDSWEEP_EMAIL_TO", ""), text)
            sent.append("email")
        except NotifyError as error:
            problems.append(str(error))
    if problems:
        raise NotifyError("; ".join(problems))
    return f"Alert sent: {' and '.join(sent)}." if sent else NOT_SET_UP


# `from None` below: the original error can hold the secret URL.


def _to_slack(webhook: str, text: str) -> None:
    if not webhook.startswith("https://"):
        raise NotifyError("SPENDSWEEP_SLACK_WEBHOOK must start with https://")
    for char, escaped in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;")):  # Slack's own rule
        text = text.replace(char, escaped)
    try:
        request = Request(  # noqa: S310 - https only, checked above
            webhook, json.dumps({"text": text}).encode(), {"Content-Type": "application/json"}
        )
        with urlopen(request, timeout=TIMEOUT):  # noqa: S310
            pass
    except HTTPError as error:
        code = error.code
        error.close()
        raise NotifyError(f"Slack refused the message: HTTP {code}") from None
    except (OSError, HTTPException, ValueError) as error:
        raise NotifyError(f"could not reach Slack: {type(error).__name__}") from None


def _to_email(url: str, to: str, text: str) -> None:
    """`url` is smtps://user:password@host, or smtp:// for a server that starts TLS later."""
    if not to:
        raise NotifyError("SPENDSWEEP_EMAIL_TO is missing")
    wrong_url = NotifyError("SPENDSWEEP_SMTP_URL must look like smtps://user:password@host")
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise wrong_url from None
    if not host or parts.scheme not in ("smtp", "smtps"):
        raise wrong_url
    user, password = unquote(parts.username or ""), unquote(parts.password or "")
    tls = ssl.create_default_context()
    try:
        mail = EmailMessage()
        mail["Subject"] = "SpendSweep: nightly scan"
        mail["From"] = user if "@" in user else to
        mail["To"] = to
        mail.set_content(text)
        with (
            smtplib.SMTP_SSL(host, port or 465, timeout=TIMEOUT, context=tls)
            if parts.scheme == "smtps"
            else smtplib.SMTP(host, port or 587, timeout=TIMEOUT)
        ) as server:
            if parts.scheme == "smtp":
                server.starttls(context=tls)  # fails if the server cannot: never in the clear
            if user:
                server.login(user, password)
            server.send_message(mail)
    except (OSError, ValueError) as error:  # smtplib's own errors are OSErrors
        raise NotifyError(f"could not send the email: {type(error).__name__}") from None
