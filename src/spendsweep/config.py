"""spendsweep.toml into typed settings."""

import os
import tomllib
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError

DEFAULT_FILE = Path("spendsweep.toml")

Days = Annotated[int, Field(ge=0)]
Hours = Annotated[int, Field(ge=1)]


class ConfigError(Exception):
    """The settings file is missing or wrong."""


class _Section(BaseModel):
    # forbid: a misspelt setting must be an error, not a silent default
    model_config = ConfigDict(frozen=True, extra="forbid")


class Thresholds(_Section):
    unattached_days: Days = 7
    stopped_days: Days = 30
    snapshot_days: Days = 90
    idle_hours: Hours = 336
    idle_cpu_percent: Annotated[int, Field(ge=0, le=100)] = 5
    idle_network_mb_per_day: Annotated[int, Field(ge=0)] = 5
    nat_hours: Hours = 336
    lb_days: Days = 7


class FixLimits(_Section):
    max_fixes_per_day: Annotated[int, Field(ge=0)] = 5
    max_scan_age_hours: Hours = 24
    keep_backups_days: Annotated[int, Field(ge=1)] = 14


class Settings(_Section):
    regions: Annotated[tuple[str, ...], Field(min_length=1)]
    allowed_account_ids: tuple[str, ...] = ()
    scanner_role_arn: str = ""
    fixer_role_arn: str = ""
    lab: bool = False
    thresholds: Thresholds = Thresholds()
    fix: FixLimits = FixLimits()


def load_settings(path: Path | None = None) -> Settings:
    """Use `path`, then SPENDSWEEP_CONFIG, then spendsweep.toml in the current folder."""
    chosen = path or Path(os.environ.get("SPENDSWEEP_CONFIG") or DEFAULT_FILE)
    try:
        return Settings.model_validate(tomllib.loads(chosen.read_text(encoding="utf-8")))
    except OSError as error:
        raise ConfigError(f"cannot read settings file {chosen}: {error.strerror}") from error
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ConfigError(f"{chosen} is not valid TOML: {error}") from error
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
            for item in error.errors()
        )
        raise ConfigError(f"{chosen}: {problems}") from error
