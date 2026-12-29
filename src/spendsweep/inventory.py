"""Read-only AWS calls into plain records. Each list is loaded once, on first use."""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from botocore.exceptions import BotoCoreError, ClientError

# EBS sends these only while a disk is attached.
_ATTACHED_ONLY_METRICS = ("VolumeReadOps", "VolumeWriteOps", "VolumeIdleTime")

_DENIED = {"UnauthorizedOperation", "AccessDenied", "AccessDeniedException"}


class InventoryError(Exception):
    """AWS did not give an answer, so every check that needs it has failed."""


@dataclass(frozen=True, kw_only=True)
class Resource:
    id: str
    region: str
    tags: Mapping[str, str] = field(default_factory=dict)

    @property
    def ignored(self) -> bool:
        return self.tags.get("spendsweep-ignore") == "true"


@dataclass(frozen=True, kw_only=True)
class Volume(Resource):
    state: str
    type: str
    size_gb: int
    created_at: datetime
    iops: int | None = None
    throughput: int | None = None


@dataclass(frozen=True, kw_only=True)
class Snapshot(Resource):
    state: str
    size_gb: int
    volume_id: str
    created_at: datetime
    copied: bool = False
    archived: bool = False


@dataclass(frozen=True, kw_only=True)
class Instance(Resource):
    state: str
    type: str
    launched_at: datetime
    state_reason: str = ""  # StateTransitionReason; holds the stop time as text
    volume_ids: Sequence[str] = ()
    linux: bool = True
    shared_tenancy: bool = True
    spot: bool = False
    ebs_root: bool = True


@dataclass(frozen=True, kw_only=True)
class Address(Resource):
    public_ip: str
    association_id: str | None = None
    instance_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class NatGateway(Resource):
    state: str
    created_at: datetime
    regional: bool = False


@dataclass(frozen=True, kw_only=True)
class LoadBalancer(Resource):
    arn: str
    type: str
    created_at: datetime


@dataclass(frozen=True)
class InstanceUsage:
    cpu_points: int
    cpu_peak: float
    network_points: int
    network_bytes: float


@dataclass(frozen=True)
class NatTraffic:
    points: int
    total: float  # connections and packets together; only "is it zero?" matters


class Inventory(Protocol):
    """What the checks see. Tests pass a fake one."""

    def volumes(self) -> Sequence[Volume]: ...
    def snapshots(self) -> Sequence[Snapshot]: ...
    def image_snapshot_ids(self) -> frozenset[str]: ...
    def instances(self) -> Sequence[Instance]: ...
    def addresses(self) -> Sequence[Address]: ...
    def nat_gateways(self) -> Sequence[NatGateway]: ...
    def load_balancers(self) -> Sequence[LoadBalancer]: ...
    def has_instance_store(self, instance_type: str) -> bool | None: ...
    def has_targets(self, balancer: LoadBalancer) -> bool: ...
    def answers_by_itself(self, balancer: LoadBalancer) -> bool: ...
    def volume_was_attached(self, volume_id: str, start: datetime, end: datetime) -> bool: ...
    def instance_usage(self, instance_id: str, start: datetime, end: datetime) -> InstanceUsage: ...
    def nat_traffic(self, nat_id: str, start: datetime, end: datetime) -> NatTraffic: ...


def metric_period(window: timedelta) -> int:
    """Seconds per point, so that one call stays under CloudWatch's 1,440 points."""
    return 300 if window <= timedelta(hours=72) else 3600


def metric_window(now: datetime, hours: int) -> tuple[datetime, datetime]:
    """The last `hours` hours of finished 5-minute points.

    The newest points reach CloudWatch some minutes late, so leave out the last ten minutes.
    """
    end = now - timedelta(minutes=10)
    end = end.replace(minute=end.minute - end.minute % 5, second=0, microsecond=0)
    return end - timedelta(hours=hours), end


def enough_points(points: int, start: datetime, end: datetime) -> bool:
    """At least 90% of the points a full window has. Fewer means unknown, not idle."""
    expected = (end - start).total_seconds() / metric_period(end - start)
    return points * 10 >= expected * 9


def call_aws[T](name: str, ask: Callable[[], T]) -> T:
    try:
        return ask()
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code", "unknown error")
        reason = "permission denied" if code in _DENIED else code
        raise InventoryError(f"{name}: {reason}") from error
    except BotoCoreError as error:
        raise InventoryError(f"{name}: {error}") from error


def _tags(raw: Iterable[Mapping[str, str]] | None) -> dict[str, str]:
    return {tag["Key"]: tag["Value"] for tag in raw or ()}


