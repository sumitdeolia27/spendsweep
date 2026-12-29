"""NET-001: an Elastic IP that points to nothing."""

from datetime import datetime

from spendsweep.config import Thresholds
from spendsweep.inventory import Inventory
from spendsweep.prices import PriceBook
from spendsweep.rules.base import Finding, Fix, RuleResult


class UnusedAddress:
    id = "NET-001"

    def run(self, inv: Inventory, cfg: Thresholds, prices: PriceBook, now: datetime) -> RuleResult:
        addresses = [a for a in inv.addresses() if not a.ignored]
        return RuleResult(
            examined=len(addresses),
            findings=[
                Finding(
                    rule_id=self.id,
                    region=a.region,
                    resource_id=a.id,
                    title="Elastic IP not in use",
                    facts={"public_ip": a.public_ip, "in_use": False},
                    savings={a.id: prices.hourly_month(a.region, "ipv4:hour")},
                    fix=Fix.RELEASE_EIP,
                )
                for a in addresses
                if a.association_id is None
            ],
        )
