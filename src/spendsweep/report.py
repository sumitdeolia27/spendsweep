"""A scan as a table for people and as JSON for programs."""

import json
import re
from dataclasses import replace
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from spendsweep.engine import Change, Scan, problem_key
from spendsweep.rules.base import Finding, Fix

FIX_LABELS = {
    Fix.DELETE_VOLUME: "back up, delete",
    Fix.TO_GP3: "change type",
    Fix.RELEASE_EIP: "release",
    Fix.STOP_INSTANCE: "stop",
}


def money(usd: Decimal) -> str:
    """The only place where money is rounded."""
    return f"{usd.quantize(Decimal('0.01'), ROUND_HALF_UP):,}"


def short_id(resource_id: str) -> str:
    """Shorten AWS's own IDs. Names that people chose stay whole."""
    found = re.fullmatch(r"([a-z]+-)([0-9a-f]{4})[0-9a-f]{3,}([0-9a-f]{4})", resource_id)
    return f"{found[1]}{found[2]}…{found[3]}" if found else resource_id


def _day(when: datetime) -> str:
    return f"{when.astimezone():%d %b %Y}"


def _change_line(change: Change) -> str:
    if change.usd == 0:
        money_text = "same cost"
    else:
        money_text = f"${money(abs(change.usd))} a month {'more' if change.usd > 0 else 'less'}"
    return (
        f"Since {change.since.astimezone():%d %b %Y %H:%M}: {change.new} new, "
        f"{change.gone} gone, {money_text} ({change.checks} checks compared)."
    )


def amount(finding: Finding) -> str:
    if finding.monthly_usd is None:
        return "unknown"
    prefix = "up to " if finding.basis == "upper_bound" else ""
    return prefix + money(finding.monthly_usd)


def without_ids(text: str) -> str:
    """For text from AWS that others can read: no ARNs, account numbers or resource IDs."""
    return re.sub(r"arn:\S+|\b\d{12}\b|\b[a-z]+-[0-9a-f]{8,}\b", "(hidden)", text)


def redact(scan: Scan) -> Scan:
    """The same scan without account and resource IDs. Totals and counts stay the same."""
    labels: dict[str, str] = {}

    def label(resource: str) -> str:
        return labels.setdefault(resource, f"hidden-{len(labels) + 1}")

    findings = [
        f.model_copy(
            update={
                "resource_id": label(f.resource_id),
                # Both can hold addresses, ARNs and the IDs of other resources.
                "facts": {},
                "measurements": {},
                "savings": {label(unit): usd for unit, usd in f.savings.items()},
            }
        )
        for f in scan.findings
    ]
    return replace(
        scan,
        account_id="",
        findings=findings,
        checks=[
            replace(
                c,
                unknown={label(resource): why for resource, why in c.unknown.items()},
                error=None if c.error is None else without_ids(c.error),
            )
            for c in scan.checks
        ],
        notes=[without_ids(note) for note in scan.notes],
        first_seen={
            (rule, region, label(resource)): seen
            for (rule, region, resource), seen in scan.first_seen.items()
        },
    )


def summary(scan: Scan) -> str:
    total = scan.total
    count = len(scan.findings)
    ran = len(scan.checks) - len(scan.failed)
    return (
        f"{count} problem{'' if count == 1 else 's'}, "
        f"{'up to ' if total.upper_bound else ''}${money(total.usd)} a month. "
        f"{ran} of {len(scan.checks)} checks ran."
    )


def as_table(scan: Scan) -> str:
    when = f"{scan.started_at.astimezone():%d %b %Y %H:%M}"
    lines = [
        f"SpendSweep   account ••••{scan.account_id[-4:]}   {', '.join(scan.regions)}   {when}",
        "",
    ]
    if scan.findings:
        row = "{:<8}  {:<18}  {:<37}  {:>12}   {}"
        lines.append(row.format("CHECK", "RESOURCE", "PROBLEM", "USD/MONTH", "FIX"))
        lines.extend(
            row.format(
                f.rule_id,
                short_id(f.resource_id),
                f.title + (" (low confidence)" if f.confidence == "low" else ""),
                amount(f),
                FIX_LABELS[f.fix] if f.fix else "report only",
            )
            for f in scan.findings
        )
        lines.append("")

    lines.append(f"{summary(scan)} Prices: {scan.price_source}.")
    if scan.total.unpriced:
        lines.append(f"{scan.total.unpriced} with an unknown price, not in the total.")
    if scan.lab:
        lines.append("Using lab thresholds: ages and waiting times are shortened.")
    if scan.change:
        lines.append(_change_line(scan.change))
    for f in scan.findings:
        seen = scan.first_seen.get(problem_key(f))
        # AWS does not say how long an address has been unused, so say what we know.
        if f.rule_id == "NET-001" and seen and seen < scan.started_at:
            lines.append(f"{short_id(f.resource_id)} was first seen unused on {_day(seen)}.")
    lines.extend(scan.notes)
    lines.extend(f"FAILED {c.rule_id} in {c.region}: {c.error}" for c in scan.failed)
    unknown = [
        f"{short_id(resource)} ({why})" for c in scan.checks for resource, why in c.unknown.items()
    ]
    if unknown:
        noun = "resource" if len(unknown) == 1 else "resources"
        lines.append(f"{len(unknown)} {noun} could not be judged: {', '.join(unknown)}.")
    return "\n".join(lines) + "\n"


def as_json(scan: Scan) -> str:
    total = scan.total
    change = scan.change
    document = {
        "scan_id": scan.id,
        "account_id": scan.account_id,
        "regions": list(scan.regions),
        "started_at": scan.started_at.isoformat(),
        "status": scan.status,
        "lab_thresholds": scan.lab,
        "price_source": scan.price_source,
        "notes": list(scan.notes),
        "total": {
            "monthly_usd": str(total.usd),
            "upper_bound": total.upper_bound,
            "unpriced": total.unpriced,
        },
        "change": None
        if change is None
        else {
            "since": change.since.isoformat(),
            "checks_compared": change.checks,
            "new": change.new,
            "gone": change.gone,
            "monthly_usd": str(change.usd),
        },
        "checks": [
            {
                "rule_id": c.rule_id,
                "region": c.region,
                "status": "failed" if c.error is not None else "ok",
                "examined": c.examined,
                "unknown": dict(c.unknown),
                "error": c.error,
            }
            for c in scan.checks
        ],
        "findings": [
            {
                **f.model_dump(mode="json"),
                "monthly_usd": None if f.monthly_usd is None else str(f.monthly_usd),
                "fingerprint": f.fingerprint,
                "first_seen_at": seen.isoformat()
                if (seen := scan.first_seen.get(problem_key(f)))
                else None,
            }
            for f in scan.findings
        ],
    }
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"
