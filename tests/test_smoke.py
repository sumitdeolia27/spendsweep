from typer.testing import CliRunner

from spendsweep import __version__
from spendsweep.cli import app


def test_version_is_printed() -> None:
    result = CliRunner().invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.output == f"spendsweep {__version__}\n"
