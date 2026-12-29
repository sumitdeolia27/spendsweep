import io
import json
import smtplib
from decimal import Decimal
from email.message import EmailMessage, Message
from typing import Any, Self
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from spendsweep.engine import CheckRun, Scan
from spendsweep.notify import NOT_SET_UP, NotifyError, message, send
from spendsweep.report import as_json, as_table, redact, without_ids
from spendsweep.rules.base import Finding
from tests.fakes import NOW, REGION
from tests.test_engine import finding

DISK, SERVER = "vol-0123456789abcdef0", "i-0fedcba9876543210"
ACCOUNT = "123456789012"
HOOK = "https://hooks.slack.test/services/T0/B0/secret"
MAIL = "smtps://me@mail.test:secret%21@smtp.mail.test"


def scan_with(*findings: Finding) -> Scan:
    return Scan(
        account_id=ACCOUNT,
        regions=(REGION,),
        started_at=NOW,
        checks=[
            CheckRun("EBS-001", REGION, 3, {SERVER: "not enough data"}),
            CheckRun("NET-001", REGION, error=f"no: arn:aws:iam::{ACCOUNT}:role/x and {DISK}"),
        ],
        findings=findings,
        price_source="test",
        lab=False,
        notes=[f"a note about {ACCOUNT}"],
        first_seen={("NET-001", REGION, DISK): NOW},
    )


def found(resource: str, usd: str | None) -> Finding:
    made = finding(savings={resource: None if usd is None else Decimal(usd)})
    return made.model_copy(update={"resource_id": resource, "facts": {"arn": f"arn:{ACCOUNT}"}})


@pytest.fixture(autouse=True)
def nothing_set_up(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SLACK_WEBHOOK", "SMTP_URL", "EMAIL_TO"):
        monkeypatch.delenv(f"SPENDSWEEP_{name}", raising=False)


def test_message_has_the_total_the_top_three_and_the_failed_check() -> None:
    scan = scan_with(found(DISK, "9"), found("b", "8"), found("c", None), found("d", "1"))
    lines = message(scan).splitlines()
    assert lines[1] == "4 problems, $18.00 a month. 1 of 2 checks ran."
    assert "vol-0123…def0: $9.00 a month" in lines[2]
    assert lines[4].endswith("c: price unknown")
    assert lines[5].startswith("FAILED NET-001")
    assert len(lines) == 6


def test_redact_hides_ids_and_keeps_the_numbers() -> None:
    scan = scan_with(found(DISK, "9"), found("my-secret-balancer", "8"))
    hidden = redact(scan)
    for text in (as_table(hidden), as_json(hidden), message(hidden)):
        for secret in (ACCOUNT, "9012", DISK, "0123…def0", SERVER, "my-secret", "arn:"):
            assert secret not in text
    assert hidden.total == scan.total
    assert json.loads(as_json(hidden))["checks"][1]["status"] == "failed"


def test_without_ids_on_a_refused_sign_in() -> None:
    refused = f"User: arn:aws:sts::{ACCOUNT}:assumed-role/a/b is not authorized on {DISK}"
    assert without_ids(refused) == "User: (hidden) is not authorized on (hidden)"


def test_nothing_set_up_is_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    assert send("hello") == NOT_SET_UP
    monkeypatch.setenv("SPENDSWEEP_SLACK_WEBHOOK", "")  # GitHub gives this for a missing secret
    assert send("hello") == NOT_SET_UP


def test_slack_gets_json(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[Request] = []

    def answer(request: Request, timeout: int) -> io.BytesIO:
        asked.append(request)
        return io.BytesIO(b"ok")

    monkeypatch.setattr("spendsweep.notify.urlopen", answer)
    monkeypatch.setenv("SPENDSWEEP_SLACK_WEBHOOK", HOOK)
    assert send("a <b> & c") == "Alert sent: Slack."
    (request,) = asked
    assert request.full_url == HOOK
    assert isinstance(request.data, bytes)
    assert json.loads(request.data) == {"text": "a &lt;b&gt; &amp; c"}


@pytest.mark.parametrize(
    ("webhook", "error"),
    [
        (HOOK, HTTPError(HOOK, 404, "no_service", Message(), None)),
        (HOOK, TimeoutError(HOOK)),
        ("http://hooks.slack.test/secret", None),
        ("https://hooks.slack.test:secret/", None),
    ],
)
def test_slack_errors_never_show_the_webhook(
    monkeypatch: pytest.MonkeyPatch, webhook: str, error: Exception | None
) -> None:
    if error:

        def fail(*_: Any, **__: Any) -> None:
            raise error

        monkeypatch.setattr("spendsweep.notify.urlopen", fail)
    monkeypatch.setenv("SPENDSWEEP_SLACK_WEBHOOK", webhook)
    with pytest.raises(NotifyError) as raised:
        send("hello")
    assert "secret" not in str(raised.value)


class FakeSmtp:
    log: list[Any]
    refuse = False

    def __init__(self, host: str, port: int, **_: Any) -> None:
        self.log.append((host, port))

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None: ...

    def starttls(self, **_: Any) -> None:
        self.log.append("tls")

    def login(self, user: str, password: str) -> None:
        if self.refuse:
            raise smtplib.SMTPAuthenticationError(535, password.encode())
        self.log.append((user, password))

    def send_message(self, mail: EmailMessage) -> None:
        self.log.append((mail["From"], mail["To"], mail.get_content()))


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> type[FakeSmtp]:
    fake = type("Fake", (FakeSmtp,), {"log": []})
    monkeypatch.setattr(smtplib, "SMTP", fake)
    monkeypatch.setattr(smtplib, "SMTP_SSL", fake)
    monkeypatch.setenv("SPENDSWEEP_SMTP_URL", MAIL)
    monkeypatch.setenv("SPENDSWEEP_EMAIL_TO", "you@mail.test")
    return fake


def test_email(smtp: type[FakeSmtp]) -> None:
    assert send("hello") == "Alert sent: email."
    assert smtp.log == [
        ("smtp.mail.test", 465),
        ("me@mail.test", "secret!"),
        ("me@mail.test", "you@mail.test", "hello\n"),
    ]


def test_plain_smtp_starts_tls_before_the_password(
    smtp: type[FakeSmtp], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPENDSWEEP_SMTP_URL", MAIL.replace("smtps", "smtp"))
    send("hello")
    assert smtp.log[:3] == [("smtp.mail.test", 587), "tls", ("me@mail.test", "secret!")]


@pytest.mark.parametrize("url", ["https://secret@x.test", "smtps://", "smtps://a:b@c:secret"])
def test_wrong_email_settings(
    smtp: type[FakeSmtp], monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("SPENDSWEEP_SMTP_URL", url)
    with pytest.raises(NotifyError, match="must look like"):
        send("hello")
    monkeypatch.delenv("SPENDSWEEP_EMAIL_TO")
    with pytest.raises(NotifyError, match="EMAIL_TO is missing"):
        send("hello")


def test_one_failure_does_not_stop_the_other(
    smtp: type[FakeSmtp], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPENDSWEEP_SLACK_WEBHOOK", "http://wrong.test")
    with pytest.raises(NotifyError, match="https"):
        send("hello")
    assert smtp.log[-1][2] == "hello\n"
    smtp.refuse = True
    monkeypatch.delenv("SPENDSWEEP_SLACK_WEBHOOK")
    with pytest.raises(NotifyError) as raised:
        send("hello")
    assert "secret" not in str(raised.value)
