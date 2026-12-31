"""Commands and exit codes, nothing else."""

import os
import socket
import sqlite3
import sys
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from functools import partial
from importlib.resources import files
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from spendsweep import __version__, plan
from spendsweep.aws import Aws, SignInError
from spendsweep.config import ConfigError, Settings, load_settings
from spendsweep.engine import Scan, compare, run_checks
from spendsweep.fix.actions import UnfinishedError
from spendsweep.fix.bench import Bench
from spendsweep.fix.guard import Account, RefusedError, UnclearError, check_fixer, choose_finding
from spendsweep.fix.undo import Undoer, prune
from spendsweep.inventory import AwsInventory, InventoryError
from spendsweep.notify import NotifyError, message, send
from spendsweep.prices import (
    KNOWN_KEYS,
    PriceBook,
    PriceListError,
    built_in_prices,
    fetch_price,
    live_prices,
    price_api_region,
)
from spendsweep.report import as_json, as_table, money, redact, without_ids
from spendsweep.rules import ALL_RULES
from spendsweep.store import Store, StoreError, only_one_fixer

EXIT_TOO_MUCH_WASTE = 1
EXIT_USAGE = 2
EXIT_CHECKS_FAILED = 3
EXIT_SIGN_IN = 4
EXIT_REFUSED = 5

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,  # they can hold keys and account numbers
)
prices_app = typer.Typer(no_args_is_help=True, help="Show or refresh the prices.")
app.add_typer(prices_app, name="prices")
backups_app = typer.Typer(no_args_is_help=True, help="List or prune SpendSweep's own backups.")
app.add_typer(backups_app, name="backups")


class Format(StrEnum):
    TABLE = "table"
    JSON = "json"


ConfigOption = Annotated[Path | None, typer.Option("--config", help="Settings file.")]
FormatOption = Annotated[Format, typer.Option("--format")]
ApplyOption = Annotated[bool, typer.Option("--apply", help="Really do it. Without this: dry run.")]


def _stop(message: str, code: int) -> NoReturn:
    typer.echo(f"spendsweep: {message}", err=True)
    raise typer.Exit(code)


def _settings(config: Path | None) -> Settings:
    try:
        return load_settings(config)
    except ConfigError as error:
        _stop(str(error), EXIT_USAGE)


def _database() -> Path:
    return Path(os.environ.get("SPENDSWEEP_DB") or "spendsweep.db")


@contextmanager
def _store() -> Iterator[Store]:
    try:
        store = Store(_database())
    except StoreError as error:
        _stop(str(error), EXIT_USAGE)
    with store:
        yield store


def _sign_in(region: str, settings: Settings, *, hide_ids: bool = False) -> Aws:
    try:
        return Aws(region, settings.scanner_role_arn)
    except SignInError as error:
        why = without_ids(str(error)) if hide_ids else str(error)
        _stop(f"could not sign in to AWS: {why}", EXIT_SIGN_IN)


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


def _scan_and_save(settings: Settings, regions: tuple[str, ...], aws: Aws, store: Store) -> Scan:
    now = datetime.now(UTC)
    scan_id = uuid.uuid4().hex[:12]
    store.start_scan(scan_id, aws.account_id, now, settings.model_dump(mode="json"))
    prices = _price_book(aws, store, now)
    inventories = {name: AwsInventory(partial(aws.client, region=name), name) for name in regions}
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
    return result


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
    hide_ids: Annotated[
        bool, typer.Option("--redact", help="Hide account and resource IDs, also in the alert.")
    ] = False,
    notify: Annotated[
        bool, typer.Option("--notify", help="Also send a short message to Slack or by email.")
    ] = False,
    config: ConfigOption = None,
) -> None:
    """Look for waste. Only reads from AWS, never changes it."""
    settings = _settings(config)
    regions = tuple(dict.fromkeys(region or settings.regions))
    aws = _sign_in(regions[0], settings, hide_ids=hide_ids)
    with _store() as store:
        result = _with_history(_scan_and_save(settings, regions, aws, store), store)
    if hide_ids:
        result = redact(result)  # after saving: the database is yours and keeps the IDs

    text = _render(result, output_format)
    if output is None:
        typer.echo(text, nl=False)
    else:
        try:
            output.write_text(text, encoding="utf-8")
        except OSError as error:
            _stop(f"cannot write {output}: {error.strerror}", EXIT_USAGE)
    alert_failed = False
    if notify:
        try:
            typer.echo(send(message(result)), err=True)  # the report alone goes to stdout
        except NotifyError as error:
            alert_failed = True
            typer.echo(f"spendsweep: the alert was not sent: {error}", err=True)
    if result.failed:
        raise typer.Exit(EXIT_CHECKS_FAILED)
    if alert_failed:
        raise typer.Exit(EXIT_USAGE)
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


