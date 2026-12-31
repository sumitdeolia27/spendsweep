"""The lab's own code, on the mock. The Terraform files need Terraform and are checked by it."""

import json
import runpy
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import boto3
import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parent.parent
LAB = runpy.run_path(str(ROOT / "scripts" / "lab.py"))
REGION = LAB["REGION"]
ACCOUNT = "123456789012"
IDENTIFIER = "a" * 32
LAB["scope"](ACCOUNT, IDENTIFIER, ACCOUNT)


@pytest.mark.parametrize("name", ["scanner", "fixer"])
def test_role_policies_are_the_ones_in_the_spec(name: str) -> None:
    spec = (ROOT / "SPEC.md").read_text(encoding="utf-8")
    start = {"scanner": "\nScanner:\n\n```json\n", "fixer": "before they act):\n\n```json\n"}
    policy = json.loads((ROOT / "infra" / "roles" / f"{name}.json").read_text(encoding="utf-8"))
    assert policy == json.loads(spec.split(start[name])[1].split("```")[0])


def test_every_planted_thing_is_in_the_terraform_output() -> None:
    main = (ROOT / "infra" / "lab" / "main.tf").read_text(encoding="utf-8")
    output = main.split('output "planted"')[1]
    by_script = {"leftover-snapshot", "image-snapshot"}
    for name in {*LAB["WASTE"], *LAB["COSTLY"], *LAB["LOOK_ALIKES"]} - by_script:
        assert f" {name} " in output


@pytest.fixture
def clients() -> Iterator[tuple[Any, Any]]:
    with mock_aws():
        yield boto3.client("ec2", region_name=REGION), boto3.client("elbv2", region_name=REGION)


def _disk(ec2: Any, tags: dict[str, str]) -> str:
    pairs = [{"Key": k, "Value": v} for k, v in tags.items()]
    volume_id: str = ec2.create_volume(
        AvailabilityZone=f"{REGION}a",
        Size=1,
        TagSpecifications=[{"ResourceType": "volume", "Tags": pairs}] if pairs else [],
    )["VolumeId"]
    return volume_id


def _backup(ec2: Any, disk: str) -> str:
    tags = [{"Key": LAB["BACKUP_TAG"], "Value": disk}]
    snapshot_id: str = ec2.create_snapshot(
        VolumeId=disk, TagSpecifications=[{"ResourceType": "snapshot", "Tags": tags}]
    )["SnapshotId"]
    return snapshot_id


def test_plant_twice_makes_things_once(clients: tuple[Any, Any]) -> None:
    ec2, _ = clients
    LAB["plant"](ec2, lambda _: None)
    first = LAB["snapshots"](ec2)
    LAB["plant"](ec2, lambda _: None)
    assert LAB["snapshots"](ec2) == first
    assert first.keys() == {"leftover-snapshot", "image-snapshot"}
    assert ec2.describe_volumes()["Volumes"] == []


