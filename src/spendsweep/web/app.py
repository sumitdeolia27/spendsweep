"""The pages. Every POST needs the token, and only this computer's own names are answered."""

import secrets
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import parse_qsl

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, PackageLoader, StrictUndefined
from starlette.exceptions import HTTPException as AnyHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from spendsweep.aws import SignInError
from spendsweep.engine import Scan, problem_key, trend
from spendsweep.fix.actions import UnfinishedError
from spendsweep.fix.bench import Bench
from spendsweep.fix.guard import RefusedError, UnclearError, choose_finding
from spendsweep.inventory import InventoryError
from spendsweep.report import FIX_LABELS, amount, money, short_id
from spendsweep.rules.base import Finding, Fix
from spendsweep.store import Store, StoreError, only_one_fixer
from spendsweep.web.desk import Desk, Job

type OpenBench = Callable[[Store, Callable[[str], None]], Bench]

MAX_FORM_BYTES = 10_000
TREND_SCANS = 30

WHY = {
    "EBS-001": "No server uses this disk, but AWS bills for its full size every hour.",
    "EBS-002": "gp3 is the newer disk type. It gives this disk the same speed for less money.",
    "EBS-003": "The disk this snapshot was made from is gone, and no image needs the snapshot.",
    "EC2-001": "A stopped server costs nothing itself, but its disks and Elastic IPs still do.",
    "EC2-002": "This server runs all the time and does almost nothing.",
    "NET-001": "AWS bills for every public address, also when nothing uses it.",
    "NET-002": "No traffic went through this gateway, but it is billed for every hour.",
    "NET-003": "This load balancer has nothing behind it, so it cannot do any work.",
}
BUTTONS = {
    Fix.DELETE_VOLUME: "Back up and delete the disk",
    Fix.TO_GP3: "Change the disk to gp3",
    Fix.RELEASE_EIP: "Release the address",
    Fix.STOP_INSTANCE: "Stop the server",
}
# The names of facts and measurements that do not read well by themselves
LABELS = {
    "age_days": "Age in days",
    "arn": "ARN",
    "copied": "Copied from another snapshot",
    "iops": "IOPS",
    "network_mb_per_day": "Network in MB a day",
    "peak_cpu_percent": "Peak CPU in percent",
    "public_ip": "Public IP",
    "quiet_hours": "Hours without traffic",
    "size_gb": "Size in GB",
    "stopped_days": "Days since the stop",
    "target_iops": "IOPS as gp3",
    "target_throughput": "MiB/s as gp3",
    "throughput": "MiB/s",
}
HEADERS = {
    # No scripts at all, nothing from other sites, and no other site may show us in a frame.
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; form-action 'self'; "
    "base-uri 'none'; frame-ancestors 'none'",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
# What a fix can answer with, apart from success
EXPECTED = (
    RefusedError,
    StoreError,
    UnclearError,
    SignInError,
    InventoryError,
    UnfinishedError,
    sqlite3.Error,
)


def _when(moment: datetime) -> str:
    return f"{moment.astimezone():%d %b %Y %H:%M}"


def _label(key: str) -> str:
    return LABELS.get(key) or key.replace("_", " ").capitalize()


def _value(value: str | int | bool | None) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, str) and "T" in value:
        try:
            return _when(datetime.fromisoformat(value))
        except ValueError:
            return value
    return str(value)


def _explain(error: Exception) -> str:
    if isinstance(error, SignInError):
        return f"Could not sign in to AWS: {error}"
    if isinstance(error, sqlite3.Error):
        return (
            f"The database failed: {error}. If a change was running, look at the resource in AWS "
            "and at `spendsweep backups list`."
        )
    text = str(error)
    return text[:1].upper() + text[1:]


def _share(usd: Decimal | None, most: Decimal) -> str:
    """The length of a bar in percent. Only for drawing; the exact amount stands next to it."""
    return "0" if not usd or not most else f"{max(usd / most * 100, Decimal(1)):.1f}"