@app.command("plan")
def check_plan(
    file: Annotated[
        str, typer.Argument(metavar="FILE", help="What `terraform show -json` printed, or -.")
    ],
    output_format: FormatOption = Format.TABLE,
    fail_over: Annotated[
        Decimal | None,
        typer.Option(
            parser=_dollars,
            metavar="USD",
            help="Exit with 1 if it costs more than this extra a month.",
        ),
    ] = None,
    require_tag: Annotated[
        list[str] | None,
        typer.Option(help="Every new resource needs this tag. Repeat it for more."),
    ] = None,
    allow_unpriced: Annotated[
        bool, typer.Option("--allow-unpriced", help="Use --fail-over even if a price is unknown.")
    ] = False,
) -> None:
    """Check a Terraform plan before anything is built. Needs no AWS sign-in."""
    try:
        data = sys.stdin.buffer.read() if file == "-" else Path(file).read_bytes()
        result = plan.review(data, require_tag or (), built_in_prices())
    except OSError as error:
        _stop(f"cannot read {file}: {error.strerror}", EXIT_USAGE)
    except plan.PlanError as error:
        _stop(str(error), EXIT_USAGE)
    table = output_format is Format.TABLE
    typer.echo(plan.as_table(result) if table else plan.as_json(result), nl=False)
    if fail_over is not None and result.may_cost_more and not allow_unpriced:
        count = len(result.may_cost_more)
        _stop(
            f"the limit of ${money(fail_over)} cannot be checked: {count} "
            f"resource{'' if count == 1 else 's'} without a full price. "
            "Set what is missing in the code, or add --allow-unpriced",
            EXIT_CHECKS_FAILED,
        )
    if fail_over is not None and result.total > fail_over:
        _stop(f"more than the limit of ${money(fail_over)} a month", EXIT_TOO_MUCH_WASTE)
    if result.problems:
        raise typer.Exit(EXIT_TOO_MUCH_WASTE)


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


# Fixing


def _now() -> datetime:
    return datetime.now(UTC)


def _open_bench(settings: Settings, store: Store, say: Callable[[str], None]) -> Bench:
    if not settings.fixer_role_arn:
        raise RefusedError("configure fixer_role_arn before using the fixer")
    aws = Aws(settings.regions[0], settings.fixer_role_arn)
    check_fixer(Account(aws.account_id, aws.arn), settings)
    return Bench(aws, settings, store, _price_book(aws, store, _now()), clock=_now, say=say)


def _bench(config: Path | None, store: Store) -> Bench:
    settings = _settings(config)
    try:
        return _open_bench(settings, store, typer.echo)
    except SignInError as error:
        _stop(f"could not sign in to AWS: {error}", EXIT_SIGN_IN)


@contextmanager
def _guarded(*, apply: bool) -> Iterator[Store]:
    """The database, the lock for real changes, and the exit code for a refusal."""
    with _store() as store:
        try:
            if apply:
                with only_one_fixer(_database()):
                    yield store
            else:
                yield store
        except RefusedError as error:
            _stop(f"refused: {error}", EXIT_REFUSED)
        except StoreError as error:
            _stop(f"refused: {error}", EXIT_REFUSED)
        except (InventoryError, UnfinishedError) as error:
            _stop(str(error), EXIT_CHECKS_FAILED)
        except sqlite3.Error as error:
            _stop(
                f"the database failed: {error}. If a change was running, look at the resource "
                "in AWS and at `spendsweep backups list`",
                EXIT_CHECKS_FAILED,
            )
        except UnclearError as error:
            _stop(str(error), EXIT_USAGE)


def _ask_for(resource_id: str) -> str:
    try:
        answer: str = typer.prompt(f"Type {resource_id} to go on", default="", show_default=False)
    except typer.Abort:
        return ""  # nobody is there to answer
    return answer


@app.command()
def fix(
    resource_id: Annotated[str, typer.Argument(help="The full ID, from `show --format json`.")],
    rule: Annotated[str | None, typer.Option(help="Which check's fix, if two apply.")] = None,
    apply: ApplyOption = False,
    config: ConfigOption = None,
) -> None:
    """Fix one problem from the last scan. Only shows the plan unless you add --apply."""
    with _guarded(apply=apply) as store:
        bench = _bench(config, store)
        if apply:
            bench.finish_earlier_actions()
        last = store.load_scan(account_id=bench.account.id)
        if last is None:
            _stop("no scan saved for this account yet; run `spendsweep scan`", EXIT_USAGE)
        finding = choose_finding(last, resource_id, rule)
        fixer = bench.fixer(finding.region)
        if not apply:
            fixer.dry_run(last, finding)
            typer.echo("Dry run: nothing was changed. Add --apply to do it.")
            return
        action = fixer.apply(last, finding, lambda: _ask_for(resource_id))
    typer.echo(f"{action.status}: {action.reason or 'done and checked'}")
    if action.status != "verified":
        raise typer.Exit(EXIT_CHECKS_FAILED)
    typer.echo(f"To undo: spendsweep undo {action.id} --apply")


