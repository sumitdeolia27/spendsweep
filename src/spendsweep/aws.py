"""Sign-in, the scanner role, and clients with retries."""

from typing import Any

import boto3
from botocore.config import Config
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
            self.account_id: str = self.client("sts", region).get_caller_identity()["Account"]
        except (BotoCoreError, ClientError) as error:
            raise SignInError(str(error)) from error

    def client(self, service: str, region: str) -> Any:
        return self._session.client(service, region_name=region, config=_CONFIG)

    def _assume(self, role_arn: str, region: str) -> boto3.Session:
        answer = self.client("sts", region).assume_role(
            RoleArn=role_arn, RoleSessionName="spendsweep"
        )
        keys = answer["Credentials"]
        return boto3.Session(
            aws_access_key_id=keys["AccessKeyId"],
            aws_secret_access_key=keys["SecretAccessKey"],
            aws_session_token=keys["SessionToken"],
            region_name=region,
        )