def create_app(database: Path, open_bench: OpenBench) -> FastAPI:
    token = secrets.token_urlsafe(32)  # new at every start
    desk = Desk()
    pages = Environment(
        loader=PackageLoader("spendsweep.web"), autoescape=True, undefined=StrictUndefined
    )
    pages.filters.update(
        money=money, amount=amount, short=short_id, when=_when, label=_label, value=_value
    )
    pages.globals.update(token=token, fix_labels=FIX_LABELS)

    async def posted(request: Request) -> Mapping[str, str]:
        """The form of a POST. Every POST passes here first, and without the token no further."""
        if request.method != "POST":
            return {}
        body = b""
        async for part in request.stream():
            body += part
            if len(body) > MAX_FORM_BYTES:
                raise HTTPException(413, "The form is too big.")
        fields = dict(parse_qsl(body.decode("utf-8", "replace")))
        if not secrets.compare_digest(fields.get("token", "").encode(), token.encode()):
            raise HTTPException(
                403,
                "This form did not come from this dashboard, or the dashboard was started again "
                "since. Nothing was changed. Open the problem again.",
            )
        return fields

    # No /docs: that page loads scripts from another site.
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, dependencies=[Depends(posted)])
    app.state.desk = desk
    app.state.token = token
    app.state.database = database
    app.mount("/static", StaticFiles(packages=[("spendsweep.web", "static")]), name="static")

    @app.middleware("http")
    async def add_headers(
        request: Request, handle: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await handle(request)
        response.headers.update(HEADERS)
        return response

    # Added last, so it looks first. A foreign name here means DNS was used to reach us.
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"], www_redirect=False
    )

    def page(name: str, status: int = 200, **values: Any) -> HTMLResponse:
        return HTMLResponse(pages.get_template(name).render(**values), status)

    def message(title: str, text: str, status: int) -> HTMLResponse:
        return page("message.html", status, title=title, text=text)

    @app.exception_handler(AnyHTTPException)
    async def show_error(_request: Request, error: AnyHTTPException) -> HTMLResponse:
        titles = {403: "Refused", 404: "Not found"}
        return message(titles.get(error.status_code, "Error"), error.detail, error.status_code)

    def wanted(scan: Scan | None, asked: Mapping[str, str]) -> tuple[Scan, Finding]:
        """The problem that the person looked at, and only if it is from the newest scan."""
        if scan is None or scan.id != asked.get("scan"):
            raise UnclearError("a newer scan was saved since; open the problem again")
        return scan, choose_finding(scan, asked.get("id", ""), asked.get("rule", ""))

    @app.get("/")
    def home() -> HTMLResponse:
        with Store(database) as store:
            scan = store.load_scan()
            if scan is None:
                return page("empty.html")
            points = trend(store.last_scans(scan.account_id, TREND_SCANS))
            first_seen = store.first_seen(scan.account_id)
            fixed = store.fixed_since(scan)
        most = max((f.monthly_usd or Decimal(0) for f in scan.findings), default=Decimal(0))
        peak = max((total.usd for _, total in points), default=Decimal(0))
        return page(
            "home.html",
            scan=scan,
            total=scan.total,
            rows=[
                {
                    "finding": f,
                    "share": _share(f.monthly_usd, most),
                    "first_seen": first_seen.get(problem_key(f)),
                    "fixed": problem_key(f) in fixed,
                }
                for f in scan.findings
            ],
            fixed=len(fixed),
            points=[(at, total, _share(total.usd, peak)) for at, total in points],
            peak=peak,
            overlap=sum((f.monthly_usd or 0 for f in scan.findings if f.confidence != "low"), 0)
            != scan.total.usd,
            unknown=[(c, name, why) for c in scan.checks for name, why in c.unknown.items()],
        )

    @app.get("/problem")
    def problem(rule: str = "", region: str = "", id: str = "") -> HTMLResponse:
        with Store(database) as store:
            scan = store.load_scan()
            found = (
                [f for f in scan.findings if problem_key(f) == (rule, region, id)] if scan else []
            )
            if scan is None or not found:
                raise HTTPException(404, "This problem is not in the last scan.")
            return page(
                "problem.html",
                scan=scan,
                finding=found[0],
                why=WHY[found[0].rule_id],
                first_seen=store.first_seen(scan.account_id).get(problem_key(found[0])),
                fixed=store.fixed_since(scan).get(problem_key(found[0])),
            )

    @app.post("/fix/check")
    def check(asked: Annotated[Mapping[str, str], Depends(posted)]) -> HTMLResponse:
        """The dry run: every guard, no change."""
        lines: list[str] = []
        try:
            with Store(database) as store:
                bench = open_bench(store, lines.append)
                scan, finding = wanted(store.load_scan(account_id=bench.account.id), asked)
                bench.fixer(finding.region).dry_run(scan, finding)
        except EXPECTED as error:
            return message("Not possible", f"{_explain(error)}. Nothing was changed.", 409)
        assert finding.fix is not None  # noqa: S101 - guard 1 made sure
        return page(
            "plan.html", scan=scan, finding=finding, lines=lines, button=BUTTONS[finding.fix]
        )

    @app.post("/fix/apply")
    def apply(asked: Annotated[Mapping[str, str], Depends(posted)]) -> Response:
        """The same guards again, then the change. The typed ID is one of the guards."""

        def work(job: Job) -> None:
            try:
                with only_one_fixer(database), Store(database) as store:
                    bench = open_bench(store, job.lines.append)
                    bench.finish_earlier_actions()
                    scan, finding = wanted(store.load_scan(account_id=bench.account.id), asked)
                    job.title = finding.title
                    action = bench.fixer(finding.region).apply(
                        scan, finding, lambda: asked.get("typed", "")
                    )
            except EXPECTED as error:
                job.result = _explain(error)
                refused = isinstance(error, RefusedError | StoreError | UnclearError | SignInError)
                job.state = "refused" if refused else "failed"
                return
            job.action_id = action.id
            job.result = action.reason or ""
            job.state = "done" if action.status == "verified" else "failed"

        if not desk.start(Job(title="Fix", resource_id=asked.get("id", "")), work):
            return message("Not possible", "Another fix is still running.", 409)
        return RedirectResponse("/fix/progress", 303)

    @app.get("/fix/progress")
    def progress() -> Response:
        if desk.job is None:
            return RedirectResponse("/", 303)
        return page("progress.html", job=desk.job)

    return app
