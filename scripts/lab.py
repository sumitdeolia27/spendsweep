"""The parts of the real AWS lab that Terraform cannot do. scripts/lab.sh calls this.

lab.py plant                       make a leftover snapshot, and one that an image needs
lab.py remember                    write down the lab's disks, so their backups are known later
lab.py status                      list everything the lab left in AWS
lab.py clean                       delete snapshots, backups, images and restored disks; prove it
lab.py report PLANTED SCAN         compare a scan with what was planted; write docs/accuracy.md
"""

import json
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parent.parent
DISKS = ROOT / ".lab" / "disks.json"
ACCURACY = ROOT / "docs" / "accuracy.md"
REGION = "ap-south-1"
ZONE = f"{REGION}a"
LAB = {"project": "spendsweep-lab"}
ONLY_LAB = [{"Name": "tag:project", "Values": ["spendsweep-lab"]}]
LAB_TAG = [{"Name": "key", "Values": ["project"]}, {"Name": "value", "Values": ["spendsweep-lab"]}]
BACKUP_TAG = "spendsweep-backup-of"
ENDPOINT = "instance-connect-endpoint"
BALANCERS = "spendsweep-lab-"
PROOF_SECONDS = 5 * 60  # AWS may show a deleted resource for a while


@dataclass(frozen=True)
class Waste:
    what: str
    rule: str
    usd: str  # from SPEC.md, Phase 6


WASTE = {
    "unattached": Waste("8 GB gp3 disk, unattached", "EBS-001", "0.73"),
    "old-type": Waste("10 GB gp2 disk on the busy server", "EBS-002", "0.23"),
    "leftover-snapshot": Waste("Snapshot of a deleted 1 GB disk", "EBS-003", "0.05"),
    "stopped": Waste("Stopped t3.micro with an 8 GB disk", "EC2-001", "0.73"),
    "idle": Waste("Idle t3.micro", "EC2-002", "8.18"),
    "unused-ip": Waste("Elastic IP, not attached", "NET-001", "3.65"),
}
COSTLY = {
    "quiet-nat": Waste("NAT gateway with no traffic", "NET-002", "40.88"),
    "empty-lb": Waste("Load balancer with nothing behind it", "NET-003", "17.45"),
}
LOOK_ALIKES = {
    "ignored": ("Unattached 1 GB gp3 disk", "tagged `spendsweep-ignore=true`"),
    "busy-root": ("gp3 root disk of the busy server", "attached"),
    "image-snapshot": ("Snapshot behind an image", "the image needs it"),
    "busy": ("Busy t3.micro", "CPU is above 5%"),
    "used-ip": ("Elastic IP on the busy server", "in use"),
}


def _tagged(kind: str, name: str) -> list[dict[str, Any]]:
    pairs = {"Name": name, **LAB}.items()
    return [{"ResourceType": kind, "Tags": [{"Key": k, "Value": v} for k, v in pairs]}]


def _tags(resource: Mapping[str, Any]) -> dict[str, str]:
    return {tag["Key"]: tag["Value"] for tag in resource.get("Tags", [])}


def _pages(client: Any, name: str, key: str, **params: Any) -> list[Any]:
    return [item for page in client.get_paginator(name).paginate(**params) for item in page[key]]


# Planting


def _own_snapshots(ec2: Any) -> dict[str, str]:
    """ID -> name of the lab's own snapshots."""
    mine = _pages(ec2, "describe_snapshots", "Snapshots", OwnerIds=["self"], Filters=ONLY_LAB)
    return {s["SnapshotId"]: _tags(s).get("Name", "") for s in mine}


def snapshots(ec2: Any) -> dict[str, str]:
    return {name: snapshot for snapshot, name in _own_snapshots(ec2).items()}


