from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from spendsweep.inventory import Volume

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
REGION = "ap-south-1"


def volume(
    size_gb: int = 100,
    kind: str = "gp3",
    *,
    state: str = "available",
    age: timedelta = timedelta(days=100),
    iops: int | None = None,
    throughput: int | None = None,
    region: str = REGION,
    tags: dict[str, str] | None = None,
    volume_id: str = "vol-1",
) -> Volume:
    return Volume(
        id=volume_id,
        region=region,
        state=state,
        type=kind,
        size_gb=size_gb,
        created_at=NOW - age,
        iops=iops,
        throughput=throughput,
        tags=tags or {},
    )


@dataclass
class FakeInventory:
    disks: Sequence[Volume] = ()
    last_metric: dict[str, datetime] = field(default_factory=dict)
    windows: list[timedelta] = field(default_factory=list)

    def volumes(self) -> Sequence[Volume]:
        return self.disks

    def volume_was_attached(self, volume_id: str, start: datetime, end: datetime) -> bool:
        self.windows.append(end - start)
        seen = self.last_metric.get(volume_id)
        return seen is not None and start <= seen < end
