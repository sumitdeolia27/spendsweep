"""Read-only AWS calls into plain records. Each list is loaded once, on first use."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from botocore.exceptions import BotoCoreError, ClientError

# EBS sends these only while a disk is attached.
_ATTACHED_ONLY_METRICS = ("VolumeReadOps", "VolumeWriteOps", "VolumeIdleTime")

_DENIED = {"UnauthorizedOperation", "AccessDenied", "AccessDeniedException"}


class InventoryError(Exception):
    """AWS did not give an answer, so every check that needs it has failed."""


@dataclass(frozen=True)
class Volume:
    id: str
    region: str
    state: str
    type: str
    size_gb: int
    created_at: datetime
    iops: int | None = None
    throughput: int | None = None
    tags: Mapping[str, str] = field(default_factory=dict)

    @property
    def ignored(self) -> bool:
        return self.tags.get("spendsweep-ignore") == "true"


class Inventory(Protocol):
    """What the checks see. Tests pass a fake one."""

    def volumes(self) -> Sequence[Volume]: ...

    def volume_was_attached(self, volume_id: str, start: datetime, end: datetime) -> bool: ...


def metric_period(window: timedelta) -> int:
    """Seconds per point, so that one call stays under CloudWatch's 1,440 points."""
    return 300 if window <= timedelta(hours=72) else 3600


class AwsInventory:
    def __init__(self, client: Callable[[str], Any], region: str) -> None:
        self._client = client
        self._region = region
        self._volumes: Sequence[Volume] | InventoryError | None = None

    def volumes(self) -> Sequence[Volume]:
        if self._volumes is None:
            try:
                self._volumes = self._load_volumes()
            except InventoryError as error:
                self._volumes = error  # do not ask again for the next check
        if isinstance(self._volumes, InventoryError):
            raise self._volumes
        return self._volumes

    def volume_was_attached(self, volume_id: str, start: datetime, end: datetime) -> bool:
        def ask() -> bool:
            cloudwatch = self._client("cloudwatch")
            return any(
                cloudwatch.get_metric_statistics(
                    Namespace="AWS/EBS",
                    MetricName=metric,
                    Dimensions=[{"Name": "VolumeId", "Value": volume_id}],
                    StartTime=start,
                    EndTime=end,
                    Period=metric_period(end - start),
                    Statistics=["Sum"],
                )["Datapoints"]
                for metric in _ATTACHED_ONLY_METRICS
            )

        return _call("GetMetricStatistics", ask)

    def _load_volumes(self) -> Sequence[Volume]:
        def ask() -> Sequence[Volume]:
            pages = self._client("ec2").get_paginator("describe_volumes").paginate()
            return tuple(self._volume(raw) for page in pages for raw in page["Volumes"])

        return _call("DescribeVolumes", ask)

    def _volume(self, raw: Mapping[str, Any]) -> Volume:
        return Volume(
            id=raw["VolumeId"],
            region=self._region,
            state=raw["State"],
            type=raw["VolumeType"],
            size_gb=raw["Size"],
            created_at=raw["CreateTime"],
            iops=raw.get("Iops"),
            throughput=raw.get("Throughput"),
            tags={tag["Key"]: tag["Value"] for tag in raw.get("Tags", [])},
        )


def _call[T](name: str, ask: Callable[[], T]) -> T:
    try:
        return ask()
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code", "unknown error")
        reason = "permission denied" if code in _DENIED else code
        raise InventoryError(f"{name}: {reason}") from error
    except BotoCoreError as error:
        raise InventoryError(f"{name}: {error}") from error
