"""Plants waste and look-alikes in the mock AWS. Refuses to touch anything else.

seed_mock.py                    plant everything
seed_mock.py --attach DISK      attach a disk to the busy server
seed_mock.py --detach DISK      detach it again
"""

import argparse
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from urllib.parse import urlsplit

import boto3

MOCK_HOSTS = {"127.0.0.1", "localhost", "mock-aws"}
REGION = "ap-south-1"
ZONE = f"{REGION}a"
OPTED_IN = {"spendsweep-fix": "allow"}
IGNORED = {"spendsweep-ignore": "true"}


def mock_endpoint() -> str:
    """The mock's address. Stops if AWS_ENDPOINT_URL could mean real AWS."""
    endpoint = os.environ.get("AWS_ENDPOINT_URL", "")
    if urlsplit(endpoint).hostname not in MOCK_HOSTS:
        sys.exit("seed_mock: AWS_ENDPOINT_URL must point to the mock. Run `make mock-up` first.")
    return endpoint


def _tagged(kind: str, name: str, tags: dict[str, str]) -> list[dict[str, Any]]:
    pairs = {"Name": name, **tags}.items()
    return [{"ResourceType": kind, "Tags": [{"Key": k, "Value": v} for k, v in pairs]}]


def _disk(ec2: Any, name: str, size: int, kind: str, tags: dict[str, str]) -> str:
    volume_id: str = ec2.create_volume(
        AvailabilityZone=ZONE,
        Size=size,
        Encrypted=True,
        VolumeType=kind,
        TagSpecifications=_tagged("volume", name, tags),
    )["VolumeId"]
    return volume_id


def _server(ec2: Any, name: str, tags: dict[str, str]) -> str:
    instance_id: str = ec2.run_instances(
        ImageId="ami-12345678",
        InstanceType="t3.micro",
        MinCount=1,
        MaxCount=1,
        Placement={"AvailabilityZone": ZONE},
        BlockDeviceMappings=[
            {
                "DeviceName": "/dev/sda1",
                "Ebs": {"VolumeSize": 8, "VolumeType": "gp3", "DeleteOnTermination": True},
            }
        ],
        TagSpecifications=_tagged("instance", name, tags),
    )["Instances"][0]["InstanceId"]
    return instance_id


def _address(ec2: Any, name: str, tags: dict[str, str]) -> str:
    allocation_id: str = ec2.allocate_address(
        Domain="vpc", TagSpecifications=_tagged("elastic-ip", name, tags)
    )["AllocationId"]
    return allocation_id


def _metric(
    cloudwatch: Any, namespace: str, dimension: tuple[str, str], values: dict[str, float]
) -> None:
    """A steady value every 5 minutes, from 3 hours ago until 6 hours from now."""
    now = datetime.now(UTC)
    first = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
    times = [first + timedelta(minutes=5 * step) for step in range(-36, 72)]
    for name, value in values.items():
        cloudwatch.put_metric_data(
            Namespace=namespace,
            MetricData=[
                {
                    "MetricName": name,
                    "Dimensions": [{"Name": dimension[0], "Value": dimension[1]}],
                    "Timestamp": time,
                    "Value": value,
                }
                for time in times
            ],
        )


