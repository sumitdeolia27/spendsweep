"""The dashboard: who may ask, what it shows, and that it fixes only through the guards."""

import re
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from spendsweep.aws import SignInError
from spendsweep.engine import CheckRun, Scan, trend
from spendsweep.fix.guard import RefusedError
from spendsweep.rules import ALL_RULES
from spendsweep.rules.base import Finding, Fix
from spendsweep.store import SCHEMA, Store, StoreError, only_one_fixer
from spendsweep.web.app import BUTTONS, PAGES, STATUS, WHY, _chart, create_app
from tests.fakes import REGION
from tests.test_fix import ACCOUNT, World

HOME = "http://127.0.0.1:8787"
ROOT = Path(__file__).parent.parent


@dataclass
class Site:
    world: World
    web: TestClient
    app: Any

    def ask(self, path: str, **query: str) -> Any:
        answer = self.web.get(f"/api/{path}", params=query)
        assert answer.status_code == 200
        return answer.json()

    def problem(self, disk: str) -> Any:
        return self.ask("problem", rule="EBS-001", region=REGION, id=disk)

    def post(self, path: str, fields: dict[str, str] | None = None) -> Any:
        token = {"X-Token": self.app.state.token}
        return self.web.post(f"/api/{path}", json=fields or {}, headers=token)

    def form(self, scan: Scan, resource_id: str, **more: str) -> dict[str, str]:
        finding = next(f for f in scan.findings if f.resource_id == resource_id)
        return {
            "scan": scan.id,
            "rule": finding.rule_id,
            "id": resource_id,
            **more,
        }

    def apply(self, form: dict[str, str]) -> Any:
        """Press the last button, wait for the fix, and ask how it went."""
        assert self.post("fix/apply", form).status_code == 202
        self.app.state.desk.thread.join(60)
        return self.ask("progress")


class _Bench:
    """The real guards and fixes, on the mock account of `World`."""

    def __init__(self, world: World, store: Store, say: Any) -> None:
        self.world, self.store, self.say = world, store, say
        self.account = world.account

    def fixer(self, _region: str) -> Any:
        self.world.store = self.store  # a database connection belongs to one thread
        fixer = self.world.fixer()
        fixer._say = self.say
        return fixer

    def finish_earlier_actions(self) -> None:
        self.fixer(REGION).finish_earlier_actions(REGION)


def _scan_into(world: World, store: Store) -> Scan:
    world.store = store  # a database connection belongs to one thread
    return world.scan("EBS-001")


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Site]:
    database = tmp_path / "web.db"
    with mock_aws(), Store(database) as store:
        world = World(store)
        app = create_app(
            database,
            world.settings,
            lambda own, say: _Bench(world, own, say),  # type: ignore[arg-type,return-value]
            lambda own: _scan_into(world, own),
        )
        with TestClient(app, base_url=HOME) as web:
            yield Site(world, web, app)


# Who may ask


@pytest.mark.parametrize("path", ["fix/check", "fix/apply", "scan"])
@pytest.mark.parametrize("token", [None, "", "wrong", "é"])
def test_post_without_the_token_is_refused(site: Site, path: str, token: str | None) -> None:
    disk = site.world.disk()
    form = site.form(site.world.scan("EBS-001"), disk, typed=disk)
    headers = {} if token is None else {b"X-Token": token.encode()}
    answer = site.web.post(f"/api/{path}", json=form, headers=headers)
    assert (answer.status_code, answer.json()["title"]) == (403, "Refused")
    assert site.app.state.desk.job is None
    assert site.world.changes == []


def test_a_form_on_another_site_cannot_press_a_button(site: Site) -> None:
    # A form can send fields, but no header of its own, so the token among them is not enough.
    form = {"token": site.app.state.token, "X-Token": site.app.state.token}
    assert site.web.post("/api/scan", data=form).status_code == 403
    assert site.app.state.desk.job is None


@pytest.mark.parametrize("host", ["evil.example", "127.0.0.1.evil.example", "192.168.1.5:8787", ""])
def test_wrong_host_name_is_refused(site: Site, host: str) -> None:
    for path in ("/", "/api/overview"):
        assert site.web.get(path, headers={"Host": host}).status_code == 400
    assert site.web.post("/api/fix/apply", headers={"Host": host}).status_code == 400


