"""Commands and exit codes, nothing else."""

import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from spendsweep import __version__
from spendsweep.aws import Aws, SignInError
from spendsweep.config import ConfigError, Settings, load_settings
from spendsweep.engine import Scan, compare, run_checks
from spendsweep.inventory import AwsInventory, InventoryError
from spendsweep.prices import (
    KNOWN_KEYS,
    PriceBook,
    PriceListError,
    built_in_prices,
    fetch_price,
    live_prices,
    price_api_region,
)
from spendsweep.report import as_json, as_table
from spendsweep.rules import ALL_RULES
from spendsweep.store import Store, StoreError

EXIT_TOO_MUCH_WASTE = 1
EXIT_USAGE = 2
EXIT_CHECKS_FAILED = 3
EXIT_SIGN_IN = 4

app = typer.Typer(no_args_is_help=True, add_completion=False)
prices_app = typer.Typer(no_args_is_help=True, help="Show or refresh the prices.")
app.add_typer(prices_app, name="prices")


class Format(StrEnum):
    TABLE = "table"
    JSON = "json"


ConfigOption = Annotated[Path | None, typer.Option("--config", help="Settings file.")]
FormatOption = Annotated[Format, typer.Option("--format")]


def _stop(message: str, code: int) -> NoReturn:
    typer.echo(f"spendsweep: {message}", err=True)
    raise typer.Exit(code)


def _settings(config: Path | None) -> Settings:
    try:
        return load_settings(config)
    except ConfigError as error:
        _stop(str(error), EXIT_USAGE)


@contextmanager
def _store() -> Iterator[Store]:
    try:
        store = Store(Path(os.environ.get("SPENDSWEEP_DB") or "spendsweep.db"))
    except StoreError as error:
        _stop(str(error), EXIT_USAGE)
    with store:
        yield store


def _sign_in(region: str, settings: Settings) -> Aws:
    try:
        return Aws(region, settings.scanner_role_arn)
    except SignInError as error:
        _stop(f"could not sign in to AWS: {error}", EXIT_SIGN_IN)


def _uses_mock() -> bool:
    return bool(os.environ.get("AWS_ENDPOINT_URL"))


def _price_book(aws: Aws, store: Store, now: datetime) -> PriceBook:
    if _uses_mock():  # it has no price list, and the demo total must not move
        return built_in_prices()
    return live_prices(partial(aws.client, "pricing"), store, now)


def _with_history(scan: Scan, store: Store) -> Scan:
    before = store.scan_before(scan)
    return replace(
        scan,
        first_seen=store.first_seen(scan.account_id),
        change=compare(before, scan) if before else None,
    )


def _render(scan: Scan, output_format: Format) -> str:
    return as_json(scan) if output_format is Format.JSON else as_table(scan)


def _dollars(text: str) -> Decimal:
    try:
        usd = Decimal(text)
    except InvalidOperation:
        raise typer.BadParameter("must be a number of dollars, such as 50") from None
    if not usd.is_finite() or usd < 0:
        raise typer.BadParameter("must be zero or more")
    return usd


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
    output_format: FormatOption = Format.TABLE,
    output: Annotated[Path | None, typer.Option(help="Write the report to this file.")] = None,
    fail_over: Annotated[
        Decimal | None,
        typer.Option(
            parser=_dollars, metavar="USD", help="Exit with 1 if waste is above this a month."
        ),
    ] = None,
    config: ConfigOption = None,
) -> None:
    """Look for waste. Only reads from AWS, never changes it."""
    settings = _settings(config)
    regions = tuple(dict.fromkeys(region or settings.regions))
    aws = _sign_in(regions[0], settings)
    with _store() as store:
        now = datetime.now(UTC)
        scan_id = uuid.uuid4().hex[:12]
        store.start_scan(scan_id, aws.account_id, now, settings.model_dump(mode="json"))
        prices = _price_book(aws, store, now)
        inventories = {
            name: AwsInventory(partial(aws.client, region=name), name) for name in regions
        }
        checks, findings = run_checks(ALL_RULES, inventories, settings.thresholds, prices, now)
        result = Scan(
            account_id=aws.account_id,
            regions=regions,
            started_at=now,
            checks=checks,
            findings=findings,
            price_source=prices.source,
            lab=settings.lab,
            id=scan_id,
            notes=tuple(prices.notes),
        )
        store.finish_scan(result, datetime.now(UTC))
        result = _with_history(result, store)

    text = _render(result, output_format)
    if output is None:
        typer.echo(text, nl=False)
    else:
        try:
            output.write_text(text, encoding="utf-8")
        except OSError as error:
            _stop(f"cannot write {output}: {error.strerror}", EXIT_USAGE)
    if result.failed:
        raise typer.Exit(EXIT_CHECKS_FAILED)
    if fail_over is not None and result.total.usd > fail_over:
        raise typer.Exit(EXIT_TOO_MUCH_WASTE)


@app.command()
def show(
    scan_id: Annotated[str | None, typer.Argument(help="The last scan if left out.")] = None,
    output_format: FormatOption = Format.TABLE,
    config: ConfigOption = None,
) -> None:
    """Show a saved scan again, without asking AWS."""
    if config is not None:
        _settings(config)
    with _store() as store:
        saved = store.load_scan(scan_id)
        if saved is None:
            _stop(f"no scan {scan_id}" if scan_id else "no scan saved yet", EXIT_USAGE)
        typer.echo(_render(_with_history(saved, store), output_format), nl=False)


@prices_app.command("show")
def prices_show(config: ConfigOption = None) -> None:
    """Show each price and where it comes from."""
    settings = _settings(config)
    aws = None if _uses_mock() else _sign_in(settings.regions[0], settings)
    with _store() as store:
        prices = _price_book(aws, store, datetime.now(UTC)) if aws else built_in_prices()
        for region in settings.regions:
            for key in KNOWN_KEYS:
                answer = prices.find(region, key)
                usd, source = answer or ("unknown", "")
                typer.echo(f"{region:<12}  {key:<18}  {usd!s:>10}  {source}".rstrip())
        for note in prices.notes:
            typer.echo(note)


@prices_app.command("refresh")
def prices_refresh(config: ConfigOption = None) -> None:
    """Get every price from AWS now. Stops at an answer that is not clear."""
    settings = _settings(config)
    if _uses_mock():
        _stop("the mock AWS has no price list; unset AWS_ENDPOINT_URL", EXIT_USAGE)
    aws = _sign_in(settings.regions[0], settings)
    with _store() as store:
        for region in settings.regions:
            client = aws.client("pricing", price_api_region(region))
            for key in KNOWN_KEYS:
                try:
                    usd = fetch_price(client, region, key)
                except (InventoryError, PriceListError) as error:
                    _stop(f"{region}: {error}", EXIT_CHECKS_FAILED)
                store.save_price(region, key, usd, datetime.now(UTC))
                typer.echo(f"{region:<12}  {key:<18}  {usd!s:>10}")
