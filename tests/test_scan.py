"""The whole command against moto, inside the test process."""

import json
import re
import runpy
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.client import BaseClient
from botocore.exceptions import ClientError
from moto import mock_aws
from typer.testing import CliRunner, Result

from spendsweep.cli import app
from spendsweep.config import ConfigError, load_settings
from spendsweep.inventory import AwsInventory, InventoryError, metric_period

ROOT = Path(__file__).parent.parent
LAB = str(ROOT / "spendsweep.lab.toml")
SEED = runpy.run_path(str(ROOT / "scripts" / "seed_mock.py"))
WITHOUT = runpy.run_path(str(ROOT / "scripts" / "without.py"))

WASTE = {
    "EBS-001": "unattached",
    "EBS-002": "old-type",
    "EBS-003": "leftover-snapshot",
    "EC2-001": "stopped",
    "EC2-002": "idle",
    "NET-001": "unused-ip",
    "NET-002": "quiet-nat",
    "NET-003": "empty-lb",
}


@dataclass
class Demo:
    planted: dict[str, str]
    first: Result
    refused: Result
    table: Result
    too_much: Result
    shown: Result
    calls: set[str]
    open_after_refusal: set[str]
    public: Result
    no_alert: Result


def invoke(*args: str) -> Result:
    return CliRunner().invoke(app, list(args))


@pytest.fixture(scope="module")
def demo(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Demo]:
    """Seeding and scanning are slow, so do them once and look at the results in many tests."""
    database = tmp_path_factory.mktemp("demo") / "demo.db"
    calls: set[str] = set()
    original = BaseClient._make_api_call

    def record(client: Any, operation: str, params: Any) -> Any:
        calls.add(operation)
        return original(client, operation, params)

    with mock_aws(), pytest.MonkeyPatch.context() as patch:
        patch.setenv("SPENDSWEEP_DB", str(database))
        patch.setenv("SPENDSWEEP_CONFIG", LAB)
        # Tells the scan to use the built-in prices; moto answers inside this process anyway.
        patch.setattr("spendsweep.cli._uses_mock", lambda: True)
        planted = SEED["seed"](partial(boto3.client, region_name="ap-south-1"))
        patch.setattr(BaseClient, "_make_api_call", record)

        first = invoke("scan", "--format", "json")
        with WITHOUT["refused"]("DescribeAddresses"):
            refused = invoke("scan", "--fail-over", "0")
        db = sqlite3.connect(database)
        still_open = {
            row[0] for row in db.execute("SELECT rule_id FROM lifecycle WHERE resolved_at IS NULL")
        }
        db.close()
        table = invoke("scan", "--fail-over", "72.85")
        too_much = invoke("scan", "--fail-over", "72.84")
        shown = invoke("show")
        for name in ("SPENDSWEEP_SLACK_WEBHOOK", "SPENDSWEEP_SMTP_URL"):
            patch.delenv(name, raising=False)
        public = invoke("scan", "--redact", "--notify", "--format", "json")
        patch.setenv("SPENDSWEEP_SLACK_WEBHOOK", "http://not-safe.test")
        no_alert = invoke("scan", "--notify")
        yield Demo(
            planted, first, refused, table, too_much, shown, calls, still_open, public, no_alert
        )


def test_finds_8_of_8_and_no_look_alikes(demo: Demo) -> None:
    assert demo.first.exit_code == 0, demo.first.output
    document = json.loads(demo.first.output)
    found = {f["rule_id"]: f["resource_id"] for f in document["findings"]}
    assert found == {rule: demo.planted[name] for rule, name in WASTE.items()}
    assert len(document["findings"]) == 8


def test_nat_without_metrics_is_unknown(demo: Demo) -> None:
    unknown = [c["unknown"] for c in json.loads(demo.first.output)["checks"] if c["unknown"]]
    assert unknown == [{demo.planted["silent-nat"]: "no traffic data"}]


def test_table_total(demo: Demo) -> None:
    assert "8 problems, up to $72.84 a month. 8 of 8 checks ran." in demo.table.output
    assert "1 resource could not be judged: nat-" in demo.table.output
    assert "0 new, 0 gone, same cost (6 checks compared)" in demo.table.output
    assert "was first seen unused on" in demo.table.output


def test_public_report_has_no_ids(demo: Demo) -> None:
    assert demo.public.exit_code == 0
    assert "No alert sent: set SPENDSWEEP_SLACK_WEBHOOK" in demo.public.stderr
    document = json.loads(demo.public.stdout)
    assert document["total"] == json.loads(demo.first.output)["total"]
    for secret in ("123456789012", "arn:", *demo.planted.values()):
        assert secret not in demo.public.output


def test_alert_that_did_not_go_out_is_an_error(demo: Demo) -> None:
    assert demo.no_alert.exit_code == 2
    assert "8 problems" in demo.no_alert.stdout
    assert "the alert was not sent" in demo.no_alert.stderr


