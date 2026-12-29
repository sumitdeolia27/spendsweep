"""NET-003: a load balancer with nothing behind it."""

from datetime import datetime, timedelta

from spendsweep.config import Thresholds
from spendsweep.inventory import Inventory
from spendsweep.prices import PriceBook
from spendsweep.rules.base import Finding, RuleResult


class EmptyLoadBalancer:
    id = "NET-003"

    def run(self, inv: Inventory, cfg: Thresholds, prices: PriceBook, now: datetime) -> RuleResult:
        balancers = [b for b in inv.load_balancers() if not b.ignored]
        findings = []
        for b in balancers:
            if (
                now - b.created_at < timedelta(days=cfg.lb_days)
                or inv.has_targets(b)
                or inv.answers_by_itself(b)  # a redirect needs no targets
            ):
                continue
            findings.append(
                Finding(
                    rule_id=self.id,
                    region=b.region,
                    resource_id=b.id,
                    title="Load balancer with nothing behind it",
                    facts={
                        "arn": b.arn,
                        "type": b.type,
                        "created_at": b.created_at.isoformat(),
                    },
                    savings={
                        b.id: prices.hourly_month(b.region, "alb:hour")
                        if b.type == "application"
                        else None
                    },
                )
            )
        return RuleResult(examined=len(balancers), findings=findings)