def plant(ec2: Any) -> None:
    """Both snapshots come from a disk that is gone, so only the image makes the difference."""
    missing = [n for n in ("leftover-snapshot", "image-snapshot") if n not in snapshots(ec2)]
    if missing:
        disk = ec2.create_volume(
            AvailabilityZone=ZONE,
            Size=1,
            VolumeType="gp3",
            TagSpecifications=_tagged("volume", "gone"),
        )["VolumeId"]
        ec2.get_waiter("volume_available").wait(VolumeIds=[disk])
        for name in missing:
            made = ec2.create_snapshot(VolumeId=disk, TagSpecifications=_tagged("snapshot", name))
            ec2.get_waiter("snapshot_completed").wait(SnapshotIds=[made["SnapshotId"]])
        ec2.delete_volume(VolumeId=disk)
    if not ec2.describe_images(Owners=["self"], Filters=ONLY_LAB)["Images"]:
        ec2.register_image(
            Name="spendsweep-lab",
            Architecture="x86_64",
            VirtualizationType="hvm",
            RootDeviceName="/dev/xvda",
            BlockDeviceMappings=[
                {
                    "DeviceName": "/dev/xvda",
                    "Ebs": {"SnapshotId": snapshots(ec2)["image-snapshot"], "VolumeType": "gp3"},
                }
            ],
            TagSpecifications=_tagged("image", "lab-image"),
        )


# Looking and cleaning


def remember(ec2: Any, known: Path = DISKS) -> set[str]:
    """A backup names only its disk, so keep the ID of every lab disk that was ever seen."""
    disks = set(json.loads(known.read_text(encoding="utf-8"))) if known.exists() else set()
    disks |= {v["VolumeId"] for v in _pages(ec2, "describe_volumes", "Volumes", Filters=ONLY_LAB)}
    known.parent.mkdir(exist_ok=True)
    known.write_text(json.dumps(sorted(disks)), encoding="utf-8")
    return disks


def _backups(ec2: Any, disks: set[str]) -> tuple[list[str], list[str]]:
    """SpendSweep's backups: those of lab disks, and all others."""
    made = _pages(
        ec2,
        "describe_snapshots",
        "Snapshots",
        OwnerIds=["self"],
        Filters=[{"Name": "tag-key", "Values": [BACKUP_TAG]}],
    )
    mine = [s["SnapshotId"] for s in made if _tags(s)[BACKUP_TAG] in disks]
    return mine, [s["SnapshotId"] for s in made if s["SnapshotId"] not in mine]


def left(ec2: Any, elb: Any, disks: set[str]) -> list[tuple[str, str]]:
    """Everything of the lab that still exists, as (kind, ID)."""
    # Tags can outlive their resource for a while, so ask these kinds directly. A security group
    # rule cannot outlive its group, and the group is in the list.
    direct = {"instance", "natgateway", "volume", "snapshot", ENDPOINT, "security-group-rule"}
    tagged = _pages(ec2, "describe_tags", "Tags", Filters=LAB_TAG)
    found = {
        (tag["ResourceType"], tag["ResourceId"])
        for tag in tagged
        if {tag["Key"]: tag["Value"]} == LAB and tag["ResourceType"] not in direct
    }
    found |= {
        ("instance", server["InstanceId"])
        for answer in _pages(ec2, "describe_instances", "Reservations", Filters=ONLY_LAB)
        for server in answer["Instances"]
        if server["State"]["Name"] != "terminated"
    }
    found |= {
        ("natgateway", gateway["NatGatewayId"])
        for gateway in _pages(ec2, "describe_nat_gateways", "NatGateways", Filters=ONLY_LAB)
        if gateway["State"] != "deleted"
    }
    if any(tag["ResourceType"] == ENDPOINT for tag in tagged):
        found |= {
            (ENDPOINT, endpoint["InstanceConnectEndpointId"])
            for endpoint in _pages(
                ec2,
                "describe_instance_connect_endpoints",
                "InstanceConnectEndpoints",
                Filters=ONLY_LAB,
            )
            if endpoint["State"] != "delete-complete"
        }
    disks_left = _pages(ec2, "describe_volumes", "Volumes", Filters=ONLY_LAB)
    found |= {("volume", disk["VolumeId"]) for disk in disks_left}
    found |= {("snapshot", snapshot) for snapshot in _own_snapshots(ec2)}
    found |= {("backup", snapshot) for snapshot in _backups(ec2, disks)[0]}
    found |= {
        ("load-balancer", balancer["LoadBalancerName"])
        for balancer in _pages(elb, "describe_load_balancers", "LoadBalancers")
        if balancer["LoadBalancerName"].startswith(BALANCERS)
    }
    return sorted(found)


