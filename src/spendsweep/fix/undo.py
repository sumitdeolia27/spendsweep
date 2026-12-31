"""Undoing a fix, and cleaning up backups that have expired."""

import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any

from spendsweep.config import Settings
from spendsweep.fix.actions import (
    BACKUP_TAG,
    EXPIRES_TAG,
    ChangeError,
    Changer,
    UnfinishedError,
    aws_would_allow,
)
from spendsweep.fix.guard import OPT_IN_TAG, Account, RefusedError, check_fixer
from spendsweep.inventory import Inventory, Snapshot
from spendsweep.rules.base import Fix
from spendsweep.store import Action, Store


def _tags(resource: Mapping[str, Any]) -> dict[str, str]:
    return {tag["Key"]: tag["Value"] for tag in resource.get("Tags", [])}


class Undoer:
    def __init__(
        self,
        *,
        account: Account,
        settings: Settings,
        store: Store,
        changer: Changer,
        clock: Callable[[], datetime],
        say: Callable[[str], None],
    ) -> None:
        self._account = account
        self._settings = settings
        self._store = store
        self._changer = changer
        self._clock = clock
        self._say = say

    def dry_run(self, action: Action, account_id: str) -> None:
        with self._refusals_are_recorded(action):
            self._check_record(action, account_id)
            if self._arrived_earlier(action):
                self._say("An earlier undo already worked. With --apply this is written down.")
                return
            self._check(action)

    def apply(self, action: Action, account_id: str, ask_for_id: Callable[[], str]) -> str:
        """Returns the ID of the resource that is back."""
        with self._refusals_are_recorded(action):
            self._check_record(action, account_id)
            if self._arrived_earlier(action):
                return self._undone(action, action.resource_id)
            self._check(action)
            if ask_for_id().strip() != action.resource_id:
                raise RefusedError("the typed ID does not match")
            self._check(action, quiet=True)  # the typing may have taken a while
        try:
            return self._undo(action)
        except ChangeError as error:
            raise UnfinishedError(f"the undo may not have worked: {error}") from error

    def _check(self, action: Action, *, quiet: bool = False) -> None:
        fix = Fix(action.fix)
        name = action.resource_id
        if fix is Fix.DELETE_VOLUME:
            plan = self._check_restore(action)
        elif fix is Fix.TO_GP3:
            volume = self._changer.volume(name)
            if volume is None or volume["VolumeType"] != "gp3":
                raise RefusedError(f"{name} is not a gp3 disk any more")
            self._opted_in(_tags(volume))
            self._aws_agrees(lambda: self._changer.back_to_gp2(name, dry_run=True))
            plan = f"Change the disk {name} back to gp2."
        elif fix is Fix.STOP_INSTANCE:
            server = self._changer.server(name)
            if server is None or server["State"]["Name"] != "stopped":
                raise RefusedError(f"{name} is not a stopped server")
            self._opted_in(_tags(server))
            self._aws_agrees(lambda: self._changer.start_server(name, dry_run=True))
            plan = f"Start the server {name}."
        else:
            address = action.undo["public_ip"]
            raise RefusedError(
                "a released address cannot be brought back for certain. This works only if nobody "
                f"else has it: aws ec2 allocate-address --domain vpc --address {address} "
                f"--region {action.region}"
            )
        if not quiet:
            self._say(plan)

    def _check_record(self, action: Action, account_id: str) -> None:
        check_fixer(self._account, self._settings)
        if self._account.id != account_id:
            raise RefusedError("this fix was made in another account")
        if action.status == "undone":
            raise RefusedError("this fix is already undone")
        if action.status != "verified":
            raise RefusedError(f"only a verified fix can be undone; this one is {action.status}")

    def _arrived_earlier(self, action: Action) -> bool:
        """An earlier undo was sent but never recorded as done. Look, so it is not sent twice."""
        if not action.undo.get("undo_sent"):
            return False
        if Fix(action.fix) is Fix.TO_GP3:
            done = self._changer.has_type(action.resource_id, "gp2")
        else:
            done = self._changer.has_state(action.resource_id, "running", on_the_way="pending")
        if done is None:
            raise RefusedError("AWS is still working on an earlier undo; try again later")
        return done

    def _save(self, action: Action) -> Action:
        self._store.update_action(action, self._clock())
        return action

    @contextmanager
    def _refusals_are_recorded(self, action: Action) -> Iterator[None]:
        try:
            yield
        except (RefusedError, ChangeError) as error:
            self._store.add_action(
                replace(
                    action,
                    id=uuid.uuid4().hex[:12],
                    fix=f"undo {action.fix}",
                    status="blocked",
                    actor=self._account.actor,
                    undo={},
                    reason=str(error),
                    created_at=self._clock(),
                )
            )
            raise RefusedError(str(error)) from error

    def _check_restore(self, action: Action) -> str:
        undo = action.undo
        backup = undo["backup"]
        if not undo.get("encrypted") or not undo.get("expires"):
            raise RefusedError(
                f"an older version made the backup {backup}, so it cannot be verified. Restore it "
                "by hand: docs/runbook.md, 'Backups from an older version'"
            )
        self._changer.verify_backup(action, self._account.id)
        self._aws_agrees(lambda: self._changer.restore_volume(action.id, undo, dry_run=True))
        return (
            f"Make a new {undo['size_gb']} GB {undo['type']} disk in {undo['zone']} "
            f"from the backup {backup}. It gets a new ID."
        )

    @staticmethod
    def _opted_in(tags: dict[str, str]) -> None:
        if tags.get(OPT_IN_TAG) != "allow":
            raise RefusedError(f"the resource does not have the tag {OPT_IN_TAG}=allow")

    @staticmethod
    def _aws_agrees(call: Callable[[], object]) -> None:
        why_not = aws_would_allow(call)
        if why_not is not None:
            raise RefusedError(f"AWS would refuse this: {why_not}")

    def _undo(self, action: Action) -> str:
        fix = Fix(action.fix)
        name = action.resource_id
        if fix is Fix.DELETE_VOLUME:
            action, name, done = self._restore(action)
        else:
            # Saved first: if the program stops here, the next undo knows to look.
            action = self._save(replace(action, undo={**action.undo, "undo_sent": True}))
            if fix is Fix.TO_GP3:
                self._changer.back_to_gp2(name, dry_run=False)
                done = self._changer.wait(lambda: self._changer.has_type(name, "gp2"))
            else:
                self._changer.start_server(name, dry_run=False)
                done = self._changer.wait(
                    lambda: self._changer.has_state(name, "running", on_the_way="pending")
                )
        if not done:
            reason = f"undo was sent, but {name} is not ready"
            self._save(replace(action, reason=reason))
            raise UnfinishedError(f"{reason}; look at it in AWS, then run undo again")
        return self._undone(action, name)

    def _restore(self, action: Action) -> tuple[Action, str, bool | None]:
        name = action.undo.get("restored")  # from an undo that did not finish
        attempt = action.undo.get("attempt", 1)
        if name:
            done = self._changer.wait(
                lambda: self._changer.restored(name, action.undo, trial=False)
            )
            if done is not False:
                return action, name, done
            made = self._changer.volume(name)
            if made and made["State"] in ("available", "in-use"):
                # Somebody may use it already. Another disk would only cost more.
                raise UnfinishedError(
                    f"an earlier undo made {name}, but it no longer matches the record; "
                    "look at it in AWS. No second disk was made"
                )
            attempt += 1  # that disk failed; the old token would only return it again
        action = self._save(replace(action, undo={**action.undo, "attempt": attempt}))
        new = self._changer.restore_volume(f"{action.id}-{attempt}", action.undo, dry_run=False)
        # Saved at once, so that a crash cannot lose the new ID.
        action = self._save(replace(action, undo={**action.undo, "restored": new}))
        return (
            action,
            new,
            self._changer.wait(lambda: self._changer.restored(new, action.undo, trial=False)),
        )

    def _undone(self, action: Action, name: str) -> str:
        self._save(replace(action, status="undone", reason=f"back as {name}"))
        return name


