.DEFAULT_GOAL := help
.PHONY: help setup check

# --no-sync: use what `make setup` installed, so `check` never needs the network.
RUN := uv run --no-sync

help:
	@echo "make setup   install the locked packages (needs the network)"
	@echo "make check   format, lint, types, tests, shell scripts (no network)"

setup:
	uv sync --locked

check:
	@test -d .venv || { echo "Run 'make setup' first."; exit 1; }
	$(RUN) ruff format --check .
	$(RUN) ruff check .
	$(RUN) mypy
	$(RUN) pytest -q
	$(RUN) shellcheck scripts/*.sh