def test_scan_only_reads(demo: Demo) -> None:
    assert demo.calls
    assert all(re.match(r"(Describe|Get)|AssumeRole$", call) for call in demo.calls)


def test_scanner_policy_allows_every_call(demo: Demo) -> None:
    spec = (ROOT / "SPEC.md").read_text(encoding="utf-8")
    policy = json.loads(spec.split("\nScanner:\n\n```json\n")[1].split("```")[0])
    allowed = {action.split(":")[1] for action in policy["Statement"][0]["Action"]}
    # AWS allows this one to everybody.
    assert demo.calls - allowed == {"GetCallerIdentity"}


def test_refused_call_is_partial_and_closes_nothing(demo: Demo) -> None:
    assert demo.refused.exit_code == 3  # and not 1, although waste is above --fail-over
    assert "6 of 8 checks ran" in demo.refused.output
    for rule in ("EC2-001", "NET-001"):
        assert (
            f"FAILED {rule} in ap-south-1: DescribeAddresses: permission denied"
            in demo.refused.output
        )
    assert demo.open_after_refusal == set(WASTE)


def test_fail_over(demo: Demo) -> None:
    assert demo.table.exit_code == 0
    assert demo.too_much.exit_code == 1


def test_show_repeats_the_last_scan(demo: Demo) -> None:
    assert demo.shown.exit_code == 0
    assert demo.shown.output == demo.too_much.output


def test_role_is_assumed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPENDSWEEP_DB", str(tmp_path / "x.db"))
    monkeypatch.setattr("spendsweep.cli._uses_mock", lambda: True)
    config = tmp_path / "s.toml"
    config.write_text(
        'regions = ["ap-south-1"]\nscanner_role_arn = "arn:aws:iam::210987654321:role/scanner"\n'
    )
    target = tmp_path / "report.json"
    with mock_aws():
        result = invoke(
            "scan", "--config", str(config), "--format", "json", "--output", str(target)
        )
    assert (result.exit_code, result.output) == (0, "")
    assert json.loads(target.read_text(encoding="utf-8"))["account_id"] == "210987654321"


def test_wrong_settings_exit_2(tmp_path: Path) -> None:
    config = tmp_path / "s.toml"
    config.write_text('regions = ["ap-south-1"]\n[thresholds]\nunatached_days = 7\n')
    result = invoke("scan", "--config", str(config))
    assert result.exit_code == 2
    assert "thresholds.unatached_days" in result.output


@pytest.mark.parametrize("amount", ["lots", "-1", "NaN"])
def test_wrong_fail_over_exits_2(amount: str) -> None:
    assert invoke("scan", f"--fail-over={amount}").exit_code == 2


def test_show_without_scans_exits_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPENDSWEEP_DB", str(tmp_path / "x.db"))
    result = invoke("show")
    assert result.exit_code == 2
    assert "no scan saved yet" in result.output


def test_prices_on_the_mock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPENDSWEEP_DB", str(tmp_path / "x.db"))
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:1")
    shown = invoke("prices", "show", "--config", LAB)
    assert shown.exit_code == 0
    assert "ebs:gp3:gb" in shown.output
    assert invoke("prices", "refresh", "--config", LAB).exit_code == 2


def test_missing_settings_file_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read"):
        load_settings(tmp_path / "none.toml")


def test_shipped_settings_match_the_defaults() -> None:
    settings = load_settings(ROOT / "spendsweep.toml")
    assert settings.model_dump() == type(settings)(regions=("ap-south-1",)).model_dump()


@pytest.mark.parametrize("code", ["UnauthorizedOperation", "AccessDenied", "AccessDeniedException"])
def test_refused_call_fails_once_and_is_remembered(code: str) -> None:
    calls = []

    def client(service: str) -> Any:
        calls.append(service)
        raise ClientError({"Error": {"Code": code, "Message": ""}}, "DescribeVolumes")

    inventory = AwsInventory(client, "ap-south-1")
    for _ in range(2):
        with pytest.raises(InventoryError, match="DescribeVolumes: permission denied"):
            inventory.volumes()
    assert calls == ["ec2"]
    assert inventory.has_instance_store("t3.micro") is None


@pytest.mark.parametrize("hours", [1, 72, 73, 336])
def test_one_metric_call_stays_under_1440_points(hours: int) -> None:
    window = timedelta(hours=hours)
    assert window.total_seconds() / metric_period(window) < 1440


@pytest.mark.parametrize("endpoint", ["", "https://ec2.ap-south-1.amazonaws.com"])
def test_seed_refuses_real_aws(endpoint: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ENDPOINT_URL", endpoint)
    with pytest.raises(SystemExit, match="must point to the mock"):
        SEED["mock_endpoint"]()
