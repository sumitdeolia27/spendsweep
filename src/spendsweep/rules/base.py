"""What a check receives and what it returns."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from spendsweep.config import Thresholds
from spendsweep.inventory import Inventory
from spendsweep.prices import PriceBook


class Fix(StrEnum):
    DELETE_VOLUME = "delete_volume"
    TO_GP3 = "to_gp3"
    RELEASE_EIP = "release_eip"
    STOP_INSTANCE = "stop_instance"


class Finding(BaseModel):
    model_config = ConfigDict(frozen=True)

    rule_id: str
    region: str
    resource_id: str
    title: str
    facts: Mapping[str, str | int | bool | None]  # stable; must still be true when a fix runs
    measurements: Mapping[str, str] = {}  # shown to people; may change between scans
    savings: Mapping[str, Decimal | None]  # billable unit -> USD per month; None = unknown
    basis: Literal["exact", "upper_bound"] = "exact"
    confidence: Literal["high", "medium", "low"] = "high"
    fix: Fix | None = None  # None = report only

    @property
    def monthly_usd(self) -> Decimal | None:
        if any(v is None for v in self.savings.values()):
            return None
        return sum((v for v in self.savings.values() if v is not None), Decimal(0))

    @property
    def fingerprint(self) -> str:
        raw = json.dumps(
            [self.rule_id, self.region, self.resource_id, dict(self.facts)], sort_keys=True
        )
        return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class RuleResult:
    examined: int  # how many resources it looked at
    findings: Sequence[Finding]
    unknown: Mapping[str, str] = field(default_factory=dict)  # resource ID -> why not judged


class Rule(Protocol):
    @property
    def id(self) -> str: ...

    def run(
        self, inv: Inventory, cfg: Thresholds, prices: PriceBook, now: datetime
    ) -> RuleResult: ...
