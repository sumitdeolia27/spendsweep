"""Plants waste and look-alikes in the mock AWS. Refuses to touch anything else."""

import os
import sys
from typing import Any
from urllib.parse import urlsplit

import boto3

MOCK_HOSTS = {"127.0.0.1", "localhost", "mock-aws"}
REGION = "ap-south-1"


def mock_endpoint() -> str:
    """The mock's address. Stops if AWS_ENDPOINT_URL could mean real AWS."""
    endpoint = os.environ.get("AWS_ENDPOINT_URL", "")
    if urlsplit(endpoint).hostname not in MOCK_HOSTS:
        sys.exit("seed_mock: AWS_ENDPOINT_URL must point to the mock. Run `make mock-up` first.")
    return endpoint


def seed(ec2: Any) -> dict[str, str]:
    """Returns name -> disk ID."""
    zone = f"{REGION}a"

    def disk(name: str, size: int, kind: str, **tags: str) -> str:
        tag_list = [{"Key": k, "Value": v} for k, v in {"Name": name, **tags}.items()]
        volume_id: str = ec2.create_volume(
            AvailabilityZone=zone,
            Size=size,
            VolumeType=kind,
            TagSpecifications=[{"ResourceType": "volume", "Tags": tag_list}],
        )["VolumeId"]
        return volume_id

    server = ec2.run_instances(
        ImageId="ami-12345678",
        InstanceType="t3.micro",
        MinCount=1,
        MaxCount=1,
        Placement={"AvailabilityZone": zone},
        BlockDeviceMappings=[
            {"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 8, "VolumeType": "gp3"}}
        ],
    )["Instances"][0]["InstanceId"]

    disks = {
        # Waste
        "unattached": disk("unattached", 8, "gp3", **{"spendsweep-fix": "allow"}),
        "old-type": disk("old-type", 10, "gp2", **{"spendsweep-fix": "allow"}),
        # Look-alikes
        "ignored": disk("ignored", 50, "gp3", **{"spendsweep-ignore": "true"}),
        "gp2-no-saving": disk("gp2-no-saving", 200, "gp2"),
    }
    for device, name in (("/dev/sdf", "old-type"), ("/dev/sdg", "gp2-no-saving")):
        ec2.attach_volume(VolumeId=disks[name], InstanceId=server, Device=device)
    return disks


def main() -> None:
    ec2 = boto3.client("ec2", region_name=REGION, endpoint_url=mock_endpoint())
    for name, volume_id in seed(ec2).items():
        print(f"planted {name:<14} {volume_id}")


if __name__ == "__main__":
    main()
