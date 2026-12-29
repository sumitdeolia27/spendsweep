"""NET-002: a NAT gateway that carries no traffic."""

from datetime import datetime

from spendsweep.config import Thresholds
from spendsweep.inventory import Inventory, enough_points, metric_window
from spendsweep.prices import PriceBook
from spendsweep.rules.base import Finding, RuleResult


class IdleNatGateway:
    id = "NET-002"

    def run(self, inv: Inventory, cfg: Thresholds, prices: PriceBook, now: datetime) -> RuleResult:
        start, end = metric_window(now, cfg.nat_hours)
        gateways = [n for n in inv.nat_gateways() if not n.ignored]
        findings = []
        unknown = {}
        for n in gateways:
            if n.state != "available":
                continue
            traffic = inv.nat_traffic(n.id, start, end)
            if traffic.total > 0:
                continue
            # Here silence is not zero: only real zeros prove there was no traffic.
            if not enough_points(traffic.points, start, end):
                unknown[n.id] = "not enough data" if traffic.points else "no traffic data"
                continue
            findings.append(
                Finding(
                    rule_id=self.id,
                    region=n.region,
                    resource_id=n.id,
                    title="NAT gateway with no traffic",
                    facts={"state": n.state, "created_at": n.created_at.isoformat()},
                    measurements={"quiet_hours": str(cfg.nat_hours)},
                    # A regional gateway is billed per zone, at a price we do not have.
                    savings={
                        n.id: None if n.regional else prices.hourly_month(n.region, "nat:hour")
                    },
                )
            )
        return RuleResult(examined=len(gateways), findings=findings, unknown=unknown)
