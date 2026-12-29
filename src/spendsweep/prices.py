"""On-demand list prices in USD, before tax, credits and discounts."""

from collections.abc import Mapping
from decimal import Decimal

GP3_FREE_IOPS = 3000
GP3_FREE_MIBPS = 125

# Collected 29 December 2026; sources are in SPEC.md section 11.
_BUILT_IN: Mapping[str, Mapping[str, Decimal]] = {
    "ap-south-1": {
        "ebs:gp2:gb": Decimal("0.114"),
        "ebs:gp3:gb": Decimal("0.0912"),
        "ebs:gp3:iops": Decimal("0.0057"),
        "ebs:gp3:mibps": Decimal("0.0456"),
        "snapshot:gb": Decimal("0.05"),
        "ec2:t3.micro:hour": Decimal("0.0112"),
        "ipv4:hour": Decimal("0.005"),
        "nat:hour": Decimal("0.056"),
        "alb:hour": Decimal("0.0239"),
    }
}


class PriceBook:
    def __init__(self, prices: Mapping[str, Mapping[str, Decimal]], source: str) -> None:
        self._prices = prices
        self.source = source

    def get(self, region: str, key: str) -> Decimal | None:
        """None means the price is unknown. It never means free."""
        return self._prices.get(region, {}).get(key)

    def disk_month(
        self, region: str, kind: str, size_gb: int, iops: int | None, mibps: int | None
    ) -> Decimal | None:
        """What a disk costs per month, or None if any part of the price is unknown."""
        if kind not in ("gp2", "gp3"):
            return None  # other types bill differently; gp3a does not even bill by size
        per_gb = self.get(region, f"ebs:{kind}:gb")
        if per_gb is None:
            return None
        cost = size_gb * per_gb
        if kind == "gp3":
            extras = (
                ("ebs:gp3:iops", (iops or 0) - GP3_FREE_IOPS),
                ("ebs:gp3:mibps", (mibps or 0) - GP3_FREE_MIBPS),
            )
            for key, extra in extras:
                if extra > 0:
                    price = self.get(region, key)
                    if price is None:
                        return None
                    cost += extra * price
        return cost


def built_in_prices() -> PriceBook:
    return PriceBook(_BUILT_IN, "built-in list, December 2026")
