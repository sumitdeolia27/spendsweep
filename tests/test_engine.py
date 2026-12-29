import json
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from random import Random
from typing import Literal

from hypothesis import given
from hypothesis import strategies as st

from spendsweep.config import Thresholds
from spendsweep.engine import Scan, add_up, run_checks
from spendsweep.inventory import InventoryError, Volume
from spendsweep.prices import built_in_prices
from spendsweep.report import as_json, as_table, money
from spendsweep.rules import ALL_RULES
from spendsweep.rules.base import Finding
from tests.fakes import NOW, REGION, FakeInventory, volume


def finding(
    savings: dict[str, Decimal | None],
    *,
    confidence: Literal["high", "medium", "low"] = "high",
    basis: Literal["exact", "upper_bound"] = "exact",
) -> Finding:
    return Finding(
        rule_id="TEST-001",
        region=REGION,
        resource_id="vol-1",
        title="Test",
        facts={},
        savings=savings,
        confidence=confidence,
        basis=basis,
    )


def test_a_disk_claimed_twice_counts_once() -> None:
    stopped_server = finding({"vol-gp3": Decimal("0.7296"), "vol-gp2": Decimal("1.14")})
    old_type = finding({"vol-gp2": Decimal("0.228")})
    assert money(add_up([stopped_server, old_type]).usd) == "1.87"


def test_low_confidence_is_not_added() -> None:
    assert add_up([finding({"a": Decimal(5)}, confidence="low")]).usd == 0


def test_unknown_price_is_counted_and_not_added() -> None:
    total = add_up([finding({"a": None}), finding({"b": Decimal(1)})])
    assert (total.usd, total.unpriced) == (Decimal(1), 1)


def test_upper_bound_is_kept() -> None:
    assert add_up([finding({"a": Decimal(1)}, basis="upper_bound")]).upper_bound


amounts = st.none() | st.decimals(min_value=0, max_value=10_000, places=4)
random_findings = st.lists(
    st.builds(
        finding,
        st.dictionaries(st.sampled_from("abcd"), amounts, min_size=1),
        confidence=st.sampled_from(["high", "medium", "low"]),
        basis=st.sampled_from(["exact", "upper_bound"]),
    ),
    max_size=8,
)


@given(random_findings, st.randoms())
def test_order_does_not_matter(findings: list[Finding], random: Random) -> None:
    shuffled = findings.copy()
    random.shuffle(shuffled)
    assert add_up(shuffled) == add_up(findings)


@given(random_findings)
def test_total_is_never_above_the_plain_sum(findings: list[Finding]) -> None:
    plain = sum((usd or Decimal(0) for f in findings for usd in f.savings.values()), Decimal(0))
    assert add_up(findings).usd <= plain


@given(random_findings, random_findings)
def test_more_findings_never_lower_the_total(some: list[Finding], more: list[Finding]) -> None:
    assert add_up(some + more).usd >= add_up(some).usd


class Broken(FakeInventory):
    def volume_was_attached(self, volume_id: str, start: datetime, end: datetime) -> bool:
        raise InventoryError("GetMetricStatistics: permission denied")


def scan_of(inventory: FakeInventory) -> Scan:
    checks, findings = run_checks(
        ALL_RULES, {REGION: inventory}, Thresholds(), built_in_prices(), NOW
    )
    return Scan("123456789012", [REGION], NOW, checks, findings, "test list", lab=True)


def disks() -> Sequence[Volume]:
    return [
        volume(100, "gp3", volume_id="vol-0123456789abcdef0"),
        volume(10, "gp2", state="in-use"),
    ]


def test_failed_check_is_not_clean_and_others_still_run() -> None:
    scan = scan_of(Broken(disks()))
    table = as_table(scan)

    assert [c.rule_id for c in scan.failed] == ["EBS-001"]
    assert [f.rule_id for f in scan.findings] == ["EBS-002"]
    assert "7 of 8 checks ran" in table
    assert "FAILED EBS-001 in ap-south-1: GetMetricStatistics: permission denied" in table
    assert json.loads(as_json(scan))["status"] == "partial"


def test_table() -> None:
    table = as_table(scan_of(FakeInventory(disks())))

    assert "account ••••9012" in table
    assert "123456789012" not in table
    assert "vol-0123…def0" in table
    assert "2 problems, $9.35 a month. 8 of 8 checks ran. Prices: test list." in table
    assert "lab thresholds" in table


def test_json_keeps_exact_money_and_full_ids() -> None:
    document = json.loads(as_json(scan_of(FakeInventory(disks()))))

    assert document["status"] == "complete"
    assert Decimal(document["total"]["monthly_usd"]) == Decimal("9.348")
    assert document["findings"][0]["resource_id"] == "vol-0123456789abcdef0"
