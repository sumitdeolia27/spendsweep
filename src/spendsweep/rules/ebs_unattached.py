"""EBS-001: a disk that no server uses."""

from datetime import datetime, timedelta

from spendsweep.config import Thresholds
from spendsweep.inventory import Inventory
from spendsweep.prices import PriceBook
from spendsweep.rules.base import Finding, Fix, RuleResult


class UnattachedDisk:
    id = "EBS-001"

    def run(self, inv: Inventory, cfg: Thresholds, prices: PriceBook, now: datetime) -> RuleResult:
        limit = timedelta(days=cfg.unattached_days)
        # CloudWatch refuses a window of zero length, so look back at least an hour.
        window = max(limit, timedelta(hours=1))
        volumes = [v for v in inv.volumes() if not v.ignored]
        findings = []
        for v in volumes:
            if v.state != "available" or now - v.created_at < limit:
                continue
            # AWS does not say when a disk was detached. Recent metrics mean recent use.
            if inv.volume_was_attached(v.id, now - window, now):
                continue
            findings.append(
                Finding(
                    rule_id=self.id,
                    region=v.region,
                    resource_id=v.id,
                    title="Unattached disk",
                    facts={
                        "state": v.state,
                        "type": v.type,
                        "size_gb": v.size_gb,
                        "iops": v.iops,
                        "throughput": v.throughput,
                        "created_at": v.created_at.isoformat(),
                    },
                    measurements={"age_days": str((now - v.created_at).days)},
                    savings={
                        v.id: prices.disk_month(v.region, v.type, v.size_gb, v.iops, v.throughput)
                    },
                    fix=Fix.DELETE_VOLUME,
                )
            )
        return RuleResult(examined=len(volumes), findings=findings)
