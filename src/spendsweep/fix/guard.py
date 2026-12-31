"""The guards from SPEC.md section 7.1, in order. The first one that fails stops the fix."""

import re
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

from spendsweep.config import Settings
from spendsweep.engine import Scan
from spendsweep.fix.actions import (
    BACKUP_WAIT_SECONDS,
    CHANGE_WAIT_SECONDS,
    STALE_READ_SECONDS,
    ChangeError,
    Changer,
    aws_would_allow,
)
from spendsweep.inventory import Inventory, InventoryError
from spendsweep.prices import PriceBook
from spendsweep.report import money
from spendsweep.rules import ALL_RULES
from spendsweep.rules.base import Finding, Fix
from spendsweep.store import Action, Store, time_text

OPT_IN_TAG = "spendsweep-fix"


class RefusedError(Exception):
    """A guard said no. Nothing was changed."""


class UnclearError(Exception):
    """The command does not say which fix is meant."""


@dataclass(frozen=True)
class Account:
    """Who is asking, and in which account."""

    id: str
    actor: str


def check_fixer(account: Account, settings: Settings) -> None:
    if account.id not in settings.allowed_account_ids:
        raise RefusedError(f"account {account.id} is not in allowed_account_ids in the settings")
    role = re.fullmatch(
        r"arn:(aws(?:-cn|-us-gov)?):iam::([0-9]{12}):role/(?:[^/]+/)*([\w+=,.@-]+)",
        settings.fixer_role_arn,
    )
    if not role or role[2] != account.id or settings.fixer_role_arn == settings.scanner_role_arn:
        raise RefusedError("configure a separate fixer_role_arn for this account")
    expected = f"arn:{role[1]}:sts::{account.id}:assumed-role/{role[3]}/spendsweep"
    if account.actor != expected:
        raise RefusedError("STS identity does not match the configured fixer role")


def _trial_left(undo: Mapping[str, Any]) -> str:
    """Names a temporary disk that is not known to be gone, because it costs money."""
    if undo.get("trial_removed") or not (undo.get("trial") or undo.get("trial_requested")):
        return ""
    disk = undo.get("trial") or f"made from {undo.get('backup')}"
    return f". A temporary disk ({disk}) may still exist and cost money; delete it in AWS"


def choose_finding(scan: Scan, resource_id: str, rule_id: str | None) -> Finding:
    """The one problem to fix. Never guess between two."""
    found = [
        f for f in scan.findings if f.resource_id == resource_id and rule_id in (None, f.rule_id)
    ]
    if not found:
        checked = f" by {rule_id}" if rule_id else ""
        raise UnclearError(f"{resource_id} was not found{checked} in the last scan ({scan.id})")
    fixable = [f for f in found if f.fix is not None] or found[:1]
    if len(fixable) > 1:
        choices = ", ".join(f"--rule {f.rule_id} ({f.fix})" for f in fixable)
        raise UnclearError(f"{resource_id} has more than one possible fix. Choose one: {choices}")
    return fixable[0]


