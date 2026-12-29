"""EBS-003: a snapshot that outlived its disk."""

from datetime import date, datetime, timedelta

from spendsweep.config import Thresholds
from spendsweep.inventory import Inventory, Snapshot
from spendsweep.prices import PriceBook
from spendsweep.rules.base import Finding, RuleResult

# A backup policy owns these and will delete them itself.
_POLICY_TAGS = ("aws:dlm:lifecycle-policy-id", "aws:backup:source-resource")


def _is_live_backup(snapshot: Snapshot, today: date) -> bool:
    """One of SpendSweep's own backups that has not expired yet."""
    if "spendsweep-backup-of" not in snapshot.tags:
        return False
    try:
        return today <= date.fromisoformat(snapshot.tags.get("spendsweep-expires", ""))
    except ValueError:
        return True  # no readable date: do not call a backup waste


class LeftoverSnapshot:
    id = "EBS-003"

    def run(self, inv: Inventory, cfg: Thresholds, prices: PriceBook, now: datetime) -> RuleResult:
        snapshots = [s for s in inv.snapshots() if not s.ignored]
        disks = {v.id for v in inv.volumes()}
        in_images = inv.image_snapshot_ids()
        findings = []
        for s in snapshots:
            if (
                s.state != "completed"
                or now - s.created_at < timedelta(days=cfg.snapshot_days)
                or s.volume_id in disks
                or s.id in in_images
                or any(tag in s.tags for tag in _POLICY_TAGS)
                or _is_live_backup(s, now.date())
            ):
                continue
            per_gb = None if s.archived else prices.get(s.region, "snapshot:gb")
            findings.append(
                Finding(
                    rule_id=self.id,
                    region=s.region,
                    resource_id=s.id,
                    title="Leftover snapshot",
                    facts={
                        "size_gb": s.size_gb,
                        "source_volume": s.volume_id,
                        "copied": s.copied,
                        "created_at": s.created_at.isoformat(),
                    },
                    measurements={"age_days": str((now - s.created_at).days)},
                    savings={s.id: None if per_gb is None else s.size_gb * per_gb},
                    # AWS reports the full size but bills only the changed blocks.
                    basis="upper_bound",
                    # A copy carries a made-up disk ID, so "disk gone" proves nothing.
                    confidence="low" if s.copied else "high",
                )
            )
        return RuleResult(examined=len(snapshots), findings=findings)
