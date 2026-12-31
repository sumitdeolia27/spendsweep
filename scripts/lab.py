"""The parts of the real AWS lab that Terraform cannot do. scripts/lab.sh calls this.

lab.py record                      save what Terraform built, also after it stopped halfway
lab.py plant                       make a leftover snapshot, and one that an image needs
lab.py preview                     verify the destroy plan against the saved inventory
lab.py status                      list everything the lab left in AWS
lab.py clean                       delete snapshots, backups, images and restored disks; prove it
lab.py report PLANTED SCAN         compare a scan with what was planted; write docs/accuracy.md
"""

import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parent.parent
DIRECTORY = ROOT / ".lab"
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


def plant(ec2: Any, record: Callable[[str], None]) -> None:
    """Both snapshots come from a disk that is gone, so only the image makes the difference."""
    missing = [n for n in ("leftover-snapshot", "image-snapshot") if n not in snapshots(ec2)]
    if missing:
        disk = ec2.create_volume(
            AvailabilityZone=ZONE,
            Size=1,
            Encrypted=True,
            VolumeType="gp3",
            TagSpecifications=_tagged("volume", "gone"),
        )["VolumeId"]
        record(disk)
        ec2.get_waiter("volume_available").wait(VolumeIds=[disk])
        for name in missing:
            made = ec2.create_snapshot(VolumeId=disk, TagSpecifications=_tagged("snapshot", name))
            record(made["SnapshotId"])
            ec2.get_waiter("snapshot_completed").wait(SnapshotIds=[made["SnapshotId"]])
        ec2.delete_volume(VolumeId=disk)
    if not ec2.describe_images(Owners=["self"], Filters=ONLY_LAB)["Images"]:
        image = ec2.register_image(
            Name="spendsweep-lab-" + LAB["spendsweep-lab-id"],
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
        record(image["ImageId"])


# Looking and cleaning


def scope(account: str, lab_id: str, caller: str) -> None:
    if not (
        re.fullmatch(r"[0-9]{12}", account)
        and account == caller
        and re.fullmatch(r"[a-f0-9]{32}", lab_id)
    ):
        sys.exit("lab: invalid identity or wrong account")
    LAB["spendsweep-lab-id"] = lab_id
    ONLY_LAB[1:] = [{"Name": "tag:spendsweep-lab-id", "Values": [lab_id]}]
    LAB_TAG[:] = [
        {"Name": "key", "Values": ["spendsweep-lab-id"]},
        {"Name": "value", "Values": [lab_id]},
    ]


def inventory(plan: Mapping[str, Any], *, destroy: bool) -> dict[str, str]:
    result = {}
    built = plan.get("values", {}).get("root_module", {})  # missing when nothing was built
    resources = plan.get("resource_changes", []) if destroy else built.get("resources", [])
    for resource in resources:
        if resource["mode"] != "managed":
            continue
        change = resource.get("change", {})
        if destroy and change["actions"] != ["delete"]:
            sys.exit("lab: unexpected destroy plan")
        item = change["before"] if destroy else resource["values"]
        tags = item.get("tags_all")
        if tags is not None and not LAB.items() <= tags.items():
            sys.exit("lab: foreign resource in Terraform plan")
        result[resource["address"]] = item["id"]
    return result


def recorded_recovery(account: str, disks: set[str], db: Path) -> dict[str, str]:
    """Only a recorded backup of a provisioned disk or its recorded restore."""
    recovery: dict[str, str] = {}
    if not db.exists():
        return recovery
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
        rows = conn.execute(
            "SELECT a.resource_id,a.undo_json FROM actions a JOIN scans s ON a.scan_id=s.id "
            "WHERE s.account_id=? AND a.region=? AND a.fix=?",
            (account, REGION, "delete_volume"),
        )
        for source, data in rows:
            undo = json.loads(data)
            if source in disks and undo.get("backup"):
                recovery[undo["backup"]] = source
                for key in ("restored", "trial"):
                    if undo.get(key):
                        recovery[undo[key]] = undo["backup"]
    return recovery


def _backups(ec2: Any, disks: set[str]) -> tuple[list[str], list[str]]:
    """SpendSweep's backups: those of lab disks, and all others."""
    made = _pages(
        ec2,
        "describe_snapshots",
        "Snapshots",
        OwnerIds=["self"],
        Filters=[{"Name": "tag-key", "Values": [BACKUP_TAG]}],
    )
    mine = [
        s["SnapshotId"]
        for s in made
        if _tags(s)[BACKUP_TAG] in disks and s.get("VolumeId") == _tags(s)[BACKUP_TAG]
    ]
    return mine, [s["SnapshotId"] for s in made if s["SnapshotId"] not in mine]


def left(ec2: Any, elb: Any, disks: set[str]) -> list[tuple[str, str]]:
    """Everything of the lab that still exists, as (kind, ID)."""
    # Tags can outlive their resource for a while, so ask these kinds directly. A security group
    # rule cannot outlive its group, and the group is in the list.
    direct = {
        "instance",
        "natgateway",
        "volume",
        "snapshot",
        "image",
        ENDPOINT,
        "security-group-rule",
    }
    tagged = _pages(ec2, "describe_tags", "Tags", Filters=LAB_TAG)
    found = {
        (tag["ResourceType"], tag["ResourceId"])
        for tag in tagged
        if LAB.get(tag["Key"]) == tag["Value"] and tag["ResourceType"] not in direct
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
    found |= {
        ("image", image["ImageId"])
        for image in _pages(ec2, "describe_images", "Images", Owners=["self"], Filters=ONLY_LAB)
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


def clean(
    ec2: Any,
    elb: Any,
    disks: set[str],
    known: set[str],
    recovery: dict[str, str],
    account: str,
    confirm: Callable[[str], str],
    seconds: int = PROOF_SECONDS,
) -> None:
    """Only exact provisioned IDs and recorded recovery resources can be deleted."""
    images = {
        i["ImageId"] for i in ec2.describe_images(Owners=["self"], Filters=ONLY_LAB)["Images"]
    }
    backups, others = _backups(ec2, disks)
    snapshots_to_remove = set(_own_snapshots(ec2))
    volumes = {
        v["VolumeId"]: v for v in _pages(ec2, "describe_volumes", "Volumes", Filters=ONLY_LAB)
    }
    if (images | snapshots_to_remove) - known:
        sys.exit("lab: unrecorded image or snapshot")
    for snapshot in backups:
        live = ec2.describe_snapshots(SnapshotIds=[snapshot])["Snapshots"][0]
        if (
            live.get("OwnerId") != account
            or live.get("VolumeId") != recovery.get(snapshot)
            or _tags(live).get(BACKUP_TAG) != recovery.get(snapshot)
        ):
            sys.exit("lab: unrecorded backup")
    # The first disk of a deleted server can still be listed for a moment. `left` waits for it.
    volumes = {name: disk for name, disk in volumes.items() if disk["State"] != "deleting"}
    for name, disk in volumes.items():
        if disk["State"] != "available" or (
            name not in known and (name not in recovery or recovery[name] != disk.get("SnapshotId"))
        ):
            sys.exit("lab: busy or unrecorded volume")
    targets = sorted(images | snapshots_to_remove | set(backups) | volumes.keys())
    if targets:
        print("Remaining lab resources:", *targets)
        phrase = f"clean {account} {LAB['spendsweep-lab-id']} {len(targets)}"
        if confirm(f"Type {phrase} to delete these resources: ") != phrase:
            sys.exit("lab: cancelled")
    for image in images:
        ec2.deregister_image(ImageId=image)
    for snapshot in [*snapshots_to_remove, *backups]:
        ec2.delete_snapshot(SnapshotId=snapshot)
    for name in volumes:
        ec2.delete_volume(VolumeId=name)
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
        case ["record" | "plant" | "preview" | "status" | "clean" | "report" as command, *files]:
            pass
        case _:
            sys.exit(__doc__)
    account, lab_id = (DIRECTORY / "identity").read_text().split()
    scope(account, lab_id, boto3.client("sts", region_name=REGION).get_caller_identity()["Account"])
    # Terraform variable names are case-sensitive.
    expected = os.environ.get("TF_VAR_expected_account")  # noqa: SIM112
    identifier = os.environ.get("TF_VAR_lab_id")  # noqa: SIM112
    if account != expected or lab_id != identifier:
        sys.exit("lab: identity changed")
    manifest = DIRECTORY / f"{account}-{lab_id}.json"
    saved = (
        json.loads(manifest.read_text()) if manifest.exists() else {"terraform": {}, "script": []}
    )

    def persist() -> None:
        temporary = manifest.with_suffix(".tmp")
        temporary.write_text(json.dumps(saved))
        temporary.replace(manifest)

    def record(name: str) -> None:
        saved["script"].append(name)
        persist()

    ec2 = boto3.client("ec2", region_name=REGION)
    elb = boto3.client("elbv2", region_name=REGION)
    disks = {v for v in saved["terraform"].values() if v.startswith("vol-")}
    if command == "record":
        found = inventory(json.load(sys.stdin), destroy=False)
        saved["terraform"].update(found)
        persist()
        for address, resource in sorted(found.items()):
            print(address, resource)
    elif command == "plant":
        if not saved["terraform"]:
            sys.exit("lab: missing provisioning inventory")
        plant(ec2, record)
    elif command == "preview":
        planned = inventory(json.load(sys.stdin), destroy=True)
        if not manifest.exists() or not planned.items() <= saved["terraform"].items():
            sys.exit("lab: missing or mismatched provisioning inventory")
        for address, resource in sorted(planned.items()):
            print(address, resource)
    elif command == "status":
        for kind, name in left(ec2, elb, disks):
            print(f"{kind:<24} {name}")
    elif command == "clean":
        if not manifest.exists():
            sys.exit("lab: missing provisioning inventory")
        recovery = recorded_recovery(account, disks, DIRECTORY / "lab.db")
        clean(ec2, elb, disks, set(saved["script"]), recovery, account, input)
    else:
        planted, scan = (json.loads(Path(name).read_text(encoding="utf-8")) for name in files)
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
