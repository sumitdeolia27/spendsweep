"""Runs the checks, removes overlaps, adds up the savings and compares two scans."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from spendsweep.config import Thresholds
from spendsweep.inventory import Inventory, InventoryError
from spendsweep.prices import PriceBook
from spendsweep.rules.base import Finding, Rule

type ProblemKey = tuple[str, str, str]  # check, region, resource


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
class Change:
    """What is different since the scan before, over checks that ran in both."""

    since: datetime
    checks: int
    new: int
    gone: int
    usd: Decimal


@dataclass(frozen=True)
class Scan:
    account_id: str
    regions: Sequence[str]
    started_at: datetime
    checks: Sequence[CheckRun]
    findings: Sequence[Finding]
    price_source: str
    lab: bool
    id: str = ""
    notes: Sequence[str] = ()
    first_seen: Mapping[ProblemKey, datetime] = field(default_factory=dict)
    change: Change | None = None

    @property
    def failed(self) -> Sequence[CheckRun]:
        return [check for check in self.checks if check.error is not None]

    @property
    def status(self) -> str:
        if not self.failed:
            return "complete"
        return "failed" if len(self.failed) == len(self.checks) else "partial"

    @property
    def total(self) -> Total:
        return add_up(self.findings)


def problem_key(finding: Finding) -> ProblemKey:
    return finding.rule_id, finding.region, finding.resource_id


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


def compare(before: Scan, after: Scan) -> Change | None:
    """None when no check ran in both. A failed check must not look like a saving."""

    def ran(scan: Scan) -> set[tuple[str, str]]:
        return {(c.rule_id, c.region) for c in scan.checks if c.error is None}

    both = ran(before) & ran(after)
    if not both:
        return None
    not_judged = {
        (c.rule_id, c.region, resource)
        for scan in (before, after)
        for c in scan.checks
        for resource in c.unknown
    }

    def comparable(scan: Scan) -> dict[ProblemKey, Finding]:
        return {
            problem_key(f): f
            for f in scan.findings
            if (f.rule_id, f.region) in both and problem_key(f) not in not_judged
        }

    old, new = comparable(before), comparable(after)
    return Change(
        since=before.started_at,
        checks=len(both),
        new=len(new.keys() - old.keys()),
        gone=len(old.keys() - new.keys()),
        usd=add_up(new.values()).usd - add_up(old.values()).usd,
    )


def trend(scans: Sequence[Scan]) -> list[tuple[datetime, Total]]:
    """Waste over time, oldest first, up to the newest scan. `scans` starts with the newest.

    Only scans that can be compared with the newest one count: same thresholds, and every check
    that ran in the newest one ran there too. Other checks are left out of the sums, so a check
    that failed never looks like a saving.
    """
    if not scans:
        return []
    newest = scans[0]
    wanted = {(c.rule_id, c.region) for c in newest.checks if c.error is None}
    points = []
    for scan in reversed(scans):
        ran = {(c.rule_id, c.region) for c in scan.checks if c.error is None}
        if wanted and wanted <= ran and scan.lab == newest.lab:
            same = [f for f in scan.findings if (f.rule_id, f.region) in wanted]
            points.append((scan.started_at, add_up(same)))
    return points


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
    return checks, sort_findings(findings)


def sort_findings(findings: Iterable[Finding]) -> list[Finding]:
    """Most expensive first; unknown prices last."""

    def key(finding: Finding) -> tuple[bool, Decimal, str, str]:
        usd = finding.monthly_usd
        return usd is None, -(usd or Decimal(0)), finding.rule_id, finding.resource_id

    return sorted(findings, key=key)