def clean(ec2: Any, elb: Any, disks: set[str], seconds: int = PROOF_SECONDS) -> None:
    """After `terraform destroy`: what Terraform did not make."""
    for image in ec2.describe_images(Owners=["self"], Filters=ONLY_LAB)["Images"]:
        ec2.deregister_image(ImageId=image["ImageId"])
    backups, others = _backups(ec2, disks)
    for snapshot in [*_own_snapshots(ec2), *backups]:
        ec2.delete_snapshot(SnapshotId=snapshot)
    for disk in _pages(ec2, "describe_volumes", "Volumes", Filters=ONLY_LAB):
        if disk["State"] == "available":  # a restored disk
            ec2.delete_volume(VolumeId=disk["VolumeId"])
    if others:
        print(f"Not from this lab, so left alone: {', '.join(others)}")

    waited = 0
    while still := left(ec2, elb, disks):
        if waited >= seconds:
            names = ", ".join(f"{kind} {name}" for kind, name in still)
            sys.exit(f"lab: STILL THERE and may cost money: {names}")
        time.sleep(10)
        waited += 10


# The report


def report(planted: Mapping[str, str], scan: Mapping[str, Any]) -> tuple[str, bool]:
    """docs/accuracy.md, and whether everything was right. No ID goes in: the repo is public."""
    waste = WASTE | {name: item for name, item in COSTLY.items() if name in planted}
    absent = [name for name in (*waste, *LOOK_ALIKES) if name not in planted]
    if absent:
        sys.exit(f"lab: not there any more: {', '.join(absent)}. Build the lab again.")
    found = {(f["rule_id"], f["resource_id"]): f for f in scan["findings"]}
    unknown = {name: why for check in scan["checks"] for name, why in check["unknown"].items()}

    lines, hits = [], 0
    for name, item in waste.items():
        finding = found.pop((item.rule, planted[name]), None)
        if finding is None:
            result = f"**missed** ({unknown.get(planted[name], 'not reported')})"
        else:
            hits += 1
            usd = finding["monthly_usd"]
            result = "unknown price" if usd is None else f"${Decimal(usd):.2f}"
        lines.append(f"| {item.what} | {item.rule} | ${item.usd} | {result} |")

    by_id = {planted[name]: name for name in planted}
    wrong = {by_id[i]: rule for rule, i in found if i in by_id}
    quiet = [
        f"| {what} | {why} | {f'**flagged by {wrong[name]}**' if name in wrong else 'quiet'} |"
        for name, (what, why) in LOOK_ALIKES.items()
    ]
    alarms = sum(name in wrong for name in LOOK_ALIKES)
    failed = [c["rule_id"] for c in scan["checks"] if c["status"] == "failed"]
    day = datetime.fromisoformat(scan["started_at"]).strftime("%d %B %Y")
    text = "\n".join(
        [
            "# Accuracy on real AWS",
            "",
            f"{hits} of {len(waste)} planted problems found, {alarms} of {len(LOOK_ALIKES)} "
            f"look-alikes flagged. Measured on {day} in a Terraform lab in `{REGION}`, "
            "with lab thresholds.",
            "",
            *([f"**These checks failed:** {', '.join(failed)}.", ""] if failed else []),
            "| Planted | Check | Expected a month | Found |",
            "|---|---|---|---|",
            *lines,
            "",
            "| Look-alike | Must stay quiet because | Result |",
            "|---|---|---|",
            *quiet,
            "",
            f"Prices: {scan['price_source']}. Snapshots are priced at their full size, so that "
            "amount is an upper limit.",
            "",
            "`make lab-report` writes this file.",
            "",
        ]
    )
    return text, hits == len(waste) and not wrong and not failed


def main() -> None:
    match sys.argv[1:]:
        case ["plant" | "remember" | "status" | "clean" | "report" as command, *files]:
            pass
        case _:
            sys.exit(__doc__)
    ec2 = boto3.client("ec2", region_name=REGION)
    elb = boto3.client("elbv2", region_name=REGION)
    if command == "plant":
        plant(ec2)
        remember(ec2)
    elif command == "remember":
        remember(ec2)
    elif command == "status":
        for kind, name in left(ec2, elb, remember(ec2)):
            print(f"{kind:<24} {name}")
    elif command == "clean":
        clean(ec2, elb, remember(ec2))
    else:
        planted, scan = (json.loads(Path(name).read_text(encoding="utf-8")) for name in files)
        remember(ec2)
        text, right = report({**planted, **snapshots(ec2)}, scan)
        ACCURACY.write_text(text, encoding="utf-8")
        print(f"\n{text.splitlines()[2]}\nWritten to docs/accuracy.md")
        if not right:
            sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except ClientError as error:
        sys.exit(f"lab: AWS refused: {error}")
