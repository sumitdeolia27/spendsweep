"""A scan as a table for people and as JSON for programs."""

import json
from decimal import ROUND_HALF_UP, Decimal

from spendsweep.engine import Scan
from spendsweep.rules.base import Finding, Fix

_FIX_LABELS = {
    Fix.DELETE_VOLUME: "back up, delete",
    Fix.TO_GP3: "change type",
    Fix.RELEASE_EIP: "release",
    Fix.STOP_INSTANCE: "stop",
}


def money(usd: Decimal) -> str:
    """The only place where money is rounded."""
    return f"{usd.quantize(Decimal('0.01'), ROUND_HALF_UP):,}"


def short_id(resource_id: str) -> str:
    kind, dash, rest = resource_id.partition("-")
    return f"{kind}{dash}{rest[:4]}…{rest[-4:]}" if len(rest) > 10 else resource_id


def _amount(finding: Finding) -> str:
    if finding.monthly_usd is None:
        return "unknown"
    prefix = "up to " if finding.basis == "upper_bound" else ""
    return prefix + money(finding.monthly_usd)


def as_table(scan: Scan) -> str:
    when = f"{scan.started_at:%d %b %Y %H:%M}"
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
                _amount(f),
                _FIX_LABELS[f.fix] if f.fix else "report only",
            )
            for f in scan.findings
        )
        lines.append("")

    total = scan.total
    count = len(scan.findings)
    ran = len(scan.checks) - len(scan.failed)
    lines.append(
        f"{count} problem{'' if count == 1 else 's'}, "
        f"{'up to ' if total.upper_bound else ''}${money(total.usd)} a month. "
        f"{ran} of {len(scan.checks)} checks ran. Prices: {scan.price_source}."
    )
    if total.unpriced:
        lines.append(f"{total.unpriced} with an unknown price, not in the total.")
    if scan.lab:
        lines.append("Using lab thresholds: ages and waiting times are shortened.")
    lines.extend(f"FAILED {c.rule_id} in {c.region}: {c.error}" for c in scan.failed)
    lines.extend(
        f"Could not be judged by {c.rule_id}: {short_id(resource)} ({why})"
        for c in scan.checks
        for resource, why in c.unknown.items()
    )
    return "\n".join(lines) + "\n"


def as_json(scan: Scan) -> str:
    total = scan.total
    document = {
        "account_id": scan.account_id,
        "regions": list(scan.regions),
        "started_at": scan.started_at.isoformat(),
        "status": "partial" if scan.failed else "complete",
        "lab_thresholds": scan.lab,
        "price_source": scan.price_source,
        "total": {
            "monthly_usd": str(total.usd),
            "upper_bound": total.upper_bound,
            "unpriced": total.unpriced,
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
            }
            for f in scan.findings
        ],
    }
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"