@pytest.mark.parametrize("host", ["127.0.0.1:8787", "localhost:8787", "localhost"])
def test_own_host_names_work(site: Site, host: str) -> None:
    assert site.web.get("/", headers={"Host": host}).status_code == 200


def test_pages_load_only_our_own_script(site: Site) -> None:
    for path in PAGES:
        page = site.web.get(path)
        assert page.status_code == 200
        policy = page.headers["Content-Security-Policy"]
        assert "default-src 'none'; script-src 'self'; connect-src 'self'" in policy
        assert "frame-ancestors 'none'" in policy
        assert "unsafe" not in policy
        assert re.findall(r"<script[^>]*>", page.text) == [
            '<script type="module" src="/static/app.js">'
        ]
        assert not re.search(r'(src|href)="(https?:)?//', page.text)
        assert f'content="{site.app.state.token}"' in page.text
    assert site.web.get("/static/app.js").status_code == 200
    assert site.web.get("/nothing").status_code == 404
    assert site.web.get("/docs").status_code == 404
    assert site.web.get("/openapi.json").status_code == 404


def test_react_shows_every_address_that_the_server_answers() -> None:
    routes = (ROOT / "dashboard" / "src" / "main.tsx").read_text(encoding="utf-8")
    assert tuple(re.findall(r'^  "(/.*?)": \{ menu', routes, re.MULTILINE)) == PAGES


def test_only_react_and_typescript() -> None:
    kept = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert "dashboard/src/main.tsx" in kept
    assert [name for name in kept if re.search(r"\.(html?|s?css|m?jsx?)$", name)] == []


def test_unreadable_requests(site: Site) -> None:
    token = {"X-Token": site.app.state.token}
    for body, status in (("x" * 20_000, 413), ("{", 400), ("[]", 400), ('{"id": 1}', 400)):
        assert site.web.post("/api/fix/check", content=body, headers=token).status_code == status


# What it shows


def test_no_scan_yet(site: Site) -> None:
    assert site.ask("overview") == {"scan": None}
    assert site.ask("fixes") == []
    assert site.web.get("/api/problem").status_code == 404


def test_overview_and_problem(site: Site) -> None:
    disk = site.world.disk()
    scan = site.world.scan("EBS-001")
    answer = site.web.get("/api/overview")
    assert ACCOUNT not in answer.text
    data = answer.json()
    assert (data["total"]["usd"], data["total"]["zero"]) == ("0.73", False)
    assert (data["scan"]["checks"], data["scan"]["failed"]) == (1, [])
    (row,) = data["problems"]
    assert (row["id"], row["usd"], row["share"], row["can_fix"]) == (disk, "0.73", "100.0", True)
    page = site.problem(disk)
    assert (page["scan"], page["usd"], page["year"]) == (scan.id, "0.73", "8.76")
    assert {"key": "size_gb", "label": "Size in GB", "value": "8"} in page["evidence"]


def test_settings_hide_the_account(site: Site) -> None:
    answer = site.web.get("/api/settings")
    assert answer.json()["thresholds"] == site.world.settings.thresholds.model_dump()
    assert ACCOUNT not in answer.text
    assert "arn" not in answer.text


def test_failed_and_unknown_never_look_clean(site: Site) -> None:
    scan = site.world.scan("EBS-001")
    checks = [
        CheckRun("EBS-001", REGION, error="DescribeVolumes: permission denied"),
        CheckRun("NET-002", REGION, 1, {"nat-1": "no traffic data"}),
    ]
    bad = replace(scan, id="bad", checks=checks, started_at=site.world.now())
    site.world.store.start_scan(bad.id, ACCOUNT, bad.started_at, {})
    site.world.store.finish_scan(bad, site.world.now())
    data = site.ask("overview")
    assert data["scan"]["failed"] == [
        {"rule": "EBS-001", "region": REGION, "error": "DescribeVolumes: permission denied"}
    ]
    assert [(u["id"], u["why"]) for u in data["unknown"]] == [("nat-1", "no traffic data")]


