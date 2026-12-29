"""The dashboard: who may ask, what it shows, and that it fixes only through the guards."""

import re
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
from spendsweep.rules import ALL_RULES
from spendsweep.rules.base import Finding, Fix
from spendsweep.store import SCHEMA, Store, StoreError, only_one_fixer
from spendsweep.web.app import BUTTONS, STATUS, WHY, _chart, create_app
from tests.fakes import REGION
from tests.test_fix import ACCOUNT, World

HOME = "http://127.0.0.1:8787"


def words(page: str) -> str:
    """What a person reads, without the tags."""
    return " ".join(re.sub(r"<[^>]+>", " ", page).split())


@dataclass
class Site:
    world: World
    web: TestClient
    app: Any

    def form(self, scan: Scan, resource_id: str, **more: str) -> dict[str, str]:
        finding = next(f for f in scan.findings if f.resource_id == resource_id)
        return {
            "token": self.app.state.token,
            "scan": scan.id,
            "rule": finding.rule_id,
            "id": resource_id,
            **more,
        }

    def apply(self, form: dict[str, str]) -> str:
        """Press the last button, wait for the fix, and read the page about it."""
        answer = self.web.post("/fix/apply", data=form, follow_redirects=False)
        assert (answer.status_code, answer.headers["location"]) == (303, "/fix/progress")
        self.app.state.desk.thread.join(60)
        return self.web.get("/fix/progress").text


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


@pytest.mark.parametrize("path", ["/fix/check", "/fix/apply", "/scan", "/problem", "/nothing"])
@pytest.mark.parametrize("token", [None, "", "wrong", "é"])
def test_post_without_the_token_is_refused(site: Site, path: str, token: str | None) -> None:
    disk = site.world.disk()
    form = site.form(site.world.scan("EBS-001"), disk, typed=disk)
    del form["token"]
    if token is not None:
        form["token"] = token
    status = site.web.post(path, data=form).status_code
    assert status == 403 if path in ("/fix/check", "/fix/apply", "/scan") else status in (404, 405)
    assert site.app.state.desk.job is None
    assert site.world.changes == []


@pytest.mark.parametrize("host", ["evil.example", "127.0.0.1.evil.example", "192.168.1.5:8787", ""])
def test_wrong_host_name_is_refused(site: Site, host: str) -> None:
    assert site.web.get("/", headers={"Host": host}).status_code == 400
    assert site.web.post("/fix/apply", headers={"Host": host}).status_code == 400


@pytest.mark.parametrize("host", ["127.0.0.1:8787", "localhost:8787", "localhost"])
def test_own_host_names_work(site: Site, host: str) -> None:
    assert site.web.get("/", headers={"Host": host}).status_code == 200


def test_no_scripts_and_nothing_from_other_sites(site: Site) -> None:
    disk = site.world.disk()
    scan = site.world.scan("EBS-001")
    problem = f"/problem?rule=EBS-001&region={REGION}&id={disk}"
    menu = ["/", "/problems", "/fixes", "/fix/progress", "/settings", "/about"]
    pages = [site.web.get(path) for path in [*menu, problem]]
    pages.append(site.web.post("/fix/check", data=site.form(scan, disk)))
    for page in pages:
        assert page.status_code == 200
        assert "default-src 'none'" in page.headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
        assert "<script" not in page.text
        assert not re.search(r'(src|href)="(https?:)?//', page.text)
        assert "style=" not in page.text  # the policy above would block it
    assert site.web.get("/static/style.css").status_code == 200
    assert site.web.get("/docs").status_code == 404
    assert site.web.get("/openapi.json").status_code == 404


def test_too_big_form(site: Site) -> None:
    assert site.web.post("/fix/check", data={"token": "x" * 20_000}).status_code == 413


# What it shows


def test_no_scan_yet(site: Site) -> None:
    assert "No scan yet" in site.web.get("/").text
    assert site.web.get("/problem").status_code == 404


def test_home_shows_total_and_problems(site: Site) -> None:
    disk = site.world.disk()
    scan = site.world.scan("EBS-001")
    text = site.web.get("/").text
    assert "$0.73" in text
    assert f"id={disk}" in text
    assert "1 of 1 checks ran" in words(text)
    assert ACCOUNT not in text
    page = site.web.get("/problem", params={"rule": "EBS-001", "region": REGION, "id": disk}).text
    assert disk in page
    assert "Size in GB" in page
    assert "Check this fix" in page
    assert scan.id in page


def test_failed_and_unknown_never_look_clean(site: Site) -> None:
    scan = site.world.scan("EBS-001")
    checks = [
        CheckRun("EBS-001", REGION, error="DescribeVolumes: permission denied"),
        CheckRun("NET-002", REGION, 1, {"nat-1": "no traffic data"}),
    ]
    bad = replace(scan, id="bad", checks=checks, started_at=site.world.now())
    site.world.store.start_scan(bad.id, ACCOUNT, bad.started_at, {})
    site.world.store.finish_scan(bad, site.world.now())
    text = site.web.get("/").text
    assert "No waste found" not in text
    assert "not every check ran" in text
    assert "permission denied" in text
    assert "no traffic data" in text


