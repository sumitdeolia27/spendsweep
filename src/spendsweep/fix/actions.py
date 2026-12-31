"""The calls that change AWS. Nothing here decides anything; guard.py and undo.py do."""

import time
from collections.abc import Callable, Mapping
from datetime import date
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from spendsweep.rules.base import Fix
from spendsweep.store import Action

BACKUP_TAG = "spendsweep-backup-of"
EXPIRES_TAG = "spendsweep-expires"

POLL_SECONDS = 5
BACKUP_WAIT_SECONDS = 2 * 60 * 60  # the first snapshot of a big disk is slow
CHANGE_WAIT_SECONDS = 15 * 60
# AWS may show the old state for a moment after it accepts a change.
STALE_READ_SECONDS = 60

# These types have a fixed speed, and AWS refuses an IOPS value for them.
_FIXED_SPEED = ("gp2", "st1", "sc1", "standard")


class ChangeError(Exception):
    """AWS refused a call or could not be reached."""


class UnfinishedError(Exception):
    """A change was sent to AWS, but it is not known to be finished."""


def _tags(tags: Mapping[str, str]) -> list[dict[str, str]]:
    return [{"Key": key, "Value": value} for key, value in tags.items()]


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code", "unknown error"))


class Changer:
    def __init__(self, ec2: Any, sleep: Callable[[float], None] = time.sleep) -> None:
        self._ec2 = ec2
        self._sleep = sleep

    # Asking AWS

    def _call(self, name: str, **params: Any) -> Any:
        try:
            return getattr(self._ec2, name)(**params)
        except ClientError as error:
            raise ChangeError(f"{name}: {_code(error)}") from error
        except BotoCoreError as error:
            raise ChangeError(f"{name}: {error}") from error

    def _find(self, name: str, key: str, missing: str, **params: Any) -> list[Any]:
        """Read by ID. A resource that is gone gives an empty list."""
        try:
            answer = getattr(self._ec2, name)(**params)
        except ClientError as error:
            if _code(error) == missing:
                return []
            raise ChangeError(f"{name}: {_code(error)}") from error
        except BotoCoreError as error:
            raise ChangeError(f"{name}: {error}") from error
        return list(answer[key])

    def volume(self, volume_id: str) -> Mapping[str, Any] | None:
        found = self._find(
            "describe_volumes", "Volumes", "InvalidVolume.NotFound", VolumeIds=[volume_id]
        )
        return found[0] if found else None

    def snapshot(self, snapshot_id: str) -> Mapping[str, Any] | None:
        found = self._find(
            "describe_snapshots",
            "Snapshots",
            "InvalidSnapshot.NotFound",
            SnapshotIds=[snapshot_id],
        )
        return found[0] if found else None

    def disks_from(self, snapshot_id: str) -> list[str]:
        """Disks made from this snapshot that still exist."""
        found = self._find(
            "describe_volumes",
            "Volumes",
            "InvalidSnapshot.NotFound",
            Filters=[{"Name": "snapshot-id", "Values": [snapshot_id]}],
        )
        return [v["VolumeId"] for v in found if v["State"] not in ("deleting", "deleted")]

    def undo_details(self, fix: Fix, resource_id: str, facts: Mapping[str, Any]) -> dict[str, Any]:
        """Everything an undo needs. Must be read before the change."""
        if fix is Fix.DELETE_VOLUME:
            volume = self.volume(resource_id)
            if volume is None:
                raise ChangeError(f"{resource_id} is gone")
            return {
                "zone": volume["AvailabilityZone"],
                "type": volume["VolumeType"],
                "size_gb": volume["Size"],
                "iops": volume.get("Iops"),
                "throughput": volume.get("Throughput"),
                "encrypted": volume.get("Encrypted") is True,
                "kms_key": volume.get("KmsKeyId"),
                "multi_attach": bool(volume.get("MultiAttachEnabled")),
                "tags": {tag["Key"]: tag["Value"] for tag in volume.get("Tags", [])},
            }
        if fix is Fix.TO_GP3:
            return {
                "target_iops": facts["target_iops"],
                "target_throughput": facts["target_throughput"],
            }
        if fix is Fix.RELEASE_EIP:
            return {"public_ip": facts["public_ip"]}
        return {}

    # Changing AWS

    def send(self, fix: Fix, resource_id: str, undo: Mapping[str, Any], *, dry_run: bool) -> None:
        if fix is Fix.DELETE_VOLUME:
            self._call("delete_volume", VolumeId=resource_id, DryRun=dry_run)
        elif fix is Fix.TO_GP3:
            self._call(
                "modify_volume",
                VolumeId=resource_id,
                VolumeType="gp3",
                Iops=undo["target_iops"],
                Throughput=undo["target_throughput"],
                DryRun=dry_run,
            )
        elif fix is Fix.RELEASE_EIP:
            self._call("release_address", AllocationId=resource_id, DryRun=dry_run)
        else:
            self._call("stop_instances", InstanceIds=[resource_id], DryRun=dry_run)

    def create_backup(self, volume_id: str, expires: date, *, dry_run: bool) -> str:
        tags = {BACKUP_TAG: volume_id, EXPIRES_TAG: expires.isoformat()}
        answer = self._call(
            "create_snapshot",
            VolumeId=volume_id,
            Description=f"SpendSweep backup of {volume_id}",
            TagSpecifications=[{"ResourceType": "snapshot", "Tags": _tags(tags)}],
            DryRun=dry_run,
        )
        return str(answer["SnapshotId"])

    def remove_trial(self, volume_id: str) -> None:
        self._call("delete_volume", VolumeId=volume_id, DryRun=False)

    def delete_backup(self, snapshot_id: str, *, dry_run: bool) -> None:
        self._call("delete_snapshot", SnapshotId=snapshot_id, DryRun=dry_run)

    def verify_backup(self, action: Action, account_id: str) -> None:
        undo = action.undo
        if not undo.get("backup") or not undo.get("size_gb"):
            raise ChangeError("incomplete backup record")
        snap = self.snapshot(undo["backup"])
        if not snap:
            raise ChangeError("the backup is gone")
        tags = {item["Key"]: item["Value"] for item in snap.get("Tags", [])}
        if not (
            snap.get("SnapshotId") == undo["backup"]
            and snap.get("OwnerId") == account_id
            and snap.get("VolumeId") == action.resource_id == tags.get(BACKUP_TAG)
            and undo.get("expires")
            and tags.get(EXPIRES_TAG) == undo["expires"]
            and snap.get("State") == "completed"
            and snap.get("VolumeSize") == undo["size_gb"]
            and snap.get("Encrypted") is True
            and undo.get("encrypted") is True
            and undo.get("kms_key")
            # Some responses omit the key. Require it on the actual restored volume.
            and ("KmsKeyId" not in snap or snap["KmsKeyId"] == undo["kms_key"])
        ):
            raise ChangeError("backup identity, encryption or expiry does not match the record")

    def restored(self, name: str, undo: Mapping[str, Any], *, trial: bool) -> bool | None:
        volume = self.volume(name)
        if not volume:
            return False
        if volume["State"] == "creating":
            return None
        return (
            volume.get("VolumeId") == name
            and volume.get("SnapshotId") == undo["backup"]
            and volume.get("Encrypted") is True
            and volume.get("KmsKeyId") == undo["kms_key"]
            and volume.get("Size") == undo["size_gb"]
            and volume.get("AvailabilityZone") == undo["zone"]
            and volume.get("VolumeType") == undo["type"]
            and (volume["State"] == "available" or (not trial and volume["State"] == "in-use"))
        )

    def restore_volume(self, token: str, undo: Mapping[str, Any], *, dry_run: bool) -> str:
        speed: dict[str, Any] = {}
        if undo["type"] not in _FIXED_SPEED:
            speed = {
                name: undo[key]
                for name, key in (("Iops", "iops"), ("Throughput", "throughput"))
                if undo[key]
            }
        if undo["multi_attach"]:
            speed["MultiAttachEnabled"] = True
        # Names that start with "aws:" belong to AWS, which refuses them here.
        tags = {k: v for k, v in undo["tags"].items() if not k.startswith("aws:")}
        answer = self._call(
            "create_volume",
            SnapshotId=undo["backup"],
            Encrypted=True,
            KmsKeyId=undo["kms_key"],
            AvailabilityZone=undo["zone"],
            VolumeType=undo["type"],
            Size=undo["size_gb"],
            TagSpecifications=[{"ResourceType": "volume", "Tags": _tags(tags)}],
            ClientToken=f"spendsweep-{token}",  # asking twice still makes one disk
            DryRun=dry_run,
            **speed,
        )
        return str(answer["VolumeId"])

    def back_to_gp2(self, volume_id: str, *, dry_run: bool) -> None:
        self._call("modify_volume", VolumeId=volume_id, VolumeType="gp2", DryRun=dry_run)

    def start_server(self, instance_id: str, *, dry_run: bool) -> None:
        self._call("start_instances", InstanceIds=[instance_id], DryRun=dry_run)

    # Waiting. True: it is so. False: it is not. None: AWS is still working on it.

    def is_done(self, fix: Fix, resource_id: str) -> bool | None:
        if fix is Fix.DELETE_VOLUME:
            volume = self.volume(resource_id)
            return volume is None or volume["State"] in ("deleting", "deleted")
        if fix is Fix.TO_GP3:
            return self.has_type(resource_id, "gp3")
        if fix is Fix.RELEASE_EIP:
            return not self._find(
                "describe_addresses",
                "Addresses",
                "InvalidAllocationID.NotFound",
                AllocationIds=[resource_id],
            )
        return self.has_state(resource_id, "stopped", on_the_way="stopping")

    def has_type(self, volume_id: str, kind: str) -> bool | None:
        changes = self._find(
            "describe_volumes_modifications",
            "VolumesModifications",
            "InvalidVolumeModification.NotFound",
            VolumeIds=[volume_id],
        )
        newest = max(changes, key=lambda change: change["StartTime"], default=None)
        if newest and newest.get("TargetVolumeType") == kind:
            state = newest["ModificationState"]
            if state == "modifying":
                return None
            if state == "failed":
                return False
        volume = self.volume(volume_id)
        return volume is not None and volume["VolumeType"] == kind

    def server(self, instance_id: str) -> Mapping[str, Any] | None:
        found = self._find(
            "describe_instances",
            "Reservations",
            "InvalidInstanceID.NotFound",
            InstanceIds=[instance_id],
        )
        return found[0]["Instances"][0] if found else None

    def has_state(self, instance_id: str, wanted: str, on_the_way: str) -> bool | None:
        server = self.server(instance_id)
        state = server["State"]["Name"] if server else "gone"
        return None if state == on_the_way else state == wanted

    def backup_is_complete(self, snapshot_id: str, size_gb: int) -> bool | None:
        snapshot = self.snapshot(snapshot_id)
        if snapshot is None:
            return False
        if snapshot["State"] == "pending":
            return None
        return bool(snapshot["State"] == "completed" and snapshot["VolumeSize"] == size_gb)

    def wait(
        self, question: Callable[[], bool | None], seconds: int = CHANGE_WAIT_SECONDS
    ) -> bool | None:
        """Ask until the answer is yes, or the time is up."""
        waited = 0
        while True:
            answer = question()
            limit = seconds if answer is None else min(seconds, STALE_READ_SECONDS)
            if answer or waited >= limit:
                return answer
            self._sleep(POLL_SECONDS)
            waited += POLL_SECONDS


def aws_would_allow(call: Callable[[], object]) -> str | None:
    """Make a DryRun call. None means yes; anything else is the reason why not."""
    try:
        call()
    except ChangeError as error:
        return None if str(error).endswith(": DryRunOperation") else str(error)
    return "AWS did not answer DryRunOperation"
