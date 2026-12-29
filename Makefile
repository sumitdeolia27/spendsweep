.DEFAULT_GOAL := help
.PHONY: help setup check demo dashboard mock-up mock-down image image-test image-scan manifests kind-up kind-demo kind-test kind-down

# --no-sync: use what `make setup` installed, so `check` never needs the network.
RUN := uv run --no-sync

help:
	@echo "make setup   install the locked packages (needs the network)"
	@echo "make check   format, lint, types, tests, shell scripts (no network)"
	@echo "make demo    start a mock AWS, plant waste, scan it, stop the mock"
	@echo "make dashboard   the same mock and waste, shown in the browser until Ctrl+C"
	@echo "make mock-up / mock-down   keep the mock running to try commands by hand"
	@echo "make image / image-test    build the Docker images / scan the mock with them"
	@echo "make image-scan  look for known security holes in the image"
	@echo "make manifests   check the Kubernetes files"
	@echo "make kind-up     start a small Kubernetes cluster with the nightly scan"
	@echo "make kind-demo   plant fresh waste in it and run the scan now"
	@echo "make kind-test   check that a failed scan is not tried again"
	@echo "make kind-down   delete the cluster and its data"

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

dashboard:
	@bash scripts/mock.sh dashboard

mock-up:
	@bash scripts/mock.sh up

mock-down:
	@bash scripts/mock.sh down

image:
	@bash scripts/image.sh build

image-test image-scan:
	@bash scripts/image.sh $(@:image-%=%)

manifests:
	@bash scripts/image.sh manifests

kind-up kind-demo kind-test kind-down:
	@bash scripts/kind.sh $(@:kind-%=%)
