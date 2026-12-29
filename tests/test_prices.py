"""The samples follow the format AWS documents. No real answer has been recorded yet."""

import json
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from botocore.exceptions import EndpointConnectionError

from spendsweep.prices import (
    BUILT_IN,
    PriceListError,
    fetch_price,
    live_prices,
    price_api_region,
    read_price,
)
from tests.fakes import NOW, REGION


def product(usage: str, unit: str, usd: str) -> dict[str, Any]:
    price = {"unit": unit, "pricePerUnit": {"USD": usd}}
    return {
        "product": {"attributes": {"usagetype": usage}},
        "terms": {"OnDemand": {"A.B": {"priceDimensions": {"A.B.C": price}}}},
    }


NAT = product("APS3-NatGateway-Hours", "Hrs", "0.0560000000")


class FakePricing:
    def __init__(self, answers: list[dict[str, Any]], error: Exception | None = None) -> None:
        self.answers = answers
        self.error = error
        self.asked: list[dict[str, Any]] = []

    def get_paginator(self, name: str) -> "FakePricing":
        assert name == "get_products"
        return self

    def paginate(self, **query: Any) -> list[dict[str, Any]]:
        self.asked.append(query)
        if self.error:
            raise self.error
        return [{"PriceList": [json.dumps(answer)]} for answer in self.answers]


class FakeCache(dict[tuple[str, str], Decimal]):
    def cached_price(self, region: str, key: str, newer_than: datetime) -> Decimal | None:
        return self.get((region, key))

    def save_price(self, region: str, key: str, usd: Decimal, now: datetime) -> None:
        self[region, key] = usd


def test_throughput_is_divided_by_1024() -> None:
    answer = product("APS3-EBS:VolumeP-Throughput.gp3", "GiBps-mo", "46.6944")
    assert read_price("ebs:gp3:mibps", [answer]) == BUILT_IN[REGION]["ebs:gp3:mibps"]


def test_regional_nat_gateway_is_a_different_product() -> None:
    regional = product("APS3-RegionalNatGateway-Hours", "Hrs", "0.9")
    assert read_price("nat:hour", [regional, NAT]) == Decimal("0.056")
    virginia = product("NatGateway-Hours", "Hrs", "0.045")
    assert read_price("nat:hour", [virginia]) == Decimal("0.045")


def test_gp3_in_two_zones_is_a_different_product() -> None:
    normal = product("APS3-EBS:VolumeUsage.gp3", "GB-Mo", "0.0912")
    two_zones = product("APS3-EBS:VolumeUsage.MULTI_AZ_1.gp3", "GB-Mo", "0.1824")
    assert read_price("ebs:gp3:gb", [two_zones, normal]) == BUILT_IN[REGION]["ebs:gp3:gb"]


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        ([], "AWS returned 0"),
        ([NAT, NAT], "AWS returned 2"),
        ([product("APS3-NatGateway-Hours", "Quantity", "1")], "unexpected unit"),
        ([product("APS3-NatGateway-Hours", "Hrs", "0")], "no USD price"),
    ],
)
def test_unclear_answers_are_errors(answers: list[dict[str, Any]], message: str) -> None:
    with pytest.raises(PriceListError, match=message):
        read_price("nat:hour", answers)


def test_query_names_the_region_and_server_type() -> None:
    client = FakePricing([product("APS3-BoxUsage:t3.small", "Hrs", "0.0224")])
    assert fetch_price(client, REGION, "ec2:t3.small:hour") == Decimal("0.0224")
    (query,) = client.asked
    fields = {f["Field"]: f["Value"] for f in query["Filters"]}
    assert query["ServiceCode"] == "AmazonEC2"
    assert fields["regionCode"] == REGION
    assert fields["instanceType"] == "t3.small"


def test_aws_then_cache() -> None:
    client, cache = FakePricing([NAT]), FakeCache()
    for source in ("AWS price list", "AWS price list (cached)"):
        prices = live_prices(lambda _region: client, cache, NOW)
        assert prices.get(REGION, "nat:hour") == Decimal("0.056")
        assert prices.source == source
    assert len(client.asked) == 1


def test_unreachable_price_list_is_asked_once_and_reported() -> None:
    client = FakePricing([], EndpointConnectionError(endpoint_url="https://pricing"))
    prices = live_prices(lambda _region: client, FakeCache(), NOW)
    assert prices.get(REGION, "nat:hour") == Decimal("0.056")
    assert prices.get(REGION, "ipv4:hour") == Decimal("0.005")
    assert prices.source == "built-in list, December 2026"
    assert (len(client.asked), len(prices.notes)) == (1, 1)


def test_unclear_answer_falls_back_with_a_note() -> None:
    prices = live_prices(lambda _region: FakePricing([]), FakeCache(), NOW)
    assert prices.get(REGION, "nat:hour") == Decimal("0.056")
    assert prices.get(REGION, "ec2:m7i.large:hour") is None
    assert len(prices.notes) == 2


def test_api_region() -> None:
    regions = ("ap-south-1", "ap-northeast-1", "eu-west-1", "us-west-2")
    assert [price_api_region(r) for r in regions] == [
        "ap-south-1",
        "ap-south-1",
        "eu-central-1",
        "us-east-1",
    ]