class AwsInventory:
    def __init__(self, client: Callable[[str], Any], region: str, only: str | None = None) -> None:
        """With `only`, volumes, instances and addresses hold just that one resource."""
        self._client = client
        self._only = only
        self._region = region
        self._loaded: dict[str, Any] = {}

    def _once[T](self, name: str, ask: Callable[[], T]) -> T:
        """Remember the answer, and also a refusal, so AWS is asked only once."""
        if name not in self._loaded:
            try:
                self._loaded[name] = call_aws(name, ask)
            except InventoryError as error:
                self._loaded[name] = error
        answer = self._loaded[name]
        if isinstance(answer, InventoryError):
            raise answer
        return answer  # type: ignore[no-any-return]

    def _pages(self, service: str, operation: str, key: str, **params: Any) -> list[Any]:
        pages = self._client(service).get_paginator(operation).paginate(**params)
        return [item for page in pages for item in page[key]]

    # Lists

    def volumes(self) -> Sequence[Volume]:
        return self._once(
            "DescribeVolumes",
            lambda: [
                Volume(
                    id=raw["VolumeId"],
                    region=self._region,
                    tags=_tags(raw.get("Tags")),
                    state=raw["State"],
                    type=raw["VolumeType"],
                    size_gb=raw["Size"],
                    created_at=raw["CreateTime"],
                    iops=raw.get("Iops"),
                    throughput=raw.get("Throughput"),
                )
                for raw in self._pages("ec2", "describe_volumes", "Volumes")
                if self._only in (None, raw["VolumeId"])
            ],
        )

    def snapshots(self) -> Sequence[Snapshot]:
        return self._once(
            "DescribeSnapshots",
            lambda: [
                Snapshot(
                    id=raw["SnapshotId"],
                    region=self._region,
                    tags=_tags(raw.get("Tags")),
                    state=raw["State"],
                    size_gb=raw["VolumeSize"],
                    volume_id=raw["VolumeId"],
                    created_at=raw["StartTime"],
                    copied="TransferType" in raw,
                    archived=raw.get("StorageTier") == "archive",
                )
                for raw in self._pages("ec2", "describe_snapshots", "Snapshots", OwnerIds=["self"])
            ],
        )

    def image_snapshot_ids(self) -> frozenset[str]:
        return self._once(
            "DescribeImages",
            lambda: frozenset(
                disk["Ebs"]["SnapshotId"]
                for image in self._pages("ec2", "describe_images", "Images", Owners=["self"])
                for disk in image.get("BlockDeviceMappings", [])
                if disk.get("Ebs", {}).get("SnapshotId")
            ),
        )

    def instances(self) -> Sequence[Instance]:
        return self._once(
            "DescribeInstances",
            lambda: [
                self._instance(raw)
                for group in self._pages("ec2", "describe_instances", "Reservations")
                for raw in group["Instances"]
                if raw["State"]["Name"] not in ("terminated", "shutting-down")
                and self._only in (None, raw["InstanceId"])
            ],
        )

    def _instance(self, raw: Mapping[str, Any]) -> Instance:
        return Instance(
            id=raw["InstanceId"],
            region=self._region,
            tags=_tags(raw.get("Tags")),
            state=raw["State"]["Name"],
            type=raw["InstanceType"],
            launched_at=raw["LaunchTime"],
            state_reason=raw.get("StateTransitionReason") or "",
            volume_ids=[
                disk["Ebs"]["VolumeId"]
                for disk in raw.get("BlockDeviceMappings", [])
                if disk.get("Ebs", {}).get("VolumeId")
            ],
            linux=not raw.get("Platform")
            and raw.get("PlatformDetails", "Linux/UNIX") == "Linux/UNIX",
            shared_tenancy=raw.get("Placement", {}).get("Tenancy", "default") == "default",
            spot=raw.get("InstanceLifecycle") == "spot",
            ebs_root=raw.get("RootDeviceType", "ebs") == "ebs",
        )

    def addresses(self) -> Sequence[Address]:
        return self._once(
            "DescribeAddresses",
            lambda: [
                Address(
                    id=raw["AllocationId"],
                    region=self._region,
                    tags=_tags(raw.get("Tags")),
                    public_ip=raw["PublicIp"],
                    association_id=raw.get("AssociationId") or None,
                    instance_id=raw.get("InstanceId") or None,
                )
                for raw in self._client("ec2").describe_addresses()["Addresses"]
                if self._only in (None, raw["AllocationId"])
            ],
        )

    def nat_gateways(self) -> Sequence[NatGateway]:
        return self._once(
            "DescribeNatGateways",
            lambda: [
                NatGateway(
                    id=raw["NatGatewayId"],
                    region=self._region,
                    tags=_tags(raw.get("Tags")),
                    state=raw["State"],
                    created_at=raw["CreateTime"],
                    regional=raw.get("AvailabilityMode") == "regional",
                )
                for raw in self._pages("ec2", "describe_nat_gateways", "NatGateways")
            ],
        )

    def load_balancers(self) -> Sequence[LoadBalancer]:
        found = self._once(
            "DescribeLoadBalancers",
            lambda: self._pages("elbv2", "describe_load_balancers", "LoadBalancers"),
        )
        tags = self._once(
            "DescribeTags", lambda: self._balancer_tags([raw["LoadBalancerArn"] for raw in found])
        )
        return [
            LoadBalancer(
                id=raw["LoadBalancerName"],
                region=self._region,
                tags=tags.get(raw["LoadBalancerArn"], {}),
                arn=raw["LoadBalancerArn"],
                type=raw["Type"],
                created_at=raw["CreatedTime"],
            )
            for raw in found
        ]

    def _balancer_tags(self, arns: Sequence[str]) -> dict[str, dict[str, str]]:
        found = {}
        for first in range(0, len(arns), 20):  # AWS takes at most 20 per call
            answer = self._client("elbv2").describe_tags(ResourceArns=arns[first : first + 20])
            for item in answer["TagDescriptions"]:
                found[item["ResourceArn"]] = _tags(item["Tags"])
        return found

    # Questions about one resource

    def has_instance_store(self, instance_type: str) -> bool | None:
        """None when AWS will not say. That only blocks a fix, not the check."""

        def ask() -> bool | None:
            answer = self._client("ec2").describe_instance_types(InstanceTypes=[instance_type])
            types = answer["InstanceTypes"]
            return types[0].get("InstanceStorageSupported") if types else None

        try:
            return self._once(f"DescribeInstanceTypes {instance_type}", ask)
        except InventoryError:
            return None

    def has_targets(self, balancer: LoadBalancer) -> bool:
        def groups() -> list[str]:
            try:
                found = self._pages(
                    "elbv2",
                    "describe_target_groups",
                    "TargetGroups",
                    LoadBalancerArn=balancer.arn,
                )
            except ClientError as error:
                if error.response["Error"]["Code"].startswith("TargetGroupNotFound"):
                    return []
                raise
            return [raw["TargetGroupArn"] for raw in found]

        arns = call_aws("DescribeTargetGroups", groups)
        return call_aws(
            "DescribeTargetHealth",
            lambda: any(
                self._client("elbv2").describe_target_health(TargetGroupArn=arn)[
                    "TargetHealthDescriptions"
                ]
                for arn in arns
            ),
        )

    def answers_by_itself(self, balancer: LoadBalancer) -> bool:
        """Does any rule redirect, or send a fixed response, without a target?"""
        listeners = call_aws(
            "DescribeListeners",
            lambda: self._pages(
                "elbv2", "describe_listeners", "Listeners", LoadBalancerArn=balancer.arn
            ),
        )
        actions = [action for raw in listeners for action in raw.get("DefaultActions", [])]
        if balancer.type == "application":  # the other types have no rules
            actions += call_aws(
                "DescribeRules",
                lambda: [
                    action
                    for listener in listeners
                    for rule in self._pages(
                        "elbv2", "describe_rules", "Rules", ListenerArn=listener["ListenerArn"]
                    )
                    for action in rule["Actions"]
                ],
            )
        return any(action["Type"] in ("redirect", "fixed-response") for action in actions)

    # Metrics

    def _points(
        self,
        namespace: str,
        metric: str,
        dimension: tuple[str, str],
        statistic: str,
        start: datetime,
        end: datetime,
    ) -> list[float]:
        answer = call_aws(
            "GetMetricStatistics",
            lambda: self._client("cloudwatch").get_metric_statistics(
                Namespace=namespace,
                MetricName=metric,
                Dimensions=[{"Name": dimension[0], "Value": dimension[1]}],
                StartTime=start,
                EndTime=end,
                Period=metric_period(end - start),
                Statistics=[statistic],
            ),
        )
        return [point[statistic] for point in answer["Datapoints"]]

    def volume_was_attached(self, volume_id: str, start: datetime, end: datetime) -> bool:
        return any(
            self._points("AWS/EBS", metric, ("VolumeId", volume_id), "Sum", start, end)
            for metric in _ATTACHED_ONLY_METRICS
        )

    def instance_usage(self, instance_id: str, start: datetime, end: datetime) -> InstanceUsage:
        who = ("InstanceId", instance_id)
        cpu = self._points("AWS/EC2", "CPUUtilization", who, "Maximum", start, end)
        received = self._points("AWS/EC2", "NetworkIn", who, "Sum", start, end)
        sent = self._points("AWS/EC2", "NetworkOut", who, "Sum", start, end)
        return InstanceUsage(
            cpu_points=len(cpu),
            cpu_peak=max(cpu, default=0.0),
            network_points=min(len(received), len(sent)),
            network_bytes=sum(received) + sum(sent),
        )

    def nat_traffic(self, nat_id: str, start: datetime, end: datetime) -> NatTraffic:
        series = [
            self._points("AWS/NATGateway", metric, ("NatGatewayId", nat_id), how, start, end)
            for metric, how in (
                ("ActiveConnectionCount", "Maximum"),
                ("PacketsInFromSource", "Sum"),
                ("PacketsOutToDestination", "Sum"),
            )
        ]
        return NatTraffic(
            points=min(len(points) for points in series),
            total=sum(sum(points) for points in series),
        )