def _save(site: Site, scan_id: str, *findings: Finding) -> None:
    now = site.world.now()
    scan = Scan(ACCOUNT, [REGION], now, [CheckRun("NET-003", REGION, 1)], findings, "t", True)
    site.world.store.start_scan(scan_id, ACCOUNT, now, {})
    site.world.store.finish_scan(replace(scan, id=scan_id), now)


def test_names_from_aws_are_escaped_and_missing_prices_are_not_zero(site: Site) -> None:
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
    home = site.web.get("/").text
    assert "<b>" not in home
    assert "unknown" in home
    assert "1 with an unknown price" in home
    page = site.web.get("/problem", params={"rule": "NET-003", "region": REGION, "id": name})
    assert page.status_code == 200
    assert "<b>" not in page.text
    assert "Unknown price" in page.text
    assert "Report only" in page.text
    assert "Check this fix" not in page.text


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
        assert chart.top >= Decimal(usd)
        assert all(0 <= x <= 420 and 0 <= y <= 150 for x, y, _, _ in chart.points)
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

    plan = site.web.post("/fix/check", data=form)
    assert plan.status_code == 200
    assert "Back up and delete the disk" in plan.text
    assert "type the full ID" in plan.text
    assert site.world.changes == []

    text = site.apply({**form, "typed": disk})
    assert "Fixed and checked" in text
    assert site.world.changes == ["CreateSnapshot", "DeleteVolume"]
    assert not site.world.exists(disk)
    action_id = site.app.state.desk.job.action_id
    assert f"spendsweep undo {action_id} --apply" in text

    assert "1 fixed since this scan" in site.web.get("/").text
    assert "0% of the waste can be fixed" in words(site.web.get("/").text)
    assert f"spendsweep undo {action_id} --apply" in site.web.get("/fixes").text
    page = site.web.get("/problem", params={"rule": "EBS-001", "region": REGION, "id": disk}).text
    assert action_id in page
    assert "Check this fix" not in page


@pytest.mark.parametrize("typed", [None, "", "vol-wrong"])
def test_wrong_typed_id_is_refused_with_its_reason(site: Site, typed: str | None) -> None:
    disk = site.world.disk()
    form = site.form(site.world.scan("EBS-001"), disk)
    text = site.apply(form if typed is None else {**form, "typed": typed})
    assert "Refused" in text
    assert "The typed ID does not match" in text
    assert site.world.changes == []
    with Store(Path(site.app.state.database)) as store:
        (action, _) = store._actions("1 = 1")[-1]
    assert (action.status, action.reason) == ("blocked", "the typed ID does not match")


def test_guards_also_refuse_here(site: Site) -> None:
    disk = site.world.disk()
    form = site.form(site.world.scan("EBS-001"), disk, typed=disk)
    site.world.attach(disk)
    answer = site.web.post("/fix/check", data=form)
    assert (answer.status_code, "Nothing was changed" in answer.text) == (409, True)
    assert "Refused" in site.apply(form)
    assert site.world.changes == []


def test_page_of_an_older_scan_cannot_fix(site: Site) -> None:
    disk = site.world.disk()
    form = site.form(site.world.scan("EBS-001"), disk, typed=disk)
    site.world.scan("EBS-001")
    assert "newer scan" in site.web.post("/fix/check", data=form).text
    assert "newer scan" in site.apply(form)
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
        assert site.web.post("/fix/apply", data=form, follow_redirects=False).status_code == 303
        assert waiting.wait(60)
        assert 'http-equiv="refresh"' in site.web.get("/fix/progress").text
        assert site.web.post("/fix/apply", data=form).status_code == 409
        with (
            pytest.raises(StoreError, match="another fix is running"),
            only_one_fixer(site.app.state.database),
        ):
            pass
    finally:
        go_on.set()
    site.app.state.desk.thread.join(60)
    assert "Fixed and checked" in site.web.get("/fix/progress").text


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_unexpected_error_is_not_shown_as_running(site: Site) -> None:
    disk = site.world.disk()
    form = site.form(site.world.scan("EBS-001"), disk, typed=disk)

    def broken(_operation: str) -> None:
        raise RuntimeError("bug")

    site.world.on_change = broken
    text = site.apply(form)
    assert "Not finished" in text
    assert "Something unexpected went wrong" in text


def test_progress_without_a_fix(site: Site) -> None:
    assert "Nothing is running" in site.web.get("/fix/progress").text


# The scan button


def test_scan_button_saves_a_new_scan_and_changes_nothing(site: Site) -> None:
    disk = site.world.disk()
    form = {"token": site.app.state.token}
    answer = site.web.post("/scan", data=form, follow_redirects=False)
    assert (answer.status_code, answer.headers["location"]) == (303, "/fix/progress")
    site.app.state.desk.thread.join(60)
    assert "Scan finished" in site.web.get("/fix/progress").text
    assert disk in site.web.get("/problems").text
    assert site.world.changes == []


def test_scan_button_says_why_it_failed(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_keys(*_rules: str) -> Scan:
        raise SignInError("no keys")

    monkeypatch.setattr(site.world, "scan", no_keys)
    site.web.post("/scan", data={"token": site.app.state.token})
    site.app.state.desk.thread.join(60)
    page = site.web.get("/fix/progress").text
    assert "Not finished" in page
    assert "Could not sign in to AWS: no keys" in page
