"""EC2-001: a stopped server whose disks and addresses still cost money."""

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from spendsweep.config import Thresholds
from spendsweep.inventory import Inventory
from spendsweep.prices import PriceBook
from spendsweep.rules.base import Finding, RuleResult

# "User initiated (2026-12-01 10:00:00 GMT)". The mock writes UTC.
_STOPPED_AT = re.compile(r"\((\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (?:GMT|UTC)\)")


def stop_time(reason: str) -> datetime | None:
    found = _STOPPED_AT.search(reason)
    return datetime.fromisoformat(found[1]).replace(tzinfo=UTC) if found else None


class StoppedServer:
    id = "EC2-001"

    def run(self, inv: Inventory, cfg: Thresholds, prices: PriceBook, now: datetime) -> RuleResult:
        servers = [i for i in inv.instances() if not i.ignored]
        disks = {v.id: v for v in inv.volumes()}
        addresses = [a for a in inv.addresses() if not a.ignored]
        findings = []
        for i in servers:
            if i.state != "stopped":
                continue
            stopped = stop_time(i.state_reason)
            if stopped is not None and now - stopped < timedelta(days=cfg.stopped_days):
                continue
            savings: dict[str, Decimal | None] = {}
            for volume_id in i.volume_ids:
                v = disks.get(volume_id)
                if v is None:
                    savings[volume_id] = None
                elif not v.ignored:
                    savings[volume_id] = prices.disk_month(
                        v.region, v.type, v.size_gb, v.iops, v.throughput
                    )
            for a in addresses:
                if a.instance_id == i.id:
                    savings[a.id] = prices.hourly_month(a.region, "ipv4:hour")
            if not savings:
                continue
            findings.append(
                Finding(
                    rule_id=self.id,
                    region=i.region,
                    resource_id=i.id,
                    title="Stopped server still paying for disks",
                    facts={
                        "state": i.state,
                        "type": i.type,
                        "stopped_at": stopped.isoformat() if stopped else None,
                        "pays_for": ", ".join(sorted(savings)),
                    },
                    measurements={
                        "stopped_days": str((now - stopped).days) if stopped else "unknown"
                    },
                    savings=savings,
                    confidence="high" if stopped else "low",
                )
            )
        return RuleResult(examined=len(servers), findings=findings)