@app.command()
def undo(
    action_id: Annotated[str, typer.Argument(help="Printed by `fix --apply`.")],
    apply: ApplyOption = False,
    config: ConfigOption = None,
) -> None:
    """Undo one fix. Only shows the plan unless you add --apply."""
    with _guarded(apply=apply) as store:
        bench = _bench(config, store)
        if apply:
            bench.finish_earlier_actions()
        found = store.action(action_id)
        if found is None:
            _stop(f"no fix {action_id}", EXIT_USAGE)
        action, account_id = found
        undoer = Undoer(
            account=bench.account,
            settings=bench.settings,
            store=store,
            changer=bench.changer(action.region),
            clock=_now,
            say=typer.echo,
        )
        if not apply:
            undoer.dry_run(action, account_id)
            typer.echo("Dry run: nothing was changed. Add --apply to do it.")
            return
        restored = undoer.apply(action, account_id, lambda: _ask_for(action.resource_id))
    typer.echo(f"undone: {restored} is back")


@backups_app.command("list")
def backups_list(config: ConfigOption = None) -> None:
    """List the backups SpendSweep made, and what they cost."""
    with _guarded(apply=False) as store:
        settings = _settings(config)
        aws = _sign_in(settings.regions[0], settings)
        bench = Bench(
            aws, settings, store, _price_book(aws, store, _now()), clock=_now, say=typer.echo
        )
        backups = bench.backups()
        for region, backup in backups:
            per_gb = bench.prices.get(region, "snapshot:gb")
            size = backup.snapshot.size_gb
            cost = "unknown" if per_gb is None else f"up to ${money(per_gb * size)} a month"
            expires = backup.expires or "never (no readable date)"
            typer.echo(
                f"{backup.snapshot.id}  of {backup.source}  {size} GB  {region}  "
                f"expires {expires}  {cost}"
            )
    if not backups:
        typer.echo("No backups.")


@backups_app.command("prune")
def backups_prune(apply: ApplyOption = False, config: ConfigOption = None) -> None:
    """Delete expired backups. Only lists them unless you add --apply."""
    with _guarded(apply=apply) as store:
        bench = _bench(config, store)
        today = _now().date()
        expired = [(region, b) for region, b in bench.backups() if b.expired(today)]
        if not expired:
            typer.echo("No expired backups.")
            return
        for _, backup in expired:
            typer.echo(f"{backup.snapshot.id}  of {backup.source}  expired {backup.expires}")
        if apply and _ask_for(f"delete {len(expired)}") != f"delete {len(expired)}":
            raise RefusedError("the typed text does not match")
        problems = []
        for region, backup in expired:
            try:
                action = prune(
                    backup,
                    bench.changer(region),
                    today,
                    dry_run=not apply,
                    store=store,
                    account=bench.account,
                    settings=bench.settings,
                    region=region,
                )
            except RefusedError as error:
                problems.append(str(error))  # one stuck backup must not keep the others
                continue
            if apply:
                typer.echo(f"deleted {backup.snapshot.id}")
                pruned = {**action.undo, "backup_pruned": True}
                store.update_action(replace(action, undo=pruned), _now())
        if problems:
            raise RefusedError("; ".join(problems))
        if not apply:
            typer.echo("Dry run: nothing was deleted. Add --apply to do it.")


# The dashboard


def _scan_for_dashboard(settings: Settings, store: Store) -> Scan:
    aws = Aws(settings.regions[0], settings.scanner_role_arn)
    return _scan_and_save(settings, settings.regions, aws, store)


@app.command()
def serve(
    port: Annotated[int, typer.Option(min=1, max=65535)] = 8787,
    config: ConfigOption = None,
) -> None:
    """Show the last scan in a browser. Only this computer can open it."""
    import uvicorn  # here, because the other commands do not need a web server

    from spendsweep.web.app import create_app

    settings = _settings(config)
    if not (files("spendsweep.web") / "static" / "app.js").is_file():
        _stop("the dashboard is not built yet; run `make setup`", EXIT_USAGE)
    with _store():
        pass  # a database that cannot be used should stop us now, not on the first page
    web = create_app(
        _database(),
        settings,
        partial(_open_bench, settings),
        partial(_scan_for_dashboard, settings),
    )
    with socket.socket() as door:
        door.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            door.bind(("127.0.0.1", port))
        except OSError as error:
            _stop(f"cannot use port {port}: {error.strerror}. Try --port", EXIT_USAGE)
        typer.echo(f"Dashboard: http://127.0.0.1:{port}  (Ctrl+C stops it)")
        server = uvicorn.Server(uvicorn.Config(web, log_level="warning", access_log=False))
        with suppress(KeyboardInterrupt):  # the normal way to stop it
            server.run(sockets=[door])
    if web.state.desk.busy:
        typer.echo("A fix was still running. The next fix finishes or reports it first.", err=True)
