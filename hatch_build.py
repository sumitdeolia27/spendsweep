"""Stops a build whose dashboard would be an empty page. Hatchling runs this by itself."""

from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class DashboardIsBuilt(BuildHookInterface):
    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        if version == "editable":
            return  # `make setup` installs first and builds the dashboard after that
        script = Path(self.root, "src", "spendsweep", "web", "static", "app.js")
        if not script.is_file() or not script.stat().st_size:
            raise RuntimeError("the dashboard is not built yet; run `make setup` first")
