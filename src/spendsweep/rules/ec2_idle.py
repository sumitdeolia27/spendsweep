"""EC2-002: a running server that does nothing."""

from datetime import datetime, timedelta

from spendsweep.config import Thresholds
from spendsweep.inventory import Instance, Inventory, enough_points, metric_window
from spendsweep.prices import PriceBook
from spendsweep.rules.base import Finding, Fix, RuleResult


def can_be_stopped(server: Instance, inv: Inventory) -> bool:
    return (
        "aws:autoscaling:groupName" not in server.tags  # the group would replace it
        and not server.spot
        and server.ebs_root
        # A stop wipes instance-store disks for good. Unknown counts as "has one".
        and inv.has_instance_store(server.type) is False
    )


class IdleServer:
    id = "EC2-002"

    def run(self, inv: Inventory, cfg: Thresholds, prices: PriceBook, now: datetime) -> RuleResult:
        start, end = metric_window(now, cfg.idle_hours)
        days = (end - start) / timedelta(days=1)
        servers = [i for i in inv.instances() if not i.ignored]
        findings = []
        unknown = {}
        for i in servers:
            if i.state != "running":
                continue
            usage = inv.instance_usage(i.id, start, end)
            if not enough_points(min(usage.cpu_points, usage.network_points), start, end):
                unknown[i.id] = "not enough data"
                continue
            mb_per_day = usage.network_bytes / 1_000_000 / days
            if usage.cpu_peak >= cfg.idle_cpu_percent or mb_per_day >= cfg.idle_network_mb_per_day:
                continue
            # The price list entry is for ordinary Linux servers only.
            ordinary = i.linux and i.shared_tenancy and not i.spot
            findings.append(
                Finding(
                    rule_id=self.id,
                    region=i.region,
                    resource_id=i.id,
                    title=f"Idle server (peak CPU {usage.cpu_peak:.1f}%)",
                    facts={
                        "state": i.state,
                        "type": i.type,
                        "launched_at": i.launched_at.isoformat(),
                    },
                    measurements={
                        "peak_cpu_percent": f"{usage.cpu_peak:.1f}",
                        "network_mb_per_day": f"{mb_per_day:.1f}",
                    },
                    # Compute only: its disks and addresses keep billing after a stop.
                    savings={
                        i.id: prices.hourly_month(i.region, f"ec2:{i.type}:hour")
                        if ordinary
                        else None
                    },
                    fix=Fix.STOP_INSTANCE if can_be_stopped(i, inv) else None,
                )
            )
        return RuleResult(examined=len(servers), findings=findings, unknown=unknown)
