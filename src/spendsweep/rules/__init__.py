"""One file per check. Nothing here may import boto3."""

from spendsweep.rules.base import Rule
from spendsweep.rules.ebs_gp2 import OldDiskType
from spendsweep.rules.ebs_snapshot import LeftoverSnapshot
from spendsweep.rules.ebs_unattached import UnattachedDisk
from spendsweep.rules.ec2_idle import IdleServer
from spendsweep.rules.ec2_stopped import StoppedServer
from spendsweep.rules.eip_unused import UnusedAddress
from spendsweep.rules.lb_empty import EmptyLoadBalancer
from spendsweep.rules.nat_idle import IdleNatGateway

__all__ = ["ALL_RULES", "Rule"]

ALL_RULES: tuple[Rule, ...] = (
    UnattachedDisk(),
    OldDiskType(),
    LeftoverSnapshot(),
    StoppedServer(),
    IdleServer(),
    UnusedAddress(),
    IdleNatGateway(),
    EmptyLoadBalancer(),
)