class Fixer:
    def __init__(
        self,
        *,
        account: Account,
        settings: Settings,
        store: Store,
        prices: PriceBook,
        changer: Changer,
        fresh_inventory: Callable[[str], Inventory],  # resource ID -> just read from AWS
        clock: Callable[[], datetime],
        say: Callable[[str], None],
    ) -> None:
        self._account = account
        self._settings = settings
        self._store = store
        self._prices = prices
        self._changer = changer
        self._fresh_inventory = fresh_inventory
        self._clock = clock
        self._say = say

    def dry_run(self, scan: Scan, finding: Finding) -> None:
        """Guards 1 to 7, then stop (guard 8)."""
        with self._refusals_are_recorded(scan, finding):
            fix, undo = self._check(scan, finding)
        self._describe(finding, fix, undo)

    def apply(self, scan: Scan, finding: Finding, ask_for_id: Callable[[], str]) -> Action:
        """All guards, then the change. `ask_for_id` returns what the person typed."""
        with self._refusals_are_recorded(scan, finding):
            fix, undo = self._check(scan, finding)
            self._describe(finding, fix, undo)
            # 9. The person types the full resource ID.
            if ask_for_id().strip() != finding.resource_id:
                raise RefusedError("the typed ID does not match")

        # 10. The plan is saved before the first change.
        action = self._new_action(scan, finding, "planned", undo)
        self._store.add_action(action)
        try:
            if fix is Fix.DELETE_VOLUME:
                action = self._back_up(action, finding)  # 11
            # 12. Look once more: the typing or the backup may have taken a long time.
            self._still_the_same(finding)
        except (RefusedError, ChangeError, InventoryError) as error:
            action = self._latest(action)
            left = ""
            if "backup" in action.undo:
                left = f". The backup {action.undo['backup']} stays until it expires"
            left += _trial_left(action.undo)
            self._save(replace(action, status="failed", reason=f"{error}{left}"))
            raise RefusedError(f"{error}{left}") from error
        return self._change(action, fix)

    # The guards

    def _check(self, scan: Scan, finding: Finding) -> tuple[Fix, dict[str, Any]]:
        now = self._clock()
        limits = self._settings.fix
        # 1. The check has a fix.
        fix = finding.fix
        if fix is None:
            raise RefusedError(f"{finding.rule_id} only reports this problem; it has no fix")
        # 2. The account is on the list, and it is the account that was scanned.
        check_fixer(self._account, self._settings)
        if self._account.id != scan.account_id:
            raise RefusedError("the scan is from another account")
        # 3. The scan is fresh.
        if now - scan.started_at >= timedelta(hours=limits.max_scan_age_hours):
            raise RefusedError(
                f"the last scan is more than {limits.max_scan_age_hours} hours old; scan again"
            )
        # 4. Not too many changes in one day.
        done = self._store.fixes_since(self._account.id, now - timedelta(hours=24))
        if done >= limits.max_fixes_per_day:
            raise RefusedError(
                f"{done} fixes were applied in the last 24 hours; the limit is "
                f"{limits.max_fixes_per_day}"
            )
        # 5 and 6. Nothing has changed since the scan, and the resource is opted in.
        self._still_the_same(finding)
        # 7. AWS itself would allow it.
        undo = self._changer.undo_details(fix, finding.resource_id, finding.facts)
        if fix is Fix.DELETE_VOLUME and not (undo["encrypted"] and undo["kms_key"]):
            raise RefusedError("the disk must be encrypted with an identifiable KMS key")
        if fix is Fix.DELETE_VOLUME:
            self._nothing_left_over(finding)
        self._aws_agrees(fix, finding.resource_id, undo)
        return fix, undo

    def _nothing_left_over(self, finding: Finding) -> None:
        """Each new try makes a temporary disk, so an old one must go first."""
        for earlier in self._store.actions_on(
            self._account.id, finding.region, finding.resource_id
        ):
            backup = earlier.undo.get("backup")
            if backup and (disks := self._changer.disks_from(backup)):
                raise RefusedError(
                    f"an earlier try left {', '.join(disks)}, made from the backup {backup}. "
                    "It costs money. Look at it and delete it in AWS, then try again"
                )

    def _still_the_same(self, finding: Finding) -> None:
        inventory = self._fresh_inventory(finding.resource_id)
        rule = next(rule for rule in ALL_RULES if rule.id == finding.rule_id)
        result = rule.run(inventory, self._settings.thresholds, self._prices, self._clock())
        if finding.resource_id in result.unknown:
            why = result.unknown[finding.resource_id]
            raise RefusedError(f"the resource can no longer be judged: {why}")
        now = next((f for f in result.findings if f.resource_id == finding.resource_id), None)
        if now is None:
            raise RefusedError("the problem is gone, or the resource changed since the scan")
        if now.fix is not finding.fix or now.fingerprint != finding.fingerprint:
            raise RefusedError("the resource changed since the scan; scan again")
        if self._live_tags(inventory, finding).get(OPT_IN_TAG) != "allow":
            raise RefusedError(f"the resource does not have the tag {OPT_IN_TAG}=allow")

    @staticmethod
    def _live_tags(inventory: Inventory, finding: Finding) -> Mapping[str, str]:
        if finding.fix is Fix.STOP_INSTANCE:
            resources: Sequence[Any] = inventory.instances()
        elif finding.fix is Fix.RELEASE_EIP:
            resources = inventory.addresses()
        else:
            resources = inventory.volumes()
        return next((r.tags for r in resources if r.id == finding.resource_id), {})

    def _aws_agrees(self, fix: Fix, resource_id: str, undo: Mapping[str, Any]) -> None:
        why_not = aws_would_allow(lambda: self._changer.send(fix, resource_id, undo, dry_run=True))
        if why_not is None and fix is Fix.DELETE_VOLUME:
            why_not = aws_would_allow(
                lambda: self._changer.create_backup(resource_id, self._expires(), dry_run=True)
            )
        if why_not is not None:
            raise RefusedError(f"AWS would refuse this: {why_not}")

    # The change

    def _back_up(self, action: Action, finding: Finding) -> Action:
        action = self._save(replace(action, undo={**action.undo, "backup_requested": True}))
        expires = self._expires()
        backup = self._changer.create_backup(action.resource_id, expires, dry_run=False)
        action = self._save(
            replace(action, undo={**action.undo, "backup": backup, "expires": expires.isoformat()})
        )
        self._say(f"Backing up to {backup}. This can take a while.")

        def finished() -> bool | None:
            # A backup holds the disk as it was at the start. Data written since is not in it, and
            # guard 12 alone would miss a disk that was attached and detached again.
            volume = self._changer.volume(action.resource_id)
            if volume is None or volume["State"] != "available":
                raise RefusedError("the disk was used while its backup was being made")
            return self._changer.backup_is_complete(backup, action.undo["size_gb"])

        done = self._changer.wait(finished, BACKUP_WAIT_SECONDS)
        if not done:
            raise RefusedError(
                "the backup is not finished in time" if done is None else "the backup is not usable"
            )
        self._changer.verify_backup(action, self._account.id)
        self._still_the_same(finding)
        # KMS failures can arrive after CreateVolume succeeds. Require a real restore.
        token = f"{action.id}-check"
        self._aws_restore_check(token, action)
        # Saved first: if the program stops here, the next run says that a disk may exist.
        action = self._save(replace(action, undo={**action.undo, "trial_requested": True}))
        trial = self._changer.restore_volume(token, action.undo, dry_run=False)
        action = self._save(replace(action, undo={**action.undo, "trial": trial}))
        self._say(f"Checking recovery on temporary disk {trial}.")

        def recovered() -> bool | None:
            source = self._changer.volume(action.resource_id)
            if not source or source["State"] != "available":
                raise RefusedError(
                    f"source changed during recovery; inspect temporary disk {trial}"
                )
            return self._changer.restored(trial, action.undo, trial=True)

        if trial == action.resource_id or not self._changer.wait(recovered):
            raise RefusedError(f"could not verify encrypted recovery on {trial}; inspect it")
        self._changer.remove_trial(trial)
        if not self._changer.wait(lambda: self._changer.volume(trial) is None):
            raise RefusedError(f"could not confirm removal of temporary disk {trial}")
        action = self._save(replace(action, undo={**action.undo, "trial_removed": True}))
        self._changer.verify_backup(action, self._account.id)
        return self._save(replace(action, status="backed_up"))

    def _aws_restore_check(self, token: str, action: Action) -> None:
        why = aws_would_allow(
            lambda: self._changer.restore_volume(token, action.undo, dry_run=True)
        )
        if why:
            raise RefusedError(f"AWS would refuse the restore: {why}")

    def _change(self, action: Action, fix: Fix) -> Action:
        # Saved first: if the program stops here, the next run knows to look.
        action = self._save(
            replace(action, undo={**action.undo, "sent_at": time_text(self._clock())})
        )
        problem = None
        try:
            self._changer.send(fix, action.resource_id, action.undo, dry_run=False)
            action = self._save(replace(action, status="applied"))
        except ChangeError as error:
            problem = str(error)  # the change may still have arrived, so look
        return self._verify(action, fix, problem)

    def _verify(self, action: Action, fix: Fix, problem: str | None = None) -> Action:
        try:
            done = self._changer.wait(
                lambda: self._changer.is_done(fix, action.resource_id),
                # After an error, AWS may have made the change and still show the old state.
                STALE_READ_SECONDS if problem else CHANGE_WAIT_SECONDS,
            )
        except ChangeError as error:
            # Not knowing is not the same as failing. The next run looks again.
            return self._save(replace(action, status="applied", reason=f"not verified: {error}"))
        if done:
            return self._save(replace(action, status="verified", reason=None))
        if done is None:
            return self._save(
                replace(action, status="applied", reason="AWS is still working on it")
            )
        why = problem or "AWS accepted the change, but it did not happen"
        return self._save(replace(action, status="failed", reason=why))

    def finish_earlier_actions(self, region: str) -> None:
        """Finish or report what a stopped program left behind, before starting anything new."""
        for action in self._store.unfinished_actions(self._account.id):
            if action.region != region:
                continue  # this fixer talks to one region only
            if action.undo.get("sent_at"):
                action = self._verify(action, Fix(action.fix), "the change did not happen")
            else:
                backup = action.undo.get("backup")
                kept = ""
                if backup:
                    kept = f"; its backup {backup} stays until it expires"
                elif action.undo.get("backup_requested"):
                    kept = "; it may have left a backup, see `spendsweep backups list`"
                kept += _trial_left(action.undo)
                action = self._save(
                    replace(
                        action,
                        status="failed",
                        reason=f"the program stopped before the change was made{kept}",
                    )
                )
            why = f" ({action.reason})" if action.reason else ""
            self._say(f"Earlier fix {action.id} of {action.resource_id}: {action.status}{why}")
            if action.status == "applied":
                raise RefusedError("an earlier fix is not finished yet; try again later")

    # Keeping the record

    def _new_action(
        self,
        scan: Scan,
        finding: Finding,
        status: str,
        undo: Mapping[str, Any],
        reason: str | None = None,
    ) -> Action:
        return Action(
            id=uuid.uuid4().hex[:12],
            scan_id=scan.id,
            rule_id=finding.rule_id,
            region=finding.region,
            resource_id=finding.resource_id,
            fix=finding.fix or "none",
            status=status,
            actor=self._account.actor,
            undo=undo,
            reason=reason,
            created_at=self._clock(),
        )

    def _save(self, action: Action) -> Action:
        self._store.update_action(action, self._clock())
        return action

    def _latest(self, action: Action) -> Action:
        found = self._store.action(action.id)
        return found[0] if found else action

    @contextmanager
    def _refusals_are_recorded(self, scan: Scan, finding: Finding) -> Iterator[None]:
        try:
            yield
        except (RefusedError, ChangeError, InventoryError) as error:
            self._store.add_action(self._new_action(scan, finding, "blocked", {}, str(error)))
            raise RefusedError(str(error)) from error

    # What the person reads before deciding

    def _expires(self) -> date:
        return self._clock().date() + timedelta(days=self._settings.fix.keep_backups_days)

    def _describe(self, finding: Finding, fix: Fix, undo: Mapping[str, Any]) -> None:
        saving = finding.monthly_usd
        saved = "an unknown amount" if saving is None else f"${money(saving)} a month"
        name = finding.resource_id
        if fix is Fix.DELETE_VOLUME:
            per_gb = self._prices.get(finding.region, "snapshot:gb")
            cost = (
                "an unknown amount"
                if per_gb is None
                else f"up to ${money(per_gb * undo['size_gb'])} a month"
            )
            lines = [
                f"Back up and delete the disk {name} ({undo['size_gb']} GB {undo['type']}).",
                f"Saves {saved}. The backup costs {cost} until {self._expires()}.",
                "A temporary encrypted test restore incurs storage charges before deletion.",
                "Undo makes a new disk from the backup, with a new ID.",
            ]
        elif fix is Fix.TO_GP3:
            lines = [
                f"Change the disk {name} from gp2 to gp3 "
                f"({undo['target_iops']} IOPS, {undo['target_throughput']} MiB/s).",
                f"Saves {saved}. The disk stays usable. Undo changes it back.",
            ]
        elif fix is Fix.STOP_INSTANCE:
            lines = [
                f"Stop the server {name}.",
                f"Saves {saved}. Its disks and Elastic IPs keep billing.",
                "Undo starts it again. An automatic public IP will be different.",
            ]
        else:
            lines = [
                f"Release the Elastic IP {undo['public_ip']} ({name}).",
                f"Saves {saved}.",
                "THIS MAY BE IMPOSSIBLE TO UNDO: somebody else may get the address.",
            ]
        for line in lines:
            self._say(line)
