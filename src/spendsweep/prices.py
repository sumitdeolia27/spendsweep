"""On-demand list prices in USD, before tax, credits and discounts."""

import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from functools import cache
from importlib.resources import files
from typing import Any, Protocol

from spendsweep.inventory import InventoryError, call_aws

GP3_FREE_IOPS = 3000
GP3_FREE_MIBPS = 125
HOURS_PER_MONTH = 730
CACHE_DAYS = 7

# Collected 29 December 2026; sources are in SPEC.md section 11.
BUILT_IN: Mapping[str, Mapping[str, Decimal]] = {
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
KNOWN_KEYS = tuple(BUILT_IN["ap-south-1"])


@dataclass(frozen=True)
class PriceSource:
    name: str
    lookup: Callable[[str, str], Decimal | None]


class PriceBook:
    """Asks each source in order and remembers which ones gave an answer."""

    def __init__(self, sources: Sequence[PriceSource], notes: Sequence[str] = ()) -> None:
        self._sources = sources
        self._answers: dict[tuple[str, str], tuple[Decimal, str] | None] = {}
        self.notes = notes  # may still grow while prices are looked up

    @property
    def source(self) -> str:
        used = {answer[1] for answer in self._answers.values() if answer}
        names = [source.name for source in self._sources if source.name in used]
        return " and ".join(names) or "none needed"

    def find(self, region: str, key: str) -> tuple[Decimal, str] | None:
        """The price and the name of the source it came from."""
        if (region, key) not in self._answers:
            self._answers[region, key] = next(
                (
                    (price, source.name)
                    for source in self._sources
                    if (price := source.lookup(region, key)) is not None
                ),
                None,
            )
        return self._answers[region, key]

    def get(self, region: str, key: str) -> Decimal | None:
        """None means the price is unknown. It never means free."""
        answer = self.find(region, key)
        return answer[0] if answer else None

    def hourly_month(self, region: str, key: str) -> Decimal | None:
        """An hourly price, for one month."""
        price = self.get(region, key)
        return None if price is None else price * HOURS_PER_MONTH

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


@cache
def _servers() -> Mapping[str, Decimal]:
    """Linux servers in Mumbai, by key. SPEC.md section 13.1 says where they come from."""
    text = (files("spendsweep") / "server_prices.json").read_text(encoding="utf-8")
    prices = json.loads(text)["usd_per_hour"]
    return {f"ec2:{kind}:hour": Decimal(usd) for kind, usd in prices.items()}


def _built_in(region: str, key: str) -> Decimal | None:
    listed = BUILT_IN.get(region, {}).get(key)
    if listed is None and region == "ap-south-1" and key.startswith("ec2:"):
        return _servers().get(key)
    return listed


def built_in_prices() -> PriceBook:
    return PriceBook([PriceSource("built-in list, December 2026", _built_in)])


# The AWS Price List API


class PriceListError(Exception):
    """The price list gave an answer that cannot be trusted. Do not guess."""


@dataclass(frozen=True)
class _Product:
    service: str
    units: Mapping[str, int]  # unit in lower case -> divide the price by this
    filters: Mapping[str, str]
    usage: str | None = None  # usage type without its region prefix


_PER_GB = {"gb-mo": 1}
_PER_HOUR = {"hrs": 1, "hours": 1}
_PRODUCTS: Mapping[str, _Product] = {
    "ebs:gp2:gb": _Product(
        "AmazonEC2", _PER_GB, {"volumeApiName": "gp2", "productFamily": "Storage"}
    ),
    # volumeApiName=gp3 would also match disks that live in two zones, at twice the price.
    "ebs:gp3:gb": _Product("AmazonEC2", _PER_GB, {}, "EBS:VolumeUsage.gp3"),
    "ebs:gp3:iops": _Product("AmazonEC2", {"iops-mo": 1}, {}, "EBS:VolumeP-IOPS.gp3"),
    "ebs:gp3:mibps": _Product(
        # AWS prices this per GiBps, 1,024 times what we need.
        "AmazonEC2",
        {"gibps-mo": 1024, "mibps-mo": 1},
        {},
        "EBS:VolumeP-Throughput.gp3",
    ),
    "snapshot:gb": _Product("AmazonEC2", _PER_GB, {}, "EBS:SnapshotUsage"),
    "ipv4:hour": _Product("AmazonVPC", _PER_HOUR, {}, "PublicIPv4:IdleAddress"),
    "nat:hour": _Product("AmazonEC2", _PER_HOUR, {}, "NatGateway-Hours"),
    "alb:hour": _Product(
        "AWSELB",
        _PER_HOUR,
        {"productFamily": "Load Balancer-Application"},
        "LoadBalancerUsage",
    ),
}


def _product(key: str) -> _Product:
    if key.startswith("ec2:"):
        return _Product(
            "AmazonEC2",
            _PER_HOUR,
            {
                "instanceType": key.split(":")[1],
                "operatingSystem": "Linux",
                "tenancy": "Shared",
                "preInstalledSw": "NA",
                "capacitystatus": "Used",
            },
        )
    return _PRODUCTS[key]


def price_api_region(region: str) -> str:
    """The API answers in only three regions, for all of them."""
    if region.startswith("ap-"):
        return "ap-south-1"
    return "eu-central-1" if region.startswith("eu-") else "us-east-1"


def fetch_price(client: Any, region: str, key: str) -> Decimal:
    product = _product(key)
    filters = [
        {"Type": "TERM_MATCH", "Field": name, "Value": value}
        for name, value in {"regionCode": region, **product.filters}.items()
    ]
    if product.usage:
        filters.append({"Type": "CONTAINS", "Field": "usagetype", "Value": product.usage})

    pages = call_aws(
        "GetProducts",
        lambda: list(
            client.get_paginator("get_products").paginate(
                ServiceCode=product.service, Filters=filters
            )
        ),
    )
    return read_price(key, [json.loads(item) for page in pages for item in page["PriceList"]])


def read_price(key: str, answers: Iterable[Mapping[str, Any]]) -> Decimal:
    """The one price in the answers. Anything else than exactly one is an error."""
    product = _product(key)
    matching = [
        answer
        for answer in answers
        if product.usage is None
        or product.usage in _without_prefix(answer["product"]["attributes"]["usagetype"])
    ]
    if len(matching) != 1:
        raise PriceListError(f"{key}: expected 1 product, AWS returned {len(matching)}")

    dimensions = [
        dimension
        for term in matching[0].get("terms", {}).get("OnDemand", {}).values()
        for dimension in term["priceDimensions"].values()
    ]
    if len(dimensions) != 1:
        raise PriceListError(f"{key}: expected 1 price, AWS returned {len(dimensions)}")

    unit = dimensions[0]["unit"]
    divide_by = product.units.get(unit.lower())
    if divide_by is None:
        raise PriceListError(f"{key}: unexpected unit {unit!r}")
    usd = Decimal(dimensions[0]["pricePerUnit"].get("USD", "0"))
    if usd <= 0:
        raise PriceListError(f"{key}: no USD price")
    return usd / divide_by


def _without_prefix(usage: str) -> tuple[str, str]:
    """Both readings of a usage type: "APS3-NatGateway-Hours" and, in Virginia, no prefix."""
    return usage, usage.partition("-")[2]


class PriceCache(Protocol):
    def cached_price(self, region: str, key: str, newer_than: datetime) -> Decimal | None: ...
    def save_price(self, region: str, key: str, usd: Decimal, now: datetime) -> None: ...


def live_prices(client: Callable[[str], Any], cache: PriceCache, now: datetime) -> PriceBook:
    """Cache first, then AWS, then the built-in list. `client` takes the API's region."""
    notes: list[str] = []
    unreachable = False

    def from_cache(region: str, key: str) -> Decimal | None:
        return cache.cached_price(region, key, now - timedelta(days=CACHE_DAYS))

    def from_aws(region: str, key: str) -> Decimal | None:
        nonlocal unreachable
        if unreachable:
            return None
        try:
            usd = fetch_price(client(price_api_region(region)), region, key)
        except InventoryError as error:
            unreachable = True  # do not wait for the same failure on every price
            notes.append(f"AWS price list not used ({error}).")
            return None
        except PriceListError as error:
            notes.append(f"AWS price list answer not used ({error}).")
            return None
        cache.save_price(region, key, usd, now)
        return usd

    return PriceBook(
        [
            PriceSource("AWS price list (cached)", from_cache),
            PriceSource("AWS price list", from_aws),
            PriceSource("built-in list, December 2026", _built_in),
        ],
        notes,
    )
