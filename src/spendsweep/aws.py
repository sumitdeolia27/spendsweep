"""Sign-in, the scanner role, and clients with retries."""

from typing import Any

import boto3
import botocore.session
from botocore.config import Config
from botocore.credentials import RefreshableCredentials
from botocore.exceptions import BotoCoreError, ClientError

_CONFIG = Config(
    retries={"mode": "standard", "max_attempts": 5}, connect_timeout=5, read_timeout=30
)


class SignInError(Exception):
    """AWS did not accept the credentials, or could not be reached."""


class Aws:
    """One signed-in AWS account."""

    def __init__(self, region: str, role_arn: str = "") -> None:
        try:
            self._session = boto3.Session(region_name=region)
            if role_arn:
                self._session = self._assume(role_arn, region)
            who = self.client("sts", region).get_caller_identity()
            self.account_id: str = who["Account"]
            self.arn: str = who["Arn"]
        except (BotoCoreError, ClientError) as error:
            raise SignInError(str(error)) from error

    def client(self, service: str, region: str) -> Any:
        return self._session.client(service, region_name=region, config=_CONFIG)

    def _assume(self, role_arn: str, region: str) -> boto3.Session:
        """A session that renews itself: a backup can take longer than one sign-in lasts."""
        sts = self.client("sts", region)

        def sign_in() -> dict[str, str]:
            keys = sts.assume_role(RoleArn=role_arn, RoleSessionName="spendsweep")["Credentials"]
            return {
                "access_key": keys["AccessKeyId"],
                "secret_key": keys["SecretAccessKey"],
                "token": keys["SessionToken"],
                "expiry_time": keys["Expiration"].isoformat(),
            }

        session = botocore.session.get_session()
        session._credentials = RefreshableCredentials.create_from_metadata(
            metadata=sign_in(), refresh_using=sign_in, method="sts-assume-role"
        )
        return boto3.Session(botocore_session=session, region_name=region)
