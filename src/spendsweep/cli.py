"""Commands and exit codes, nothing else."""

from typing import Annotated

import typer

from spendsweep import __version__

app = typer.Typer(no_args_is_help=True, add_completion=False)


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