def _save(site: Site, scan_id: str, *findings: Finding) -> None:
    now = site.world.now()
    scan = Scan(ACCOUNT, [REGION], now, [CheckRun("NET-003", REGION, 1)], findings, "t", True)
    site.world.store.start_scan(scan_id, ACCOUNT, now, {})
    site.world.store.finish_scan(replace(scan, id=scan_id), now)


def test_missing_prices_are_not_zero(site: Site) -> None:
    name = '<b>"x"&y</b>'
    finding = Finding(
        rule_id="NET-003",
        region=REGION,
        resource_id=name,
        title="Load balancer with nothing behind it",
        facts={"note": name},
        savings={name: None},
    )
    _save(site, "odd", finding)
    data = site.ask("overview")
    assert data["problems"][0]["usd"] is None
    assert data["total"]["unpriced"] == 1
    page = site.ask("problem", rule="NET-003", region=REGION, id=name)
    assert (page["usd"], page["year"], page["can_fix"]) == (None, None, False)
    assert (page["id"], page["billed"]) == (name, [{"unit": name, "usd": None}])


def test_every_check_and_fix_has_its_words() -> None:
    assert {rule.id for rule in ALL_RULES} == WHY.keys()
    assert set(Fix) == BUTTONS.keys()
    known = re.search(r"CREATE TABLE actions.*?status IN\s*\((.*?)\)", SCHEMA, re.DOTALL)
    assert known
    assert set(re.findall(r"\w+", known[1])) == STATUS.keys()


def test_chart_fits_every_point(site: Site) -> None:
    site.world.disk()
    scan = site.world.scan("EBS-001")
    for usd in ("0", "0.73", "7.3", "72.61", "100", "123456"):
        points = [(scan.started_at, replace(scan.total, usd=Decimal(usd)))]
        assert _chart(points) is None  # one point is no trend
        chart = _chart(points * 12)
        assert chart
        assert Decimal(chart.scale[0]) >= Decimal(usd)
        assert all(0 <= p["x"] <= 420 and 0 <= p["y"] <= 150 for p in chart.points)
        assert len(chart.days) <= 5


def test_trend_uses_only_scans_that_can_be_compared(site: Site) -> None:
    site.world.disk()
    first = site.world.scan("EBS-001", "NET-001")
    ok = first.checks
    failed = [ok[0], replace(ok[1], error="denied")]
    later = [first.started_at + timedelta(hours=n) for n in range(5)]
    other = replace(first, started_at=later[1], checks=failed, findings=[])
    lab = replace(first, started_at=later[2], lab=False)
    second = replace(first, started_at=later[3], findings=[])
    assert [(at, total.usd) for at, total in trend([second, lab, other, first])] == [
        (later[0], first.total.usd),
        (later[3], Decimal(0)),
    ]
    # The newest scan is the partial one: compare only the check that ran.
    points = trend([replace(first, started_at=later[4], checks=failed), second, first])
    assert [at for at, _ in points] == [later[0], later[3], later[4]]
    assert trend([]) == []
    assert trend([replace(first, checks=[replace(c, error="x") for c in ok])]) == []


# The fix button


def test_fix_button_shows_the_plan_then_asks_then_fixes(site: Site) -> None:
    disk = site.world.disk()
    scan = site.world.scan("EBS-001")
    form = site.form(scan, disk)

    plan = site.post("fix/check", form)
    assert plan.status_code == 200
    assert plan.json()["button"] == "Back up and delete the disk"
    assert plan.json()["changes"]
    assert plan.json()["undo"]
    assert site.world.changes == []

    job = site.apply({**form, "typed": disk})
    assert job["state"] == "done"
    assert site.world.changes == ["CreateSnapshot", "CreateVolume", "DeleteVolume", "DeleteVolume"]
    assert not site.world.exists(disk)

    data = site.ask("overview")
    assert (data["fixed"], data["fixable_share"]) == (1, "0")
    (past,) = site.ask("fixes")
    assert (past["action"], past["status"]) == (job["action_id"], "Fixed")
    assert site.problem(disk)["fixed_by"] == job["action_id"]


