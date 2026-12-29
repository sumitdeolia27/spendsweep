"""The whole command against moto, inside the test process."""

import json
import runpy
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws
from typer.testing import CliRunner

from spendsweep.cli import app
from spendsweep.config import ConfigError, load_settings
from spendsweep.inventory import AwsInventory, InventoryError, metric_period

ROOT = Path(__file__).parent.parent
LAB = str(ROOT / "spendsweep.lab.toml")
SEED = runpy.run_path(str(ROOT / "scripts" / "seed_mock.py"))


@pytest.fixture
def ec2() -> Iterator[Any]:
    with mock_aws():
        yield boto3.client("ec2", region_name="ap-south-1")


def test_scan_finds_the_planted_disks_and_no_look_alikes(ec2: Any) -> None:
    disks = SEED["seed"](ec2)

    result = CliRunner().invoke(app, ["scan", "--config", LAB, "--format", "json"])

    assert result.exit_code == 0, result.output
    found = {(f["rule_id"], f["resource_id"]) for f in json.loads(result.output)["findings"]}
    assert found == {("EBS-001", disks["unattached"]), ("EBS-002", disks["old-type"])}


def test_scan_writes_a_file(ec2: Any, tmp_path: Path) -> None:
    target = tmp_path / "report.txt"
    result = CliRunner().invoke(app, ["scan", "--config", LAB, "--output", str(target)])
    assert (result.exit_code, result.output) == (0, "")
    assert "0 problems, $0.00 a month" in target.read_text(encoding="utf-8")


def test_role_is_assumed(ec2: Any, tmp_path: Path) -> None:
    config = tmp_path / "s.toml"
    config.write_text(
        'regions = ["ap-south-1"]\nscanner_role_arn = "arn:aws:iam::210987654321:role/scanner"\n'
    )
    result = CliRunner().invoke(app, ["scan", "--config", str(config), "--format", "json"])
    assert json.loads(result.output)["account_id"] == "210987654321"


def test_wrong_settings_exit_2(tmp_path: Path) -> None:
    config = tmp_path / "s.toml"
    config.write_text('regions = ["ap-south-1"]\n[thresholds]\nunatached_days = 7\n')
    result = CliRunner().invoke(app, ["scan", "--config", str(config)])
    assert result.exit_code == 2
    assert "thresholds.unatached_days" in result.output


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


@pytest.mark.parametrize("hours", [1, 72, 73, 336])
def test_one_metric_call_stays_under_1440_points(hours: int) -> None:
    window = timedelta(hours=hours)
    assert window.total_seconds() / metric_period(window) < 1440


@pytest.mark.parametrize("endpoint", ["", "https://ec2.ap-south-1.amazonaws.com"])
def test_seed_refuses_real_aws(endpoint: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ENDPOINT_URL", endpoint)
    with pytest.raises(SystemExit, match="must point to the mock"):
        SEED["mock_endpoint"]()
