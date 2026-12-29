import ast
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

import spendsweep.rules
from spendsweep.config import Thresholds
from spendsweep.inventory import Volume
from spendsweep.prices import built_in_prices
from spendsweep.report import money
from spendsweep.rules.base import Fix, RuleResult
from spendsweep.rules.ebs_gp2 import OldDiskType, matching_gp3
from spendsweep.rules.ebs_unattached import UnattachedDisk
from tests.fakes import NOW, FakeInventory, volume

SECOND = timedelta(seconds=1)
WEEK = timedelta(days=7)


def unattached(
    disk: Volume, *, last_metric: timedelta | None = None, days: int = 7
) -> tuple[RuleResult, FakeInventory]:
    inv = FakeInventory([disk])
    if last_metric is not None:
        inv.last_metric[disk.id] = NOW - last_metric
    cfg = Thresholds(unattached_days=days)
    return UnattachedDisk().run(inv, cfg, built_in_prices(), NOW), inv


def old_type(disk: Volume) -> RuleResult:
    return OldDiskType().run(FakeInventory([disk]), Thresholds(), built_in_prices(), NOW)


# EBS-001


def test_unattached_disk_costs_its_whole_price() -> None:
    result, _ = unattached(volume(100, "gp3", iops=3000, throughput=125))

    (finding,) = result.findings
    assert finding.monthly_usd == Decimal("9.12")
    assert finding.fix is Fix.DELETE_VOLUME


def test_unattached_disk_includes_paid_speed() -> None:
    result, _ = unattached(volume(100, "gp3", iops=4000, throughput=225))

    # 9.12 + 1,000 x 0.0057 + 100 x 0.0456
    assert result.findings[0].monthly_usd == Decimal("19.38")


@pytest.mark.parametrize(
    ("age", "flagged"), [(WEEK - SECOND, False), (WEEK, True), (WEEK + SECOND, True)]
)
def test_unattached_age_threshold(age: timedelta, flagged: bool) -> None:
    assert bool(unattached(volume(age=age))[0].findings) is flagged


@pytest.mark.parametrize(
    ("last_metric", "flagged"), [(WEEK - SECOND, False), (WEEK, False), (WEEK + SECOND, True)]
)
def test_recent_metrics_mean_recent_use(last_metric: timedelta, flagged: bool) -> None:
    assert bool(unattached(volume(), last_metric=last_metric)[0].findings) is flagged


def test_zero_days_turns_off_age_but_still_looks_back_an_hour() -> None:
    result, inv = unattached(volume(age=timedelta(0)), days=0)
    assert result.findings
    assert inv.windows == [timedelta(hours=1)]

    in_use_lately, _ = unattached(volume(), days=0, last_metric=timedelta(minutes=30))
    assert not in_use_lately.findings


@pytest.mark.parametrize("state", ["in-use", "creating", "deleting", "error"])
def test_only_available_disks_are_unattached(state: str) -> None:
    assert not unattached(volume(state=state))[0].findings


@pytest.mark.parametrize("kind", ["io2", "gp3a", "io2a", "st1"])
def test_disk_with_no_known_price_is_found_and_not_free(kind: str) -> None:
    (finding,) = unattached(volume(kind=kind))[0].findings
    assert finding.monthly_usd is None


# EBS-002


@pytest.mark.parametrize(
    ("size", "saving"), [(100, "2.28"), (170, "3.88"), (500, "5.70"), (2000, "22.80")]
)
def test_gp2_saving(size: int, saving: str) -> None:
    (finding,) = old_type(volume(size, "gp2", state="in-use")).findings
    assert finding.monthly_usd is not None
    assert money(finding.monthly_usd) == saving
    assert finding.fix is Fix.TO_GP3


@pytest.mark.parametrize(("size", "flagged"), [(249, False), (250, False), (251, True)])
def test_gp2_break_even(size: int, flagged: bool) -> None:
    assert bool(old_type(volume(size, "gp2")).findings) is flagged


@pytest.mark.parametrize("size", [171, 200])
def test_gp2_that_would_cost_more_as_gp3_is_left_alone(size: int) -> None:
    assert not old_type(volume(size, "gp2")).findings


def test_171_gb_costs_more_as_gp3() -> None:
    prices = built_in_prices()
    gp2 = prices.disk_month("ap-south-1", "gp2", 171, None, None)
    gp3 = prices.disk_month("ap-south-1", "gp3", 171, *matching_gp3(171))
    assert gp2 is not None
    assert gp3 is not None
    assert money(gp3 - gp2) == "1.80"


@pytest.mark.parametrize(
    ("size", "target"),
    [
        (1, (3000, 125)),
        (170, (3000, 125)),
        (171, (3000, 250)),
        (1000, (3000, 250)),
        (1001, (3003, 250)),
        (5333, (15999, 250)),
        (5334, (16000, 250)),
        (16000, (16000, 250)),
    ],
)
def test_matching_speed(size: int, target: tuple[int, int]) -> None:
    assert matching_gp3(size) == target


def test_gp2_without_a_price_is_unknown_not_clean() -> None:
    result = old_type(volume(100, "gp2", region="eu-north-1"))
    assert not result.findings
    assert result.unknown == {"vol-1": "no disk price for eu-north-1"}


# Every check


@pytest.mark.parametrize("rule", spendsweep.rules.ALL_RULES, ids=lambda rule: str(rule.id))
def test_ignored_resources_are_skipped(rule: spendsweep.rules.Rule) -> None:
    disk = volume(100, "gp2", tags={"spendsweep-ignore": "true"})
    result = rule.run(FakeInventory([disk]), Thresholds(), built_in_prices(), NOW)
    assert (result.examined, list(result.findings)) == (0, [])


def test_rules_never_import_boto3() -> None:
    folder = Path(spendsweep.rules.__file__).parent
    for file in folder.glob("*.py"):
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            assert not any(name.startswith("boto") for name in names), file.name


def test_fingerprint_follows_facts_not_measurements() -> None:
    first = unattached(volume())[0].findings[0]
    older = first.model_copy(update={"measurements": {"age_days": "500"}})
    changed = first.model_copy(update={"facts": {**first.facts, "state": "in-use"}})
    assert older.fingerprint == first.fingerprint
    assert changed.fingerprint != first.fingerprint
