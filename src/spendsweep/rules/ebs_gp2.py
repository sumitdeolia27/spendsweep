"""EBS-002: a gp2 disk that would be cheaper as a gp3 disk of the same speed."""

from datetime import datetime

from spendsweep.config import Thresholds
from spendsweep.inventory import Inventory
from spendsweep.prices import PriceBook
from spendsweep.rules.base import Finding, Fix, RuleResult


def matching_gp3(size_gb: int) -> tuple[int, int]:
    """IOPS and MiB/s a gp3 disk needs to be as fast as a gp2 disk of this size."""
    iops = min(max(3 * size_gb, 3000), 16000)
    return iops, 125 if size_gb <= 170 else 250


class OldDiskType:
    id = "EBS-002"

    def run(self, inv: Inventory, cfg: Thresholds, prices: PriceBook, now: datetime) -> RuleResult:
        volumes = [v for v in inv.volumes() if not v.ignored]
        findings = []
        unknown = {}
        for v in volumes:
            if v.type != "gp2" or v.state not in ("available", "in-use"):
                continue
            iops, mibps = matching_gp3(v.size_gb)
            today = prices.disk_month(v.region, "gp2", v.size_gb, None, None)
            as_gp3 = prices.disk_month(v.region, "gp3", v.size_gb, iops, mibps)
            if today is None or as_gp3 is None:
                # Whether this is a problem at all depends on the price.
                unknown[v.id] = f"no disk price for {v.region}"
                continue
            if as_gp3 >= today:
                continue
            findings.append(
                Finding(
                    rule_id=self.id,
                    region=v.region,
                    resource_id=v.id,
                    title="gp2 disk, cheaper as gp3",
                    facts={
                        "state": v.state,
                        "type": v.type,
                        "size_gb": v.size_gb,
                        "target_iops": iops,
                        "target_throughput": mibps,
                    },
                    savings={v.id: today - as_gp3},
                    fix=Fix.TO_GP3,
                )
            )
        return RuleResult(examined=len(volumes), findings=findings, unknown=unknown)
