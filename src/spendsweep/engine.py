"""Runs the checks, removes overlaps and adds up the savings."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from spendsweep.config import Thresholds
from spendsweep.inventory import Inventory, InventoryError
from spendsweep.prices import PriceBook
from spendsweep.rules.base import Finding, Rule


@dataclass(frozen=True)
class CheckRun:
    """Did this check actually run? A failed one never looks clean."""

    rule_id: str
    region: str
    examined: int | None = None
    unknown: Mapping[str, str] = field(default_factory=dict)
    error: str | None = None


@dataclass(frozen=True)
class Total:
    usd: Decimal
    upper_bound: bool  # part of it is only an upper limit
    unpriced: int  # findings with a price that is not known


@dataclass(frozen=True)
class Scan:
    account_id: str
    regions: Sequence[str]
    started_at: datetime
    checks: Sequence[CheckRun]
    findings: Sequence[Finding]
    price_source: str
    lab: bool

    @property
    def failed(self) -> Sequence[CheckRun]:
        return [check for check in self.checks if check.error is not None]

    @property
    def total(self) -> Total:
        return add_up(self.findings)


def add_up(findings: Iterable[Finding]) -> Total:
    """Count each billable unit once, at its largest saving. Leave out low confidence."""
    best: dict[tuple[str, str], tuple[Decimal, bool]] = {}
    unpriced = 0
    for finding in findings:
        if finding.monthly_usd is None:
            unpriced += 1
        if finding.confidence == "low":
            continue
        for unit, usd in finding.savings.items():
            if usd is None:
                continue
            key = (finding.region, unit)
            candidate = (usd, finding.basis == "upper_bound")
            best[key] = max(best.get(key, candidate), candidate)
    return Total(
        usd=sum((usd for usd, _ in best.values()), Decimal(0)),
        upper_bound=any(upper for _, upper in best.values()),
        unpriced=unpriced,
    )


def run_checks(
    rules: Iterable[Rule],
    inventories: Mapping[str, Inventory],
    cfg: Thresholds,
    prices: PriceBook,
    now: datetime,
) -> tuple[list[CheckRun], list[Finding]]:
    checks: list[CheckRun] = []
    findings: list[Finding] = []
    rules = tuple(rules)
    for region, inventory in inventories.items():
        for rule in rules:
            try:
                result = rule.run(inventory, cfg, prices, now)
            except InventoryError as error:
                checks.append(CheckRun(rule.id, region, error=str(error)))
                continue
            checks.append(CheckRun(rule.id, region, result.examined, result.unknown))
            findings.extend(result.findings)
    findings.sort(key=_most_expensive_first)
    return checks, findings


def _most_expensive_first(finding: Finding) -> tuple[bool, Decimal, str, str]:
    usd = finding.monthly_usd
    return usd is None, -(usd or Decimal(0)), finding.rule_id, finding.resource_id
