"""Every guard, backup and undo, against moto. A refused fix must send no changing call."""

import runpy
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto import mock_aws
from typer.testing import CliRunner

from spendsweep.cli import app
from spendsweep.config import FixLimits, Settings, Thresholds
from spendsweep.engine import Scan, run_checks
from spendsweep.fix.actions import (
    BACKUP_TAG,
    EXPIRES_TAG,
    ChangeError,
    Changer,
    UnfinishedError,
)
from spendsweep.fix.guard import Account, Fixer, RefusedError, UnclearError, choose_finding
from spendsweep.fix.undo import Undoer, find_backups, prune
from spendsweep.inventory import AwsInventory
from spendsweep.prices import built_in_prices
from spendsweep.rules import ALL_RULES
from spendsweep.rules.base import Finding, Fix
from spendsweep.store import Action, Store, StoreError, only_one_fixer
from tests.fakes import REGION

ROOT = Path(__file__).parent.parent
SEED = runpy.run_path(str(ROOT / "scripts" / "seed_mock.py"))
ACCOUNT = "123456789012"
LAB = Settings(
    regions=(REGION,),
    allowed_account_ids=(ACCOUNT,),
    lab=True,
    fixer_role_arn=f"arn:aws:iam::{ACCOUNT}:role/spendsweep-fixer",
    thresholds=Thresholds(
        unattached_days=0, stopped_days=0, snapshot_days=0, idle_hours=1, nat_hours=1, lb_days=0
    ),
)
OPTED_IN = {"spendsweep-fix": "allow"}


