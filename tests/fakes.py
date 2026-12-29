from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from spendsweep.inventory import (
    Address,
    Instance,
    InstanceUsage,
    LoadBalancer,
    NatGateway,
    NatTraffic,
    Snapshot,
    Volume,
)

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
    snaps: Sequence[Snapshot] = ()
    in_images: frozenset[str] = frozenset()
    servers: Sequence[Instance] = ()
    ips: Sequence[Address] = ()
    nats: Sequence[NatGateway] = ()
    balancers: Sequence[LoadBalancer] = ()
    instance_store: bool | None = False
    usage: InstanceUsage = InstanceUsage(0, 0, 0, 0)  # noqa: RUF009 - frozen
    traffic: NatTraffic = NatTraffic(0, 0)  # noqa: RUF009 - frozen
    targets: bool = False
    redirects: bool = False

    def volumes(self) -> Sequence[Volume]:
        return self.disks

    def snapshots(self) -> Sequence[Snapshot]:
        return self.snaps

    def image_snapshot_ids(self) -> frozenset[str]:
        return self.in_images

    def instances(self) -> Sequence[Instance]:
        return self.servers

    def addresses(self) -> Sequence[Address]:
        return self.ips

    def nat_gateways(self) -> Sequence[NatGateway]:
        return self.nats

    def load_balancers(self) -> Sequence[LoadBalancer]:
        return self.balancers

    def has_instance_store(self, instance_type: str) -> bool | None:
        return self.instance_store

    def has_targets(self, balancer: LoadBalancer) -> bool:
        return self.targets

    def answers_by_itself(self, balancer: LoadBalancer) -> bool:
        return self.redirects

    def volume_was_attached(self, volume_id: str, start: datetime, end: datetime) -> bool:
        self.windows.append(end - start)
        seen = self.last_metric.get(volume_id)
        return seen is not None and start <= seen < end

    def instance_usage(self, instance_id: str, start: datetime, end: datetime) -> InstanceUsage:
        return self.usage

    def nat_traffic(self, nat_id: str, start: datetime, end: datetime) -> NatTraffic:
        return self.traffic