def test_fixes_page_also_shows_refused_undos_and_reports(site: Site) -> None:
    disk = site.world.disk()
    scan = site.world.scan("EBS-001")
    action = site.world.apply(scan, disk)
    with pytest.raises(RefusedError):
        site.world.undoer().apply(action, ACCOUNT, lambda: "wrong")
    report_only = scan.findings[0].model_copy(update={"fix": None})
    with pytest.raises(RefusedError):
        site.world.fixer().dry_run(scan, report_only)
    assert [(row["name"], row["status"]) for row in site.ask("fixes")] == [
        ("No fix for this problem", "Refused"),
        ("Undo: Back up and delete the disk", "Refused"),
        ("Back up and delete the disk", "Fixed"),
    ]


@pytest.mark.parametrize("typed", [None, "", "vol-wrong"])
def test_wrong_typed_id_is_refused_with_its_reason(site: Site, typed: str | None) -> None:
    disk = site.world.disk()
    form = site.form(site.world.scan("EBS-001"), disk)
    job = site.apply(form if typed is None else {**form, "typed": typed})
    assert (job["state"], job["result"]) == ("refused", "The typed ID does not match")
    assert site.world.changes == []
    with Store(Path(site.app.state.database)) as store:
        (action, _) = store._actions("1 = 1")[-1]
    assert (action.status, action.reason) == ("blocked", "the typed ID does not match")


def test_guards_also_refuse_here(site: Site) -> None:
    disk = site.world.disk()
    form = site.form(site.world.scan("EBS-001"), disk, typed=disk)
    site.world.attach(disk)
    answer = site.post("fix/check", form)
    assert (answer.status_code, "Nothing was changed" in answer.text) == (409, True)
    assert site.apply(form)["state"] == "refused"
    assert site.world.changes == []


def test_page_of_an_older_scan_cannot_fix(site: Site) -> None:
    disk = site.world.disk()
    form = site.form(site.world.scan("EBS-001"), disk, typed=disk)
    site.world.scan("EBS-001")
    assert "newer scan" in site.post("fix/check", form).json()["text"]
    assert "newer scan" in site.apply(form)["result"]
    assert site.world.changes == []


def test_only_one_fix_at_a_time(site: Site) -> None:
    disk = site.world.disk()
    form = site.form(site.world.scan("EBS-001"), disk, typed=disk)
    waiting, go_on = threading.Event(), threading.Event()

    def pause(_operation: str) -> None:
        waiting.set()
        assert go_on.wait(60)

    site.world.on_change = pause
    try:
        assert site.post("fix/apply", form).status_code == 202
        assert waiting.wait(60)
        assert site.ask("progress")["state"] == "running"
        assert site.post("fix/apply", form).status_code == 409
        with (
            pytest.raises(StoreError, match="another fix is running"),
            only_one_fixer(site.app.state.database),
        ):
            pass
    finally:
        go_on.set()
    site.app.state.desk.thread.join(60)
    assert site.ask("progress")["state"] == "done"


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_unexpected_error_is_not_shown_as_running(site: Site) -> None:
    disk = site.world.disk()
    form = site.form(site.world.scan("EBS-001"), disk, typed=disk)

    def broken(_operation: str) -> None:
        raise RuntimeError("bug")

    site.world.on_change = broken
    job = site.apply(form)
    assert job["state"] == "failed"
    assert "Something unexpected went wrong" in job["result"]


def test_progress_without_a_fix(site: Site) -> None:
    assert site.ask("progress") is None


# The scan button


def test_scan_button_saves_a_new_scan_and_changes_nothing(site: Site) -> None:
    disk = site.world.disk()
    assert site.post("scan").status_code == 202
    site.app.state.desk.thread.join(60)
    job = site.ask("progress")
    assert (job["kind"], job["state"]) == ("scan", "done")
    assert [row["id"] for row in site.ask("overview")["problems"]] == [disk]
    assert site.world.changes == []


def test_scan_button_says_why_it_failed(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_keys(*_rules: str) -> Scan:
        raise SignInError("no keys")

    monkeypatch.setattr(site.world, "scan", no_keys)
    site.post("scan")
    site.app.state.desk.thread.join(60)
    job = site.ask("progress")
    assert (job["state"], job["result"]) == ("failed", "Could not sign in to AWS: no keys")