def seed(client: Callable[[str], Any]) -> dict[str, str]:
    """Returns name -> resource ID."""
    ec2, elb, cloudwatch = client("ec2"), client("elbv2"), client("cloudwatch")
    planted: dict[str, str] = {}

    # Servers
    planted["idle"] = _server(ec2, "idle", OPTED_IN)
    planted["busy"] = _server(ec2, "busy", {})
    planted["stopped"] = _server(ec2, "stopped", {})
    ec2.stop_instances(InstanceIds=[planted["stopped"]])
    for name, cpu, network in (("idle", 1.2, 500), ("busy", 40, 5_000_000)):
        usage = {"CPUUtilization": cpu, "NetworkIn": network, "NetworkOut": network}
        _metric(cloudwatch, "AWS/EC2", ("InstanceId", planted[name]), usage)

    # Disks
    planted["unattached"] = _disk(ec2, "unattached", 8, "gp3", OPTED_IN)
    planted["ignored"] = _disk(ec2, "ignored", 50, "gp3", IGNORED)
    planted["old-type"] = _disk(ec2, "old-type", 10, "gp2", OPTED_IN)
    planted["gp2-no-saving"] = _disk(ec2, "gp2-no-saving", 200, "gp2", {})
    for device, name in (("/dev/sdf", "old-type"), ("/dev/sdg", "gp2-no-saving")):
        ec2.attach_volume(VolumeId=planted[name], InstanceId=planted["busy"], Device=device)

    # Snapshots: one of a deleted disk, and one that an image still needs
    gone = _disk(ec2, "gone", 20, "gp3", {})
    planted["leftover-snapshot"] = ec2.create_snapshot(VolumeId=gone)["SnapshotId"]
    ec2.delete_volume(VolumeId=gone)
    template = _server(ec2, "template", {})
    image = ec2.create_image(InstanceId=template, Name="golden")["ImageId"]
    ec2.terminate_instances(InstanceIds=[template])
    disks = ec2.describe_images(ImageIds=[image])["Images"][0]["BlockDeviceMappings"]
    planted["image-snapshot"] = disks[0]["Ebs"]["SnapshotId"]

    # Addresses
    planted["unused-ip"] = _address(ec2, "unused", OPTED_IN)
    planted["used-ip"] = _address(ec2, "used", {})
    ec2.associate_address(AllocationId=planted["used-ip"], InstanceId=planted["busy"])

    # NAT gateways: one with real zeros, one that says nothing
    subnets = [s["SubnetId"] for s in ec2.describe_subnets()["Subnets"]][:2]
    for name in ("quiet-nat", "silent-nat"):
        planted[name] = ec2.create_nat_gateway(
            SubnetId=subnets[0], AllocationId=_address(ec2, name, {})
        )["NatGateway"]["NatGatewayId"]
    zeros = dict.fromkeys(
        ("ActiveConnectionCount", "PacketsInFromSource", "PacketsOutToDestination"), 0.0
    )
    _metric(cloudwatch, "AWS/NATGateway", ("NatGatewayId", planted["quiet-nat"]), zeros)

    # Load balancers: one with nothing behind it, one that only redirects
    for name in ("empty-lb", "redirect-lb"):
        arn = elb.create_load_balancer(Name=name, Subnets=subnets)["LoadBalancers"][0][
            "LoadBalancerArn"
        ]
        planted[name] = name
    elb.create_listener(
        LoadBalancerArn=arn,
        Protocol="HTTP",
        Port=80,
        DefaultActions=[
            {
                "Type": "redirect",
                "RedirectConfig": {
                    "Protocol": "HTTPS",
                    "Port": "443",
                    "StatusCode": "HTTP_301",
                },
            }
        ],
    )
    return planted


def attach(ec2: Any, volume_id: str) -> None:
    named_busy = [{"Name": "tag:Name", "Values": ["busy"]}]
    server = ec2.describe_instances(Filters=named_busy)["Reservations"][0]["Instances"][0]
    ec2.attach_volume(VolumeId=volume_id, InstanceId=server["InstanceId"], Device="/dev/sdh")


def detach(ec2: Any, volume_id: str) -> None:
    disk = ec2.describe_volumes(VolumeIds=[volume_id])["Volumes"][0]
    for place in disk["Attachments"]:  # the mock needs the server and the device as well
        ec2.detach_volume(
            VolumeId=volume_id, InstanceId=place["InstanceId"], Device=place["Device"]
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Plant waste in the mock AWS.")
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--attach", metavar="DISK")
    choice.add_argument("--detach", metavar="DISK")
    wanted = parser.parse_args()
    client = partial(boto3.client, region_name=REGION, endpoint_url=mock_endpoint())
    if wanted.attach:
        attach(client("ec2"), wanted.attach)
        print(f"attached {wanted.attach}")
        return
    if wanted.detach:
        detach(client("ec2"), wanted.detach)
        print(f"detached {wanted.detach}")
        return
    for name, resource_id in seed(client).items():
        print(f"planted {name:<18} {resource_id}")


if __name__ == "__main__":
    main()