def test_clean_removes_the_lab_and_nothing_else(
    clients: tuple[Any, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    ec2, elb = clients
    known: set[str] = set()
    LAB["plant"](ec2, known.add)
    # Moto ignores RegisterImage.TagSpecifications. Reproduce AWS's creation tags.
    image = next(name for name in known if name.startswith("ami-"))
    ec2.create_tags(Resources=[image], Tags=LAB["_tagged"]("image", "lab-image")[0]["Tags"])
    fixed = _disk(ec2, LAB["LAB"])
    backup = _backup(ec2, fixed)
    ec2.delete_volume(VolumeId=fixed)
    restored = _disk(ec2, LAB["LAB"])
    mine = _disk(ec2, {"project": "something-else"})
    my_backup = _backup(ec2, mine)

    disks = {fixed, restored}
    still = LAB["left"](ec2, elb, disks)
    assert ("backup", backup) in still
    assert ("volume", restored) in still
    assert my_backup not in {name for _, name in still}

    with pytest.raises(SystemExit, match="unrecorded"):
        LAB["clean"](ec2, elb, disks, set(), {}, ACCOUNT, input, 0)
    known.add(restored)
    with pytest.raises(SystemExit, match="unrecorded backup"):
        LAB["clean"](ec2, elb, disks, known, {}, ACCOUNT, input, 0)
    with pytest.raises(SystemExit, match="cancelled"):
        LAB["clean"](ec2, elb, disks, known, {backup: fixed}, ACCOUNT, lambda _: "no", 0)
    assert LAB["left"](ec2, elb, disks) == still
    LAB["clean"](
        ec2,
        elb,
        disks,
        known,
        {backup: fixed},
        ACCOUNT,
        lambda _: f"clean {ACCOUNT} {IDENTIFIER} 5",
        0,
    )
    assert LAB["left"](ec2, elb, disks) == []
    assert [v["VolumeId"] for v in ec2.describe_volumes()["Volumes"]] == [mine]
    assert my_backup in capsys.readouterr().out
    ec2.describe_snapshots(SnapshotIds=[my_backup])  # raises if it is gone


@pytest.mark.parametrize(("state", "listed"), [("delete-complete", False), ("available", True)])
def test_an_endpoint_counts_by_its_state_and_not_by_its_tags(state: str, listed: bool) -> None:
    tag = {"Key": "spendsweep-lab-id", "Value": IDENTIFIER}
    answers = {
        "describe_tags": {
            "Tags": [
                {**tag, "ResourceType": LAB["ENDPOINT"], "ResourceId": "eice-1"},
                {**tag, "ResourceType": "security-group-rule", "ResourceId": "sgr-1"},
            ]
        },
        "describe_instance_connect_endpoints": {
            "InstanceConnectEndpoints": [{"InstanceConnectEndpointId": "eice-1", "State": state}]
        },
    }

    class Aws:
        """Moto has no endpoints. Everything that is not listed above is empty."""

        def get_paginator(self, name: str) -> Any:
            page = defaultdict(list, answers.get(name, {}))
            return SimpleNamespace(paginate=lambda **_: [page])

    expected = [(LAB["ENDPOINT"], "eice-1")] if listed else []
    assert LAB["left"](Aws(), Aws(), set()) == expected


def test_clean_says_what_it_could_not_remove(clients: tuple[Any, Any]) -> None:
    ec2, elb = clients
    ec2.allocate_address(
        Domain="vpc",
        TagSpecifications=[
            {
                "ResourceType": "elastic-ip",
                "Tags": [{"Key": k, "Value": v} for k, v in LAB["LAB"].items()],
            }
        ],
    )
    with pytest.raises(SystemExit, match="STILL THERE"):
        LAB["clean"](ec2, elb, set(), set(), {}, ACCOUNT, input, 0)


def _scan(findings: dict[str, str], unknown: dict[str, str], status: str = "ok") -> dict[str, Any]:
    return {
        "started_at": "2026-12-29T12:00:00+00:00",
        "price_source": "test",
        "checks": [{"rule_id": "EC2-002", "unknown": unknown, "status": status}],
        "findings": [
            {"rule_id": rule, "resource_id": name, "monthly_usd": "0.73"}
            for name, rule in findings.items()
        ],
    }


def test_report_counts_hits_misses_and_false_alarms() -> None:
    planted = {name: f"id-{name}" for name in {**LAB["WASTE"], **LAB["LOOK_ALIKES"]}}
    right = {f"id-{name}": item.rule for name, item in LAB["WASTE"].items()}

    text, good = LAB["report"](planted, _scan(right | {"id-other": "EBS-001"}, {}))
    assert good
    assert "6 of 6 planted problems found, 0 of 5 look-alikes flagged" in text
    assert "id-" not in text  # the repo is public

    del right["id-idle"]
    late = {"id-idle": "not enough data"}
    text, good = LAB["report"](planted, _scan(right | {"id-busy": "EC2-002"}, late))
    assert not good
    assert "5 of 6 planted problems found, 1 of 5 look-alikes flagged" in text
    assert "**missed** (not enough data)" in text
    assert "**flagged by EC2-002**" in text

    text, good = LAB["report"](planted, _scan({}, {}, "failed"))
    assert not good
    assert "These checks failed:** EC2-002" in text
    with pytest.raises(SystemExit, match="Build the lab again"):
        LAB["report"]({}, _scan({}, {}))


def test_lab_rejects_other_account_or_lab() -> None:
    with pytest.raises(SystemExit, match="wrong account"):
        LAB["scope"](ACCOUNT, IDENTIFIER, "111111111111")
    with pytest.raises(SystemExit, match="invalid identity"):
        LAB["scope"](ACCOUNT, "", ACCOUNT)
    resource = {
        "mode": "managed",
        "address": "aws_ebs_volume.test",
        "change": {
            "actions": ["delete"],
            "before": {
                "id": "vol-1",
                "tags_all": {"project": "spendsweep-lab", "spendsweep-lab-id": "b" * 32},
            },
        },
    }
    with pytest.raises(SystemExit, match="foreign"):
        LAB["inventory"]({"resource_changes": [resource]}, destroy=True)
