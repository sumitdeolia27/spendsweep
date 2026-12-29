"""Commands and exit codes, nothing else."""

from datetime import UTC, datetime
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from spendsweep import __version__
from spendsweep.aws import Aws, SignInError
from spendsweep.config import ConfigError, load_settings
from spendsweep.engine import Scan, run_checks
from spendsweep.inventory import AwsInventory
from spendsweep.prices import built_in_prices
from spendsweep.report import as_json, as_table
from spendsweep.rules import ALL_RULES

EXIT_USAGE = 2
EXIT_CHECKS_FAILED = 3
EXIT_SIGN_IN = 4

app = typer.Typer(no_args_is_help=True, add_completion=False)


class Format(StrEnum):
    TABLE = "table"
    JSON = "json"


def _stop(message: str, code: int) -> NoReturn:
    typer.echo(f"spendsweep: {message}", err=True)
    raise typer.Exit(code)


def _print_version(requested: bool) -> None:
    if requested:
        typer.echo(f"spendsweep {__version__}")
        raise typer.Exit


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_print_version, is_eager=True, help="Show the version and exit."
        ),
    ] = False,
) -> None:
    """Find AWS resources that cost money and do nothing."""


@app.command()
def scan(
    region: Annotated[
        list[str] | None, typer.Option(help="Scan this region. Repeat it for more.")
    ] = None,
    output_format: Annotated[Format, typer.Option("--format")] = Format.TABLE,
    output: Annotated[Path | None, typer.Option(help="Write the report to this file.")] = None,
    config: Annotated[Path | None, typer.Option(help="Settings file.")] = None,
) -> None:
    """Look for waste. Only reads from AWS, never changes it."""
    try:
        settings = load_settings(config)
    except ConfigError as error:
        _stop(str(error), EXIT_USAGE)
    regions = tuple(dict.fromkeys(region or settings.regions))
    try:
        aws = Aws(regions[0], settings.scanner_role_arn)
    except SignInError as error:
        _stop(f"could not sign in to AWS: {error}", EXIT_SIGN_IN)

    now = datetime.now(UTC)
    prices = built_in_prices()
    inventories = {name: AwsInventory(partial(aws.client, region=name), name) for name in regions}
    checks, findings = run_checks(ALL_RULES, inventories, settings.thresholds, prices, now)
    result = Scan(
        account_id=aws.account_id,
        regions=regions,
        started_at=now.astimezone(),
        checks=checks,
        findings=findings,
        price_source=prices.source,
        lab=settings.lab,
    )

    text = as_json(result) if output_format is Format.JSON else as_table(result)
    if output is None:
        typer.echo(text, nl=False)
    else:
        try:
            output.write_text(text, encoding="utf-8")
        except OSError as error:
            _stop(f"cannot write {output}: {error.strerror}", EXIT_USAGE)
    if result.failed:
        raise typer.Exit(EXIT_CHECKS_FAILED)
