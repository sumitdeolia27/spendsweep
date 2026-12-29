"""What every fix needs: the fixer role, the settings, the database and the prices."""

from collections.abc import Callable
from datetime import datetime
from functools import partial

from spendsweep.aws import Aws
from spendsweep.config import Settings
from spendsweep.fix.actions import Changer
from spendsweep.fix.guard import Account, Fixer
from spendsweep.fix.undo import Backup, find_backups
from spendsweep.inventory import AwsInventory
from spendsweep.prices import PriceBook
from spendsweep.store import Store


class Bench:
    """The command line and the dashboard both fix things from here, so the guards are the same."""

    def __init__(
        self,
        aws: Aws,
        settings: Settings,
        store: Store,
        prices: PriceBook,
        *,
        clock: Callable[[], datetime],
        say: Callable[[str], None],
    ) -> None:
        self.aws = aws
        self.account = Account(aws.account_id, aws.arn)
        self.settings = settings
        self.store = store
        self.prices = prices
        self._clock = clock
        self._say = say

    def changer(self, region: str) -> Changer:
        return Changer(self.aws.client("ec2", region))

    def fixer(self, region: str) -> Fixer:
        client = partial(self.aws.client, region=region)
        return Fixer(
            account=self.account,
            settings=self.settings,
            store=self.store,
            prices=self.prices,
            changer=self.changer(region),
            fresh_inventory=lambda only: AwsInventory(client, region, only),
            clock=self._clock,
            say=self._say,
        )

    def backups(self) -> list[tuple[str, Backup]]:
        regions = {*self.settings.regions, *self.store.action_regions(self.account.id)}
        return [
            (region, backup)
            for region in sorted(regions)
            for backup in find_backups(
                AwsInventory(partial(self.aws.client, region=region), region)
            )
        ]

    def finish_earlier_actions(self) -> None:
        for region in {a.region for a in self.store.unfinished_actions(self.account.id)}:
            self.fixer(region).finish_earlier_actions(region)