class World:
    """A mock account, a database, and a record of every changing call SpendSweep sends."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self.settings = LAB
        self.account = Account(
            ACCOUNT, "arn:aws:sts::123456789012:assumed-role/spendsweep-fixer/spendsweep"
        )
        self.offset = timedelta(0)
        self.said: list[str] = []
        self.changes: list[str] = []
        self.on_change: Callable[[str], None] = lambda _operation: None
        self.ec2 = boto3.client("ec2", region_name=REGION)  # the test's own; not recorded
        self.changer_class: type[Changer] = Changer

    def client(self, service: str) -> Any:
        client = boto3.client(service, region_name=REGION)
        client.meta.events.register("provide-client-params", self._record)
        return client

    def _record(self, params: dict[str, Any], model: Any, **_: Any) -> None:
        if model.name.startswith(("Describe", "Get")) or params.get("DryRun"):
            return
        self.on_change(model.name)
        self.changes.append(model.name)

    def now(self) -> datetime:
        return datetime.now(UTC) + self.offset

    def disk(
        self, size: int = 8, kind: str = "gp3", tags: dict[str, str] | None = None, **more: Any
    ) -> str:
        pairs = OPTED_IN if tags is None else tags
        volume_id: str = self.ec2.create_volume(
            AvailabilityZone=f"{REGION}a",
            Size=size,
            Encrypted=more.pop("Encrypted", True),
            VolumeType=kind,
            TagSpecifications=[
                {
                    "ResourceType": "volume",
                    "Tags": [{"Key": k, "Value": v} for k, v in {"Name": "x", **pairs}.items()],
                }
            ],
            **more,
        )["VolumeId"]
        return volume_id

    def server(self) -> str:
        found: str = SEED["_server"](self.ec2, "busy", OPTED_IN)
        return found

    def attach(self, disk: str) -> None:
        self.server()
        SEED["attach"](self.ec2, disk)

    def volume(self, volume_id: str) -> Any:
        return self.ec2.describe_volumes(VolumeIds=[volume_id])["Volumes"][0]

    def exists(self, volume_id: str) -> bool:
        return volume_id in [v["VolumeId"] for v in self.ec2.describe_volumes()["Volumes"]]

    def scan(self, *rules: str) -> Scan:
        inventory = AwsInventory(self.client, REGION)
        checks, findings = run_checks(
            [rule for rule in ALL_RULES if rule.id in rules],
            {REGION: inventory},
            self.settings.thresholds,
            built_in_prices(),
            self.now(),
        )
        scan = Scan(
            ACCOUNT, [REGION], self.now(), checks, findings, "test", True, id=f"s{self.now()}"
        )
        self.store.start_scan(scan.id, scan.account_id, scan.started_at, {})
        self.store.finish_scan(scan, self.now())
        saved = self.store.load_scan(scan.id)
        assert saved is not None
        return saved  # what `fix` sees: read back from the database

    def changer(self) -> Changer:
        return self.changer_class(self.client("ec2"), sleep=lambda _seconds: None)

    def fixer(self) -> Fixer:
        return Fixer(
            account=self.account,
            settings=self.settings,
            store=self.store,
            prices=built_in_prices(),
            changer=self.changer(),
            fresh_inventory=lambda only: AwsInventory(self.client, REGION, only),
            clock=self.now,
            say=self.said.append,
        )

    def undoer(self) -> Undoer:
        return Undoer(
            account=self.account,
            settings=self.settings,
            store=self.store,
            changer=self.changer(),
            clock=self.now,
            say=self.said.append,
        )

    def apply(self, scan: Scan, resource_id: str, typed: str | None = None) -> Action:
        finding = choose_finding(scan, resource_id, None)
        return self.fixer().apply(scan, finding, lambda: typed or resource_id)

    def undo(self, action: Action) -> str:
        return self.undoer().apply(self.saved(action), ACCOUNT, lambda: action.resource_id)

    def saved(self, action: Action) -> Action:
        found = self.store.action(action.id)
        assert found is not None
        return found[0]

    def last_record(self) -> tuple[str, str | None]:
        (action, _) = self.store._actions("1 = 1")[-1]
        return action.status, action.reason


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    with mock_aws(), Store(tmp_path / "test.db") as store:
        yield World(store)


def refused(world: World, scan: Scan, resource_id: str, message: str, **more: Any) -> None:
    """Refused with this reason, written down, and nothing was sent."""
    with pytest.raises(RefusedError, match=message):
        world.apply(scan, resource_id, **more)
    assert world.changes == []
    status, reason = world.last_record()
    assert status == "blocked"
    assert reason


# The guards


def test_guard_1_report_only_checks_never_act(world: World) -> None:
    disk = world.disk()
    scan = world.scan("EBS-001")
    report_only = replace(scan, findings=[scan.findings[0].model_copy(update={"fix": None})])
    refused(world, report_only, disk, "only reports")


def test_guard_2_account_must_be_listed(world: World) -> None:
    disk = world.disk()
    scan = world.scan("EBS-001")
    world.settings = LAB.model_copy(update={"allowed_account_ids": ()})
    refused(world, scan, disk, "not in allowed_account_ids")


def test_guard_2_scan_must_be_of_this_account(world: World) -> None:
    disk = world.disk()
    refused(world, replace(world.scan("EBS-001"), account_id="999"), disk, "another account")


def test_guard_3_scan_must_be_fresh(world: World) -> None:
    disk = world.disk()
    scan = world.scan("EBS-001")
    finding = scan.findings[0]
    world.offset = timedelta(hours=23, minutes=59)
    world.fixer().dry_run(scan, finding)
    world.offset = timedelta(hours=24)
    refused(world, scan, disk, "more than 24 hours old")


def test_guard_4_limit_per_day(world: World) -> None:
    world.settings = LAB.model_copy(update={"fix": FixLimits(max_fixes_per_day=1)})
    first, second = world.disk(), world.disk()
    scan = world.scan("EBS-001")
    with pytest.raises(RefusedError):
        world.apply(scan, first, typed="wrong")  # a refusal does not use up the limit
    assert world.apply(scan, first).status == "verified"
    world.changes.clear()
    refused(world, scan, second, "1 fixes were applied in the last 24 hours")


def test_guard_5_disk_attached_after_the_scan(world: World) -> None:
    disk = world.disk()
    scan = world.scan("EBS-001")
    world.attach(disk)
    refused(world, scan, disk, "resource changed since the scan")
    assert world.exists(disk)


def test_guard_5_disk_changed_after_the_scan(world: World) -> None:
    disk = world.disk()
    scan = world.scan("EBS-001")
    world.ec2.modify_volume(VolumeId=disk, Size=20)
    refused(world, scan, disk, "changed since the scan; scan again")


def test_guard_5_resource_that_cannot_be_judged(world: World) -> None:
    server = world.server()
    metric = {"CPUUtilization": 1.0, "NetworkIn": 1.0, "NetworkOut": 1.0}
    cloudwatch = boto3.client("cloudwatch", region_name=REGION)
    SEED["_metric"](cloudwatch, "AWS/EC2", ("InstanceId", server), metric)
    scan = world.scan("EC2-002")
    world.offset = timedelta(hours=20)  # the planted metrics end after 6 hours
    refused(world, scan, server, "no longer be judged: not enough data")


@pytest.mark.parametrize("tags", [{}, {"spendsweep-fix": "no"}])
def test_guard_6_needs_the_opt_in_tag(world: World, tags: dict[str, str]) -> None:
    disk = world.disk(tags=tags)
    refused(world, world.scan("EBS-001"), disk, "does not have the tag spendsweep-fix=allow")


def test_guard_6_reads_the_tag_live(world: World) -> None:
    disk = world.disk()
    scan = world.scan("EBS-001")
    world.ec2.delete_tags(Resources=[disk], Tags=[{"Key": "spendsweep-fix"}])
    refused(world, scan, disk, "does not have the tag")


@pytest.mark.parametrize("blocked", ["send", "create_backup"])
def test_guard_7_aws_would_refuse(world: World, blocked: str) -> None:
    def no(self: Changer, *_: Any, **__: Any) -> None:
        raise ChangeError("call: UnauthorizedOperation")

    world.changer_class = type("NoPermission", (Changer,), {blocked: no})
    disk = world.disk()
    refused(world, world.scan("EBS-001"), disk, "AWS would refuse this: call: Unauthorized")


def test_guard_8_dry_run_changes_nothing(world: World) -> None:
    disk = world.disk(100)
    scan = world.scan("EBS-001")
    world.fixer().dry_run(scan, scan.findings[0])
    assert world.changes == []
    assert world.exists(disk)
    text = "\n".join(world.said)
    assert "Saves $9.12 a month. The backup costs up to $5.00 a month" in text


def test_unencrypted_disk_is_reported_but_never_deleted(world: World) -> None:
    disk = world.disk(Encrypted=False)
    scan = world.scan("EBS-001")
    assert [f.resource_id for f in scan.findings] == [disk]
    refused(world, scan, disk, "the disk must be encrypted")
    assert world.exists(disk)


@pytest.mark.parametrize("typed", ["yes", "vol-", " "])
def test_guard_9_wrong_id_typed(world: World, typed: str) -> None:
    disk = world.disk()
    refused(world, world.scan("EBS-001"), disk, "typed ID does not match", typed=typed)


def test_guard_10_plan_is_saved_before_the_first_change(world: World) -> None:
    disk = world.disk()
    scan = world.scan("EBS-001")
    seen: list[tuple[str, str]] = []
    world.on_change = lambda operation: seen.append((operation, world.last_record()[0]))
    world.apply(scan, disk)
    assert seen == [
        ("CreateSnapshot", "planned"),
        ("CreateVolume", "planned"),
        ("DeleteVolume", "planned"),
        ("DeleteVolume", "backed_up"),
    ]


@pytest.mark.parametrize(
    ("answer", "message"), [(None, "not finished in time"), (False, "not usable")]
)
def test_guard_11_no_backup_no_delete(world: World, answer: bool | None, message: str) -> None:
    class NoBackup(Changer):
        def backup_is_complete(self, snapshot_id: str, size_gb: int) -> bool | None:
            return answer

    world.changer_class = NoBackup
    disk = world.disk()
    with pytest.raises(RefusedError, match=message):
        world.apply(world.scan("EBS-001"), disk)
    assert world.changes == ["CreateSnapshot"]
    assert world.exists(disk)
    assert world.last_record()[0] == "failed"


def test_guard_11_checks_the_size(world: World) -> None:
    disk = world.disk(8)
    snapshot = world.ec2.create_snapshot(VolumeId=disk)["SnapshotId"]
    assert world.changer().backup_is_complete(snapshot, 8) is True
    assert world.changer().backup_is_complete(snapshot, 9) is False


def test_guard_12_disk_changed_during_the_backup(world: World) -> None:
    class SlowBackup(Changer):
        def backup_is_complete(self, snapshot_id: str, size_gb: int) -> bool | None:
            world.attach(disk)
            return True

    world.changer_class = SlowBackup
    disk = world.disk()
    with pytest.raises(RefusedError, match=r"changed since the scan\. The backup snap-"):
        world.apply(world.scan("EBS-001"), disk)
    assert world.changes == ["CreateSnapshot"]
    assert world.exists(disk)


# Which fix


def test_two_possible_fixes_need_a_choice(world: World) -> None:
    disk = world.disk(100, "gp2")
    scan = world.scan("EBS-001", "EBS-002")
    with pytest.raises(UnclearError, match=r"--rule EBS-001 .* --rule EBS-002"):
        choose_finding(scan, disk, None)
    assert choose_finding(scan, disk, "EBS-002").fix is Fix.TO_GP3
    with pytest.raises(UnclearError, match="not found"):
        choose_finding(scan, "vol-none", None)


# Fixing and undoing


@pytest.mark.parametrize(
    ("kind", "speed"),
    [
        ("gp3", {}),
        ("gp3", {"Iops": 4000, "Throughput": 250}),
        ("io2", {"Iops": 500}),
        ("gp2", {}),
    ],
)
def test_deleted_disk_comes_back_the_same(world: World, kind: str, speed: dict[str, int]) -> None:
    disk = world.disk(12, kind, {**OPTED_IN, "team": "web"}, **speed)
    before = world.volume(disk)

    action = world.apply(world.scan("EBS-001"), disk)
    assert action.status == "verified"
    assert not world.exists(disk)

    after = world.volume(world.undo(action))
    assert after["VolumeId"] != disk
    for name in ("Size", "VolumeType", "AvailabilityZone", "Iops", "Throughput"):
        assert after.get(name) == before.get(name), name

    def tags(volume: Any) -> dict[str, str]:
        return {tag["Key"]: tag["Value"] for tag in volume["Tags"]}

    assert tags(after) == tags(before)
    assert world.saved(action).status == "undone"


def test_backup_carries_both_tags(world: World) -> None:
    disk = world.disk()
    action = world.apply(world.scan("EBS-001"), disk)
    (snapshot,) = world.ec2.describe_snapshots(SnapshotIds=[action.undo["backup"]])["Snapshots"]
    tags = {tag["Key"]: tag["Value"] for tag in snapshot["Tags"]}
    expires = (world.now() + timedelta(days=14)).date().isoformat()
    assert tags == {BACKUP_TAG: disk, EXPIRES_TAG: expires}


def test_same_fix_twice_makes_one_change(world: World) -> None:
    disk = world.disk()
    scan = world.scan("EBS-001")
    world.apply(scan, disk)
    assert world.changes == ["CreateSnapshot", "CreateVolume", "DeleteVolume", "DeleteVolume"]
    with pytest.raises(RefusedError):
        world.apply(scan, disk)
    assert world.changes == ["CreateSnapshot", "CreateVolume", "DeleteVolume", "DeleteVolume"]


def test_undo_twice_makes_one_disk(world: World) -> None:
    disk = world.disk()
    action = world.apply(world.scan("EBS-001"), disk)
    world.undo(action)
    with pytest.raises(RefusedError, match="already undone"):
        world.undo(action)
    assert world.changes.count("CreateVolume") == 2


def test_undo_without_its_backup_is_refused(world: World) -> None:
    disk = world.disk()
    action = world.apply(world.scan("EBS-001"), disk)
    world.ec2.delete_snapshot(SnapshotId=action.undo["backup"])
    with pytest.raises(RefusedError, match="is gone"):
        world.undo(action)


def test_undo_needs_the_right_id_and_account(world: World) -> None:
    disk = world.disk()
    action = world.apply(world.scan("EBS-001"), disk)
    world.changes.clear()
    with pytest.raises(RefusedError, match="typed ID"):
        world.undoer().apply(action, ACCOUNT, lambda: "yes")
    with pytest.raises(RefusedError, match="another account"):
        world.undoer().apply(action, "999", lambda: disk)
    world.settings = LAB.model_copy(update={"allowed_account_ids": ()})
    with pytest.raises(RefusedError, match="allowed_account_ids"):
        world.undo(action)
    assert world.changes == []


def test_gp2_to_gp3_and_back(world: World) -> None:
    disk = world.disk(500, "gp2")
    world.attach(disk)
    action = world.apply(world.scan("EBS-002"), disk)
    assert action.status == "verified"
    changed = world.volume(disk)
    assert (changed["VolumeType"], changed["Iops"], changed["Throughput"]) == ("gp3", 3000, 250)
    assert world.undo(action) == disk
    assert world.volume(disk)["VolumeType"] == "gp2"


def test_stop_and_start(world: World) -> None:
    server = world.server()
    metric = {"CPUUtilization": 1.0, "NetworkIn": 1.0, "NetworkOut": 1.0}
    cloudwatch = boto3.client("cloudwatch", region_name=REGION)
    SEED["_metric"](cloudwatch, "AWS/EC2", ("InstanceId", server), metric)

    def state() -> str:
        found = world.ec2.describe_instances(InstanceIds=[server])["Reservations"][0]
        name: str = found["Instances"][0]["State"]["Name"]
        return name

    action = world.apply(world.scan("EC2-002"), server)
    assert (action.status, state()) == ("verified", "stopped")
    world.undo(action)
    assert state() == "running"


def test_released_address_is_written_down_but_not_promised(world: World) -> None:
    address = SEED["_address"](world.ec2, "x", OPTED_IN)
    scan = world.scan("NET-001")
    ip = scan.findings[0].facts["public_ip"]
    action = world.apply(scan, address)
    assert action.status == "verified"
    assert not world.ec2.describe_addresses()["Addresses"]
    with pytest.raises(RefusedError, match=f"allocate-address --domain vpc --address {ip}"):
        world.undo(action)


def test_change_that_aws_refuses_at_the_last_moment_is_failed(world: World) -> None:
    class LateRefusal(Changer):
        def send(self, fix: Fix, resource_id: str, undo: Any, *, dry_run: bool) -> None:
            if not dry_run:
                raise ChangeError("delete_volume: VolumeInUse")
            super().send(fix, resource_id, undo, dry_run=True)

    world.changer_class = LateRefusal
    disk = world.disk()
    action = world.apply(world.scan("EBS-001"), disk)
    assert (action.status, action.reason) == ("failed", "delete_volume: VolumeInUse")


# A program that stopped halfway


def interrupted(world: World, finding: Finding, status: str, undo: dict[str, Any]) -> Action:
    scan = world.store.load_scan()
    assert scan is not None
    action = world.fixer()._new_action(scan, finding, status, undo)
    world.store.add_action(action)
    return action


def test_stopped_before_the_change(world: World) -> None:
    disk = world.disk()
    finding = world.scan("EBS-001").findings[0]
    action = interrupted(world, finding, "backed_up", {"backup": "snap-1"})
    world.fixer().finish_earlier_actions(REGION)
    assert world.saved(action).status == "failed"
    assert "snap-1 stays until it expires" in world.said[-1]
    assert world.exists(disk)
    assert world.changes == []


@pytest.mark.parametrize(("deleted", "status"), [(True, "verified"), (False, "failed")])
def test_stopped_after_the_change_was_sent(world: World, deleted: bool, status: str) -> None:
    disk = world.disk()
    finding = world.scan("EBS-001").findings[0]
    action = interrupted(
        world,
        finding,
        "backed_up",
        {"backup": "snap-1", "sent_at": "2026-12-29T00:00:00.000000+00:00"},
    )
    if deleted:
        world.ec2.delete_volume(VolumeId=disk)
    world.fixer().finish_earlier_actions(REGION)
    assert world.saved(action).status == status
    assert world.changes == []


def test_nothing_new_starts_while_aws_is_still_busy(world: World) -> None:
    class Busy(Changer):
        def is_done(self, fix: Fix, resource_id: str) -> bool | None:
            return None

    world.disk()
    finding = world.scan("EBS-001").findings[0]
    interrupted(world, finding, "applied", {"sent_at": "2026-12-29T00:00:00.000000+00:00"})
    world.changer_class = Busy
    with pytest.raises(RefusedError, match="not finished yet"):
        world.fixer().finish_earlier_actions(REGION)


def test_interrupted_undo_uses_the_disk_it_already_made(world: World) -> None:
    disk = world.disk()
    action = world.apply(world.scan("EBS-001"), disk)
    made = world.changer().restore_volume(action.id, action.undo, dry_run=False)
    world.changes.clear()
    world.store.update_action(replace(action, undo={**action.undo, "restored": made}), world.now())
    assert world.undo(action) == made
    assert "CreateVolume" not in world.changes


def test_only_one_fix_at_a_time(tmp_path: Path) -> None:
    # The lock belongs to a process, so a second process has to try it.
    import subprocess
    import sys

    database = tmp_path / "x.db"
    code = (
        "import sys; from pathlib import Path; from spendsweep.store import *\n"
        "try:\n  with only_one_fixer(Path(sys.argv[1])): print('free')\n"
        "except StoreError: print('taken')"
    )

    def second() -> str:
        done = subprocess.run(  # noqa: S603 - our own code
            [sys.executable, "-c", code, str(database)], capture_output=True, text=True, check=True
        )
        return done.stdout.strip()

    with only_one_fixer(database):
        assert second() == "taken"
    assert second() == "free"
    assert issubclass(StoreError, Exception)


# Gaps found by the safety review


def test_disk_used_and_let_go_during_the_backup(world: World) -> None:
    class Used(Changer):
        polls = 0

        def backup_is_complete(self, snapshot_id: str, size_gb: int) -> bool | None:
            self.polls += 1
            if self.polls == 1:
                world.attach(disk)
                return None  # still backing up
            return True

        def volume(self, volume_id: str) -> Any:
            found = super().volume(volume_id)
            if self.polls == 1:
                SEED["detach"](world.ec2, disk)  # free again right after this look
            return found

    world.changer_class = Used
    disk = world.disk()
    with pytest.raises(RefusedError, match="used while its backup was being made"):
        world.apply(world.scan("EBS-001"), disk)
    assert world.changes == ["CreateSnapshot"]
    assert world.exists(disk)


def test_lost_reply_and_old_state_still_end_as_verified(world: World) -> None:
    """AWS made the change, but the reply was lost and the first look shows the old state."""

    class LostReply(Changer):
        looks = 0

        def send(self, fix: Fix, resource_id: str, undo: Any, *, dry_run: bool) -> None:
            super().send(fix, resource_id, undo, dry_run=dry_run)
            raise ChangeError("delete_volume: connection was closed")

        def is_done(self, fix: Fix, resource_id: str) -> bool | None:
            self.looks += 1
            return False if self.looks == 1 else super().is_done(fix, resource_id)

    world.changer_class = LostReply
    disk = world.disk()
    scan = world.scan("EBS-001")
    assert world.apply(scan, disk).status == "verified"
    assert not world.exists(disk)


def test_failed_restore_can_be_tried_again(world: World) -> None:
    """EC2 can accept a restore and then drop the disk. The same token would return it again."""
    tokens: list[str] = []

    class Tokens(Changer):
        def restore_volume(self, token: str, undo: Any, *, dry_run: bool) -> str:
            if not dry_run:
                tokens.append(token)
            made = super().restore_volume(token, undo, dry_run=dry_run)
            if len(tokens) == 1:
                world.ec2.delete_volume(VolumeId=made)
            return made

    disk = world.disk()
    action = world.apply(world.scan("EBS-001"), disk)
    world.changer_class = Tokens
    with pytest.raises(UnfinishedError, match="is not ready"):
        world.undo(action)
    assert world.saved(action).status == "verified"
    assert world.exists(world.undo(action))
    assert tokens == [f"{action.id}-1", f"{action.id}-2"]


def test_restored_disk_already_in_use_is_not_made_twice(world: World) -> None:
    disk = world.disk()
    action = world.apply(world.scan("EBS-001"), disk)
    made = world.changer().restore_volume(action.id, action.undo, dry_run=False)
    world.changes.clear()
    world.attach(made)
    world.store.update_action(replace(action, undo={**action.undo, "restored": made}), world.now())
    assert world.undo(action) == made
    assert "CreateVolume" not in world.changes


def stopped_server(world: World) -> Action:
    server = world.server()
    metric = {"CPUUtilization": 1.0, "NetworkIn": 1.0, "NetworkOut": 1.0}
    cloudwatch = boto3.client("cloudwatch", region_name=REGION)
    SEED["_metric"](cloudwatch, "AWS/EC2", ("InstanceId", server), metric)
    return world.apply(world.scan("EC2-002"), server)


def test_undo_that_arrived_is_not_sent_again(world: World) -> None:
    action = stopped_server(world)
    world.store.update_action(replace(action, undo={"undo_sent": True}), world.now())
    world.ec2.start_instances(InstanceIds=[action.resource_id])
    world.changes.clear()
    assert world.undo(action) == action.resource_id
    assert world.changes == []
    assert world.saved(action).status == "undone"


def test_starting_a_server_needs_the_opt_in_tag(world: World) -> None:
    action = stopped_server(world)
    world.ec2.delete_tags(Resources=[action.resource_id], Tags=[{"Key": "spendsweep-fix"}])
    world.changes.clear()
    with pytest.raises(RefusedError, match="does not have the tag"):
        world.undo(action)
    assert world.changes == []
    assert world.last_record()[0] == "blocked"  # refused undos are written down too


def test_daily_limit_counts_from_the_moment_of_the_change(world: World) -> None:
    disk = world.disk()
    action = world.apply(world.scan("EBS-001"), disk)
    planned = action.created_at
    sent = planned + timedelta(hours=2)  # as after a two-hour backup
    undo = {**action.undo, "sent_at": sent.isoformat(timespec="microseconds")}
    world.store.update_action(replace(action, undo=undo), world.now())
    assert world.store.fixes_since(ACCOUNT, planned + timedelta(hours=1)) == 1
    assert world.store.fixes_since(ACCOUNT, sent) == 0


def test_stopped_while_asking_for_a_backup(world: World) -> None:
    world.disk()
    finding = world.scan("EBS-001").findings[0]
    interrupted(world, finding, "planned", {"backup_requested": True})
    world.fixer().finish_earlier_actions(REGION)
    assert "may have left a backup" in world.said[-1]


def test_one_stuck_backup_does_not_keep_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPENDSWEEP_DB", str(tmp_path / "x.db"))
    monkeypatch.setenv("SPENDSWEEP_CONFIG", str(ROOT / "spendsweep.lab.toml"))
    monkeypatch.setattr("spendsweep.cli._uses_mock", lambda: True)
    delete = Changer.delete_backup

    with mock_aws():
        ec2 = boto3.client("ec2", region_name=REGION)
        with Store(tmp_path / "x.db") as store:
            world = World(store)
            monkeypatch.setattr("spendsweep.cli._now", lambda: world.now() + timedelta(days=30))
            made = []
            for _ in range(2):
                disk = world.disk()
                made.append(world.apply(world.scan("EBS-001"), disk).undo["backup"])
            made.sort()

        def stuck(self: Changer, snapshot_id: str, *, dry_run: bool) -> None:
            if snapshot_id == made[0]:
                raise ChangeError("delete_snapshot: InvalidSnapshot.InUse")
            delete(self, snapshot_id, dry_run=dry_run)

        monkeypatch.setattr(Changer, "delete_backup", stuck)
        result = CliRunner().invoke(app, ["backups", "prune", "--apply"], input="delete 2\n")
        assert result.exit_code == 5, result.output
        assert "InvalidSnapshot.InUse" in result.output
        left = ec2.describe_snapshots(OwnerIds=["self"])["Snapshots"]
        assert [snapshot["SnapshotId"] for snapshot in left] == [made[0]]


def test_database_error_is_not_exit_1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: Any) -> None:
        raise sqlite3.OperationalError("disk is full")

    monkeypatch.setenv("SPENDSWEEP_DB", str(tmp_path / "x.db"))
    monkeypatch.setenv("SPENDSWEEP_CONFIG", str(ROOT / "spendsweep.lab.toml"))
    monkeypatch.setattr("spendsweep.cli._uses_mock", lambda: True)
    monkeypatch.setattr(Store, "action", broken)
    with mock_aws():
        result = CliRunner().invoke(app, ["undo", "x"])
    assert (result.exit_code, "disk is full" in result.output) == (3, True)


# Backups


def test_prune_takes_only_expired_backups_with_both_tags(world: World) -> None:
    disk = world.disk()
    today = date(2026, 12, 29)

    def snapshot(**tags: str) -> str:
        names = {"of": BACKUP_TAG, "expires": EXPIRES_TAG}
        made: str = world.ec2.create_snapshot(
            VolumeId=disk,
            TagSpecifications=[
                {
                    "ResourceType": "snapshot",
                    "Tags": [{"Key": names[k], "Value": v} for k, v in tags.items()],
                }
            ],
        )["SnapshotId"]
        return made

    expired = snapshot(of=disk, expires="2026-12-28")
    snapshot(of=disk, expires="2026-12-29")  # still valid today
    snapshot(of=disk)
    snapshot(expires="2026-12-01")  # not one of ours

    backups = find_backups(AwsInventory(world.client, REGION))
    assert len(backups) == 3
    assert [b.snapshot.id for b in backups if b.expired(today)] == [expired]

    changer = world.changer()
    for backup in backups:
        with pytest.raises(
            RefusedError,
            match="no unique backup record" if backup.expired(today) else "has not expired",
        ):
            prune(
                backup,
                changer,
                today,
                dry_run=False,
                store=world.store,
                account=world.account,
                settings=world.settings,
                region=REGION,
            )
    assert world.changes == []


@pytest.mark.parametrize("field", ["region", "owner", "source", "expiry", "role", "snapshot"])
def test_prune_rejects_mismatched_record(world: World, field: str) -> None:
    disk = world.disk()
    action = world.apply(world.scan("EBS-001"), disk)
    backup = find_backups(AwsInventory(world.client, REGION))[0]
    account = world.account
    settings = world.settings
    if field == "source":
        backup = replace(backup, source="vol-other")
    elif field == "owner":
        account = Account("111111111111", account.actor.replace(ACCOUNT, "111111111111"))
        settings = settings.model_copy(
            update={
                "allowed_account_ids": (account.id,),
                "fixer_role_arn": settings.fixer_role_arn.replace(ACCOUNT, account.id),
            }
        )
    elif field == "expiry":
        world.ec2.create_tags(
            Resources=[action.undo["backup"]], Tags=[{"Key": EXPIRES_TAG, "Value": "2000-01-01"}]
        )
    elif field == "role":
        account = replace(account, actor="unapproved")
    elif field == "snapshot":
        world.store.update_action(
            replace(action, undo={**action.undo, "backup": "snap-other"}), world.now()
        )
    world.changes.clear()
    with pytest.raises(RefusedError):
        prune(
            backup,
            world.changer(),
            date.max,
            dry_run=False,
            store=world.store,
            account=account,
            settings=settings,
            region="elsewhere" if field == "region" else REGION,
        )
    assert not world.changes


@pytest.mark.parametrize(
    "wrong",
    ["", "arn:aws:iam::123456789012:role/other", "arn:aws:iam::111111111111:role/spendsweep-fixer"],
)
def test_fixer_identity_required_for_apply_and_undo(world: World, wrong: str) -> None:
    action = stopped_server(world)
    disk = world.disk()
    world.settings = LAB.model_copy(update={"fixer_role_arn": wrong})
    world.changes.clear()
    refused(world, world.scan("EBS-001"), disk, "fixer")
    with pytest.raises(RefusedError, match="fixer"):
        world.undo(action)
    assert not world.changes


def test_failed_recovery_keeps_source(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    disk = world.disk()
    monkeypatch.setattr(Changer, "restored", lambda *args, **kwargs: False)
    with pytest.raises(RefusedError, match="encrypted recovery"):
        world.apply(world.scan("EBS-001"), disk)
    assert world.exists(disk)
    assert "DeleteVolume" not in world.changes


# One disk from scan to undo, with the real commands


def test_demo_by_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPENDSWEEP_DB", str(tmp_path / "demo.db"))
    monkeypatch.setenv("SPENDSWEEP_CONFIG", str(ROOT / "spendsweep.lab.toml"))
    monkeypatch.setattr("spendsweep.cli._uses_mock", lambda: True)

    def run(*args: str, typed: str = "") -> tuple[int, str]:
        result = CliRunner().invoke(app, list(args), input=typed)
        return result.exit_code, result.output

    with mock_aws():
        ec2 = boto3.client("ec2", region_name=REGION)
        disk = SEED["_disk"](ec2, "unattached", 8, "gp3", OPTED_IN)
        both = SEED["_disk"](ec2, "both", 10, "gp2", OPTED_IN)
        SEED["_server"](ec2, "busy", {})
        assert run("fix", disk)[0] == 2  # no scan yet
        assert run("scan")[0] == 0

        code, text = run("fix", both, "--apply", typed=f"{both}\n")
        assert (code, "--rule EBS-001" in text) == (2, True)

        code, text = run("fix", disk)
        assert (code, "Dry run: nothing was changed" in text) == (0, True)

        SEED["attach"](ec2, disk)
        code, text = run("fix", disk, "--apply", typed=f"{disk}\n")
        assert (code, "refused: " in text) == (5, True)

        SEED["detach"](ec2, disk)
        assert run("fix", disk, "--apply")[0] == 5  # nobody typed anything
        code, text = run("fix", disk, "--apply", typed=f"{disk}\n")
        assert code == 0, text
        action_id = text.split("spendsweep undo ")[1].split()[0]

        assert BACKUP_TAG not in run("backups", "list")[1]
        assert f"of {disk}" in run("backups", "list")[1]
        assert "No expired backups" in run("backups", "prune", "--apply")[1]

        assert run("undo", action_id)[0] == 0
        code, text = run("undo", action_id, "--apply", typed=f"{disk}\n")
        assert (code, "is back" in text) == (0, True)
        assert run("undo", action_id, "--apply", typed=f"{disk}\n")[0] == 5
        assert run("undo", "nothing")[0] == 2


@pytest.mark.parametrize("command", [["fix", "vol-test"], ["undo", "test"], ["backups", "prune"]])
def test_no_ambient_fixer_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    monkeypatch.setenv("SPENDSWEEP_DB", str(tmp_path / "ambient.db"))
    monkeypatch.setenv("SPENDSWEEP_CONFIG", str(ROOT / "spendsweep.toml"))
    monkeypatch.setattr("spendsweep.cli.Aws", lambda *_: pytest.fail("unexpected sign-in"))
    result = CliRunner().invoke(app, [*command, "--apply"])
    assert result.exit_code == 5
    assert "fixer_role_arn" in result.output


@pytest.mark.parametrize(
    "field,value",
    [
        ("Encrypted", False),
        ("OwnerId", "111111111111"),
        ("VolumeId", "vol-other"),
        ("KmsKeyId", "wrong-key"),
    ],
)
def test_source_kept_when_snapshot_cannot_be_verified(world: World, field: str, value: Any) -> None:
    class InvalidSnapshot(Changer):
        def snapshot(self, snapshot_id: str) -> Any:
            return {**(super().snapshot(snapshot_id) or {}), field: value}

    world.changer_class = InvalidSnapshot
    disk = world.disk()
    with pytest.raises(RefusedError, match="backup identity"):
        world.apply(world.scan("EBS-001"), disk)
    assert world.exists(disk)
    assert world.changes == ["CreateSnapshot"]


# What must be true after every way in which the backup and the test restore can fail


class Killed(BaseException):
    """The program was stopped from outside."""


class _RestoreRefused(Changer):
    def restore_volume(self, token: str, undo: Any, *, dry_run: bool) -> str:
        if not dry_run:
            raise ChangeError("create_volume: Client.InvalidKMSKey.InvalidState")
        return super().restore_volume(token, undo, dry_run=True)


class _NeverReady(Changer):
    def restored(self, name: str, undo: Any, *, trial: bool) -> bool | None:
        return None


class _RemovalRefused(Changer):
    def remove_trial(self, volume_id: str) -> None:
        raise ChangeError("delete_volume: UnauthorizedOperation")


class _RemovalUnconfirmed(Changer):
    def remove_trial(self, volume_id: str) -> None:
        pass  # AWS said yes, but the disk stays


class _BackupPending(Changer):
    def backup_is_complete(self, snapshot_id: str, size_gb: int) -> bool | None:
        return None


@pytest.mark.parametrize(
    ("broken", "message", "calls", "trial_left"),
    [
        (_BackupPending, "not finished in time", ["CreateSnapshot"], False),
        (_RestoreRefused, "InvalidKMSKey", ["CreateSnapshot"], False),
        (_NeverReady, "could not verify", ["CreateSnapshot", "CreateVolume"], True),
        (_RemovalRefused, "Unauthorized", ["CreateSnapshot", "CreateVolume"], True),
        (_RemovalUnconfirmed, "could not confirm", ["CreateSnapshot", "CreateVolume"], True),
    ],
)
def test_source_and_backup_survive_a_failed_recovery_check(
    world: World, broken: type[Changer], message: str, calls: list[str], trial_left: bool
) -> None:
    world.changer_class = broken
    disk = world.disk()
    with pytest.raises(RefusedError, match=message) as error:
        world.apply(world.scan("EBS-001"), disk)
    assert world.changes == calls  # no DeleteVolume at all
    assert world.volume(disk)["State"] == "available"
    (action,) = world.store.actions_on(ACCOUNT, REGION, disk)
    assert action.status == "failed"
    assert world.changer().snapshot(action.undo["backup"])
    assert action.undo["backup"] in str(error.value)
    left = world.changer().disks_from(action.undo["backup"])
    assert bool(left) is trial_left
    for name in left:
        assert f"({name}) may still exist and cost money" in str(error.value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("Encrypted", False),
        ("KmsKeyId", "another-key"),
        ("KmsKeyId", None),
        ("Size", 9),
        ("SnapshotId", "snap-other"),
        ("AvailabilityZone", "ap-south-1b"),
        ("State", "error"),
    ],
)
def test_source_kept_when_the_test_restore_is_wrong(world: World, field: str, value: Any) -> None:
    class WrongTrial(Changer):
        def volume(self, volume_id: str) -> Any:
            found = super().volume(volume_id)
            return {**found, field: value} if found and volume_id != disk else found

    world.changer_class = WrongTrial
    disk = world.disk()
    with pytest.raises(RefusedError, match="could not verify encrypted recovery"):
        world.apply(world.scan("EBS-001"), disk)
    assert world.changes == ["CreateSnapshot", "CreateVolume"]
    assert world.exists(disk)


def test_disk_without_a_known_key_is_refused(world: World) -> None:
    class NoKey(Changer):
        def volume(self, volume_id: str) -> Any:
            return {k: v for k, v in (super().volume(volume_id) or {}).items() if k != "KmsKeyId"}

    world.changer_class = NoKey
    disk = world.disk()
    refused(world, world.scan("EBS-001"), disk, "identifiable KMS key")


def test_temporary_disk_is_gone_before_the_source_is_deleted(world: World) -> None:
    disk = world.disk()
    scan = world.scan("EBS-001")
    seen: list[tuple[str, int]] = []
    world.on_change = lambda name: seen.append((name, len(world.ec2.describe_volumes()["Volumes"])))
    action = world.apply(scan, disk)
    # Disks that exist just before each call: the source, plus the temporary one in between
    assert seen == [
        ("CreateSnapshot", 1),
        ("CreateVolume", 1),
        ("DeleteVolume", 2),
        ("DeleteVolume", 1),
    ]
    assert action.undo["trial_removed"]
    assert world.changer().snapshot(action.undo["backup"])  # the backup stays


@pytest.mark.parametrize("known", [True, False])
def test_killed_during_the_test_restore(world: World, known: bool) -> None:
    """The next run names the disk that was left, and no try makes another one."""

    class Dies(Changer):
        def restore_volume(self, token: str, undo: Any, *, dry_run: bool) -> str:
            made = super().restore_volume(token, undo, dry_run=dry_run)
            if not known and not dry_run:
                raise Killed  # AWS made the disk, but its ID was not saved
            return made

        def restored(self, name: str, undo: Any, *, trial: bool) -> bool | None:
            raise Killed

    disk = world.disk()
    scan = world.scan("EBS-001")
    world.changer_class = Dies
    with pytest.raises(Killed):
        world.apply(scan, disk)
    world.changer_class = Changer
    names = {v["VolumeId"] for v in world.ec2.describe_volumes()["Volumes"]}
    (left,) = names - {disk}

    world.fixer().finish_earlier_actions(REGION)
    assert "may still exist and cost money" in world.said[-1]
    assert (left in world.said[-1]) is known

    world.changes.clear()
    refused(world, scan, disk, f"an earlier try left {left}")
    world.ec2.delete_volume(VolumeId=left)
    assert world.apply(scan, disk).status == "verified"


def test_undo_never_makes_a_second_disk_beside_one_in_use(world: World) -> None:
    disk = world.disk()
    action = world.apply(world.scan("EBS-001"), disk)
    made = world.changer().restore_volume(f"{action.id}-1", action.undo, dry_run=False)
    world.store.update_action(replace(action, undo={**action.undo, "restored": made}), world.now())
    world.ec2.modify_volume(VolumeId=made, Size=20)  # somebody uses it already
    world.changes.clear()
    with pytest.raises(UnfinishedError, match="No second disk was made"):
        world.undo(action)
    assert world.changes == []
    assert world.exists(made)


def _prune(world: World, *, dry_run: bool = False) -> Action:
    (backup,) = find_backups(AwsInventory(world.client, REGION))
    return prune(
        backup,
        world.changer(),
        date.max,
        dry_run=dry_run,
        store=world.store,
        account=world.account,
        settings=world.settings,
        region=REGION,
    )


@pytest.mark.parametrize("missing", ["expires", "encrypted"])
def test_backup_of_an_older_version_is_kept_and_explained(world: World, missing: str) -> None:
    disk = world.disk()
    action = world.apply(world.scan("EBS-001"), disk)
    old = {k: v for k, v in action.undo.items() if k != missing}
    world.store.update_action(replace(action, undo=old), world.now())
    world.changes.clear()
    with pytest.raises(RefusedError, match=r"by hand: docs/runbook\.md"):
        world.undo(action)
    with pytest.raises(RefusedError, match="does not match the record"):
        _prune(world)
    assert world.changes == []


def test_prune_deletes_its_own_expired_backup_and_nothing_else(world: World) -> None:
    disk = world.disk()
    action = world.apply(world.scan("EBS-001"), disk)
    other = world.ec2.create_snapshot(VolumeId=world.disk())["SnapshotId"]
    world.changes.clear()
    _prune(world, dry_run=True)
    assert world.changes == []
    _prune(world)
    assert world.changes == ["DeleteSnapshot"]
    assert world.changer().snapshot(action.undo["backup"]) is None
    assert world.changer().snapshot(other)


@pytest.mark.parametrize("command", [["fix", "vol-1"], ["undo", "x"], ["backups", "prune"]])
@pytest.mark.parametrize("apply", [[], ["--apply"]])
@pytest.mark.parametrize(
    ("account", "arn", "message"),
    [
        ("111111111111", "assumed-role/spendsweep-fixer/spendsweep", "not in allowed_account_ids"),
        (ACCOUNT, "user/me", "does not match"),
        (ACCOUNT, "assumed-role/other/spendsweep", "does not match"),
        (ACCOUNT, "assumed-role/spendsweep-fixer/somebody", "does not match"),
    ],
)
def test_wrong_identity_stops_every_command_before_ec2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
    apply: list[str],
    account: str,
    arn: str,
    message: str,
) -> None:
    class Wrong:
        def __init__(self, _region: str, role_arn: str) -> None:
            assert role_arn == LAB.fixer_role_arn
            self.account_id = account
            self.arn = f"arn:aws:sts::{account}:{arn}"

        def client(self, *_: str) -> Any:
            pytest.fail("no AWS call may follow")

    monkeypatch.setenv("SPENDSWEEP_DB", str(tmp_path / "x.db"))
    monkeypatch.setenv("SPENDSWEEP_CONFIG", str(ROOT / "spendsweep.lab.toml"))
    monkeypatch.setattr("spendsweep.cli.Aws", Wrong)
    result = CliRunner().invoke(app, [*command, *apply])
    assert (result.exit_code, message in result.output) == (5, True), result.output