@dataclass(frozen=True)
class Backup:
    snapshot: Snapshot
    source: str
    expires: date | None  # None: no readable date, so it is never pruned

    def expired(self, today: date) -> bool:
        return self.expires is not None and self.expires < today


def find_backups(inventory: Inventory) -> list[Backup]:
    """Only snapshots that SpendSweep made itself."""
    backups = []
    for snapshot in inventory.snapshots():
        if BACKUP_TAG not in snapshot.tags:
            continue
        try:
            expires = date.fromisoformat(snapshot.tags.get(EXPIRES_TAG, ""))
        except ValueError:
            expires = None
        backups.append(Backup(snapshot, snapshot.tags[BACKUP_TAG], expires))
    return sorted(backups, key=lambda backup: (backup.expires or date.max, backup.snapshot.id))


def prune(
    backup: Backup,
    changer: Changer,
    today: date,
    *,
    dry_run: bool,
    store: Store,
    account: Account,
    settings: Settings,
    region: str,
) -> Action:
    check_fixer(account, settings)
    name = backup.snapshot.id
    if not backup.expired(today):
        raise RefusedError(f"{name} has not expired")
    found = store.action_with_backup(name)
    if found is None:
        raise RefusedError(f"{name} has no unique backup record")
    action, owner = found
    if not (
        owner == account.id
        and action.region == region
        and action.resource_id == backup.source
        and action.fix == Fix.DELETE_VOLUME.value
        and action.undo.get("backup") == name
        and action.status in ("verified", "undone", "failed")
        and not action.undo.get("backup_pruned")
        and backup.expires
        and action.undo.get("expires") == backup.expires.isoformat()
    ):
        raise RefusedError(f"{name} does not match the recorded backup")
    try:
        changer.verify_backup(action, account.id)
        why_not = aws_would_allow(lambda: changer.delete_backup(name, dry_run=True))
        if why_not is not None:
            raise RefusedError(f"AWS would refuse to delete {name}: {why_not}")
        if not dry_run:
            changer.verify_backup(action, account.id)
            changer.delete_backup(name, dry_run=False)
    except ChangeError as error:
        raise RefusedError(str(error)) from error
    return action
