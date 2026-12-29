"""The pages. Every POST needs the token, and only this computer's own names are answered."""

import re
import secrets
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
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

from spendsweep import __version__
from spendsweep.aws import SignInError
from spendsweep.config import Settings
from spendsweep.engine import Scan, Total, add_up, problem_key, trend
from spendsweep.fix.actions import UnfinishedError
from spendsweep.fix.bench import Bench
from spendsweep.fix.guard import RefusedError, UnclearError, choose_finding
from spendsweep.inventory import InventoryError
from spendsweep.report import FIX_LABELS, amount, money, short_id
from spendsweep.rules.base import Finding, Fix
from spendsweep.store import Store, StoreError, only_one_fixer
from spendsweep.web.desk import Desk, Job

type OpenBench = Callable[[Store, Callable[[str], None]], Bench]
type RunScan = Callable[[Store], Scan]

MAX_FORM_BYTES = 10_000
TREND_SCANS = 12
SHOWN_ACTIONS = 100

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
STATUS = {
    "planned": "Not finished",
    "backed_up": "Not finished",
    "applied": "Not finished",
    "verified": "Fixed",
    "blocked": "Refused",
    "failed": "Failed",
    "undone": "Undone",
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
    # No scripts, pictures and styles only from here, and no other site may show us in a frame.
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; img-src 'self'; "
    "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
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


@dataclass(frozen=True)
class Chart:
    """The trend line, in the units of its drawing."""

    points: list[tuple[float, float, datetime, Total]]
    top: Decimal
    days: list[tuple[float, str]]


WIDTH, HEIGHT = 420, 150  # the drawing area of the chart


def _chart(points: list[tuple[datetime, Total]]) -> Chart | None:
    """Only for drawing, so floats are fine here. The exact amounts stand next to the points."""
    if len(points) < 2:
        return None
    peak = max(total.usd for _, total in points)
    # The first round number above every point
    size = Decimal(10) ** max(peak.adjusted(), 0) if peak else Decimal(1)
    top = next(size * n for n in (1, 2, 4, 6, 8, 10, 20) if size * n >= peak)
    step = WIDTH / (len(points) - 1)
    drawn = [
        (round(i * step, 1), round(HEIGHT * float(1 - total.usd / top), 1), at, total)
        for i, (at, total) in enumerate(points)
    ]
    one_day = len({at.astimezone().date() for at, _ in points}) == 1
    every = (len(drawn) + 4) // 5
    days = [
        (x, f"{at.astimezone():{'%H:%M' if one_day else '%d %b'}}")
        for x, _, at, _ in drawn[::-1][::every]
    ]
    return Chart(drawn, top, days)


def _plan(lines: list[str]) -> tuple[list[str], list[str]]:
    """What the guards said, as what will change and what undo can do."""
    sentences = re.split(r"(?<=[.]) ", " ".join(lines))
    undo = [s for s in sentences if s.startswith(("Undo ", "THIS MAY BE IMPOSSIBLE TO UNDO"))]
    return [s for s in sentences if s not in undo], undo


def create_app(
    database: Path, settings: Settings, open_bench: OpenBench, run_scan: RunScan
) -> FastAPI:
    token = secrets.token_urlsafe(32)  # new at every start
    desk = Desk()
    pages = Environment(
        loader=PackageLoader("spendsweep.web"), autoescape=True, undefined=StrictUndefined
    )
    pages.filters.update(
        money=money, amount=amount, short=short_id, when=_when, label=_label, value=_value
    )
    pages.globals.update(token=token, fix_labels=FIX_LABELS, version=__version__)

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

    def overview(name: str) -> HTMLResponse:
        """The last scan: in short on the home page, in full on the page of all problems."""
        with Store(database) as store:
            scan = store.load_scan()
            if scan is None:
                return page("empty.html", active="home")
            points = trend(store.last_scans(scan.account_id, TREND_SCANS))
            first_seen = store.first_seen(scan.account_id)
            fixed = store.fixed_since(scan)
        # What the fix buttons can still save. It uses the same sum as the total, so nothing
        # is counted twice.
        fixable = add_up(f for f in scan.findings if f.fix and problem_key(f) not in fixed)
        most = max((f.monthly_usd or Decimal(0) for f in scan.findings), default=Decimal(0))
        return page(
            name,
            scan=scan,
            total=scan.total,
            fixable=fixable,
            fixable_share=_share(fixable.usd, scan.total.usd),
            chart=_chart(points),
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
            overlap=sum((f.monthly_usd or 0 for f in scan.findings if f.confidence != "low"), 0)
            != scan.total.usd,
            unknown=[(c, name, why) for c in scan.checks for name, why in c.unknown.items()],
        )

    @app.get("/")
    def home() -> HTMLResponse:
        return overview("home.html")

    @app.get("/problems")
    def problems() -> HTMLResponse:
        return overview("problems.html")

    @app.get("/fixes")
    def fixes() -> HTMLResponse:
        with Store(database) as store:
            scan = store.load_scan()
            actions = store.last_actions(scan.account_id, SHOWN_ACTIONS) if scan else []
        rows = [(action, BUTTONS[Fix(action.fix)], STATUS[action.status]) for action in actions]
        return page("fixes.html", rows=rows)

    @app.get("/settings")
    def show_settings() -> HTMLResponse:
        return page("settings.html", settings=settings)

    @app.get("/about")
    def about() -> HTMLResponse:
        return page("about.html")

    @app.post("/scan")
    def scan_again() -> Response:
        """Only reads from AWS, like `spendsweep scan`."""

        def work(job: Job) -> None:
            try:
                with Store(database) as store:
                    run_scan(store)
            except EXPECTED as error:
                job.result = _explain(error)
                job.state = "failed"
                return
            job.state = "done"

        if not desk.start(Job(title="Scan", kind="scan"), work):
            return message("Not possible", "A fix or a scan is still running.", 409)
        return RedirectResponse("/fix/progress", 303)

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
        changes, undo = _plan(lines)
        return page(
            "plan.html",
            scan=scan,
            finding=finding,
            changes=changes,
            undo=undo,
            button=BUTTONS[finding.fix],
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
            return message("Not possible", "A fix or a scan is still running.", 409)
        return RedirectResponse("/fix/progress", 303)

    @app.get("/fix/progress")
    def progress() -> Response:
        return page("progress.html", job=desk.job)

    return app
