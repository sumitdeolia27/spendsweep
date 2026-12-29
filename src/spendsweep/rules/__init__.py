"""One file per check. Nothing here may import boto3."""

from spendsweep.rules.base import Rule
from spendsweep.rules.ebs_gp2 import OldDiskType
from spendsweep.rules.ebs_unattached import UnattachedDisk

__all__ = ["ALL_RULES", "Rule"]

ALL_RULES: tuple[Rule, ...] = (UnattachedDisk(), OldDiskType())
