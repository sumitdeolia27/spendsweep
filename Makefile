.DEFAULT_GOAL := help
.PHONY: help setup check demo mock-up mock-down

# --no-sync: use what `make setup` installed, so `check` never needs the network.
RUN := uv run --no-sync

help:
	@echo "make setup   install the locked packages (needs the network)"
	@echo "make check   format, lint, types, tests, shell scripts (no network)"
	@echo "make demo    start a mock AWS, plant waste, scan it, stop the mock"
	@echo "make mock-up / mock-down   keep the mock running to try commands by hand"

setup:
	uv sync --locked

check:
	@test -d .venv || { echo "Run 'make setup' first."; exit 1; }
	$(RUN) ruff format --check .
	$(RUN) ruff check .
	$(RUN) mypy
	$(RUN) pytest -q
	$(RUN) shellcheck scripts/*.sh

demo:
	@bash scripts/mock.sh demo

mock-up:
	@bash scripts/mock.sh up

mock-down:
	@bash scripts/mock.sh down
