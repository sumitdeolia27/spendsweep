"""Runs SpendSweep while AWS refuses one call, to see what a missing permission does.

Usage: uv run scripts/without.py DescribeAddresses scan
"""

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from botocore.client import BaseClient
from botocore.exceptions import ClientError
from botocore.session import get_session

from spendsweep.cli import app

SERVICES = ("ec2", "elbv2", "cloudwatch", "pricing", "sts")


@contextmanager
def refused(call: str) -> Iterator[None]:
    original = BaseClient._make_api_call

    def answer(client: Any, operation: str, params: Any) -> Any:
        if operation == call:
            error = {"Code": "UnauthorizedOperation", "Message": "refused by without.py"}
            raise ClientError({"Error": error}, operation)
        return original(client, operation, params)

    BaseClient._make_api_call = answer
    try:
        yield
    finally:
        BaseClient._make_api_call = original


def main() -> None:
    if len(sys.argv) < 3:
        sys.exit("usage: without.py AWS_CALL COMMAND ...   e.g. DescribeAddresses scan")
    call, *command = sys.argv[1:]
    if not any(call in get_session().get_service_model(s).operation_names for s in SERVICES):
        sys.exit(f"without.py: no AWS call named {call}")
    with refused(call):
        app(command)


if __name__ == "__main__":
    main()
