"""What the dashboard asks and does. The pages themselves are React, in the folder dashboard/.

Every POST needs the token, and only this computer's own names are answered.
"""

import json
import re
import secrets
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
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
from spendsweep.report import money, short_id
from spendsweep.rules.base import Finding, Fix
from spendsweep.store import Store, StoreError, only_one_fixer
from spendsweep.web.desk import Desk, Job

type OpenBench = Callable[[Store, Callable[[str], None]], Bench]
type RunScan = Callable[[Store], Scan]

MAX_BODY_BYTES = 10_000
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
    # Our own script and pictures only, and no other site may show us in a frame.
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; connect-src 'self'; "
    "img-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
# The addresses that React shows a page for
PAGES = ("/", "/problems", "/problem", "/fixes", "/fix/progress", "/settings", "/about")
# The only page that Python sends. React draws everything inside it.
SHELL = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="token" content="{token}">
<title>SpendSweep</title>
<link rel="icon" href="/static/mark.svg">
<div id="root"></div>
<script type="module" src="/static/app.js"></script>
</html>
"""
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


def _fix_name(fix: str) -> str:
    """The store also holds refused undos, as "undo stop_instance", and "none"."""
    kind = fix.removeprefix("undo ")
    name = BUTTONS[Fix(kind)] if kind in Fix else "No fix for this problem"
    return f"Undo: {name}" if kind != fix else name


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

    points: list[dict[str, Any]]  # x, y, when, usd
    scale: list[str]  # the amounts at the top, in the middle and at the bottom
    days: list[dict[str, Any]]  # x, day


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
        {
            "x": round(i * step, 1),
            "y": round(HEIGHT * float(1 - total.usd / top), 1),
            "when": _when(at),
            "usd": money(total.usd),
        }
        for i, (at, total) in enumerate(points)
    ]
    one_day = len({at.astimezone().date() for at, _ in points}) == 1
    every = (len(drawn) + 4) // 5
    days = [
        {"x": place["x"], "day": f"{at.astimezone():{'%H:%M' if one_day else '%d %b'}}"}
        for place, (at, _) in list(zip(drawn, points, strict=True))[::-1][::every]
    ]
    return Chart(drawn, [f"{usd.normalize():f}" for usd in (top, top / 2, Decimal(0))], days)


def _amount(usd: Decimal | None) -> str | None:
    """Money goes to the browser as finished text, so it never becomes a float there."""
    return None if usd is None else money(usd)


def _failed(scan: Scan) -> list[dict[str, Any]]:
    return [{"rule": c.rule_id, "region": c.region, "error": c.error} for c in scan.failed]


def _finding(finding: Finding) -> dict[str, Any]:
    """What the list and the page of one problem both show."""
    return {
        "rule": finding.rule_id,
        "region": finding.region,
        "id": finding.resource_id,
        "title": finding.title,
        "usd": _amount(finding.monthly_usd),
        "up_to": finding.basis == "upper_bound",
        "confidence": finding.confidence,
        "can_fix": finding.fix is not None,
    }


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
    shell = SHELL.format(token=token)

    async def posted(request: Request) -> Mapping[str, str]:
        """The JSON of a POST. Every POST passes here first, and without the token no further."""
        if request.method != "POST":
            return {}
        sent = request.headers.get("X-Token", "")
        if not secrets.compare_digest(sent.encode(), token.encode()):
            raise HTTPException(
                403,
                "This did not come from this dashboard, or the dashboard was started again since. "
                "Nothing was changed. Reload the page and try again.",
            )
        body = b""
        async for part in request.stream():
            body += part
            if len(body) > MAX_BODY_BYTES:
                raise HTTPException(413, "The request is too big.")
        try:
            fields = json.loads(body or b"{}")
        except ValueError:
            fields = None
        if not isinstance(fields, dict) or not all(isinstance(v, str) for v in fields.values()):
            raise HTTPException(400, "The request is not readable.")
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

    def message(title: str, text: str, status: int) -> JSONResponse:
        return JSONResponse({"title": title, "text": text}, status)

    @app.exception_handler(AnyHTTPException)
    async def show_error(request: Request, error: AnyHTTPException) -> Response:
        if request.method == "GET" and not request.url.path.startswith(("/api/", "/static/")):
            return HTMLResponse(shell, error.status_code)  # React says that there is no such page
        titles = {403: "Refused", 404: "Not found"}
        return message(titles.get(error.status_code, "Error"), error.detail, error.status_code)

    def show_page() -> HTMLResponse:
        return HTMLResponse(shell)

    for path in PAGES:
        app.get(path)(show_page)

    def wanted(scan: Scan | None, asked: Mapping[str, str]) -> tuple[Scan, Finding]:
        """The problem that the person looked at, and only if it is from the newest scan."""
        if scan is None or scan.id != asked.get("scan"):
            raise UnclearError("a newer scan was saved since; open the problem again")
        return scan, choose_finding(scan, asked.get("id", ""), asked.get("rule", ""))

    @app.get("/api/overview")
    def overview() -> dict[str, Any]:
        """The last scan, for the home page and the page of all problems."""
        with Store(database) as store:
            scan = store.load_scan()
            if scan is None:
                return {"scan": None}
            points = trend(store.last_scans(scan.account_id, TREND_SCANS))
            first_seen = store.first_seen(scan.account_id)
            fixed = store.fixed_since(scan)
        total = scan.total
        # What the fix buttons can still save. It uses the same sum as the total, so nothing
        # is counted twice.
        fixable = add_up(f for f in scan.findings if f.fix and problem_key(f) not in fixed)
        most = max((f.monthly_usd or Decimal(0) for f in scan.findings), default=Decimal(0))
        chart = _chart(points)
        return {
            "scan": {
                "account": scan.account_id[-4:],
                "when": _when(scan.started_at),
                "regions": scan.regions,
                "lab": scan.lab,
                "price_source": scan.price_source,
                "notes": scan.notes,
                "checks": len(scan.checks),
                "failed": _failed(scan),
            },
            "total": {
                "usd": money(total.usd),
                "year": money(total.usd * 12),
                "zero": not total.usd,
                "up_to": total.upper_bound,
                "unpriced": total.unpriced,
            },
            "fixable_share": _share(fixable.usd, total.usd),
            "fixed": len(fixed),
            "chart": asdict(chart) if chart else None,
            "problems": [
                {
                    **_finding(f),
                    "short": short_id(f.resource_id),
                    "share": _share(f.monthly_usd, most),
                    "first_seen": _when(seen) if (seen := first_seen.get(problem_key(f))) else None,
                    "fixed": problem_key(f) in fixed,
                }
                for f in scan.findings
            ],
            "overlap": sum((f.monthly_usd or 0 for f in scan.findings if f.confidence != "low"), 0)
            != total.usd,
            "unknown": [
                {"id": name, "short": short_id(name), "rule": c.rule_id, "why": why}
                for c in scan.checks
                for name, why in c.unknown.items()
            ],
        }

    @app.get("/api/fixes")
    def fixes() -> list[dict[str, Any]]:
        with Store(database) as store:
            scan = store.load_scan()
            actions = store.last_actions(scan.account_id, SHOWN_ACTIONS) if scan else []
        return [
            {
                "action": action.id,
                "name": _fix_name(action.fix),
                "status": STATUS[action.status],
                "id": action.resource_id,
                "region": action.region,
                "when": _when(action.created_at),
                "reason": action.reason,
            }
            for action in actions
        ]

    @app.get("/api/settings")
    def show_settings() -> dict[str, Any]:
        """Without the account numbers and roles, which nobody needs to see here."""
        return {
            "thresholds": settings.thresholds.model_dump(mode="json"),
            "fix": settings.fix.model_dump(mode="json"),
            "regions": settings.regions,
            "lab": settings.lab,
            "version": __version__,
        }

    @app.post("/api/scan")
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
        return JSONResponse({}, 202)

    @app.get("/api/problem")
    def problem(rule: str = "", region: str = "", id: str = "") -> dict[str, Any]:
        with Store(database) as store:
            scan = store.load_scan()
            found = (
                [f for f in scan.findings if problem_key(f) == (rule, region, id)] if scan else []
            )
            if scan is None or not found:
                raise HTTPException(404, "This problem is not in the last scan.")
            finding = found[0]
            seen = store.first_seen(scan.account_id).get(problem_key(finding))
            fixed = store.fixed_since(scan).get(problem_key(finding))
        usd = finding.monthly_usd
        return {
            **_finding(finding),
            "scan": scan.id,
            "why": WHY[finding.rule_id],
            "year": _amount(None if usd is None else usd * 12),
            "first_seen": _when(seen) if seen else None,
            "evidence": [
                {"key": key, "label": _label(key), "value": _value(value)}
                for facts in (finding.measurements, finding.facts)
                for key, value in facts.items()
            ],
            "billed": [{"unit": u, "usd": _amount(part)} for u, part in finding.savings.items()],
            "fixed_by": fixed.id if fixed else None,
        }

    @app.post("/api/fix/check")
    def check(asked: Annotated[Mapping[str, str], Depends(posted)]) -> Response:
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
        return JSONResponse({"button": BUTTONS[finding.fix], "changes": changes, "undo": undo})

    @app.post("/api/fix/apply")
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
        return JSONResponse({}, 202)

    @app.get("/api/progress")
    def progress() -> dict[str, Any] | None:
        return asdict(desk.job) if desk.job else None

    return app
