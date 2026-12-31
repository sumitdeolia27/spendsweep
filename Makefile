.DEFAULT_GOAL := help
.PHONY: help setup check demo dashboard mock-up mock-down image image-test image-scan manifests kind-up kind-demo kind-test kind-down lab-up lab-record lab-status lab-report lab-down roles-down wheel-test nightly-on nightly-email nightly-off

# Where uv and install-node.sh put their programs. A new Ubuntu finds them only after a new login.
export PATH := $(HOME)/.local/bin:$(PATH)

# --no-sync: use what `make setup` installed, so `check` never needs the network.
RUN := uv run --no-sync

help:
	@echo "make setup   install the locked packages and build the dashboard (needs the network)"
	@echo "make check   format, lint, types, tests, shell scripts (no network)"
	@echo "make demo    start a mock AWS, plant waste, scan it, stop the mock"
	@echo "make dashboard   the same mock and waste, shown in the browser until Ctrl+C"
	@echo "make mock-up / mock-down   keep the mock running to try commands by hand"
	@echo "make wheel-test  build the Python package and try its dashboard elsewhere (needs the network)"
	@echo "make image / image-test    build the Docker images / scan the mock with them"
	@echo "make image-scan  look for known security holes in the image"
	@echo "make manifests   check the Kubernetes files"
	@echo "make kind-up     start a small Kubernetes cluster with the nightly scan"
	@echo "make kind-demo   plant fresh waste in it and run the scan now"
	@echo "make kind-test   check that a failed scan is not tried again"
	@echo "make kind-down   delete the cluster and its data"
	@echo "make lab-up      REAL AWS, costs money: show the plan and the cost, ask, then build"
	@echo "make lab-record  save the lab's inventory again, if lab-up was killed halfway"
	@echo "make lab-status  list what the lab still has in AWS"
	@echo "make lab-report  scan the lab and write docs/accuracy.md"
	@echo "make lab-down    delete the lab and prove that nothing is left"
	@echo "make roles-down  delete the two AWS roles; first nightly-off and lab-down"
	@echo "make nightly-on  REAL AWS, free: let the nightly scan on GitHub read your account"
	@echo "make nightly-email   choose the Gmail address for the nightly message"
	@echo "make nightly-off stop trusting GitHub"

setup:
	uv sync --locked
	@node -e 'process.exit(parseInt(process.versions.node) < 24 ? 1 : 0)' 2>/dev/null || bash scripts/install-node.sh
	cd dashboard && npm ci --ignore-scripts --no-fund --no-audit && npm run build

check:
	@test -d .venv || { echo "Run 'make setup' first."; exit 1; }
	$(RUN) ruff format --check .
	$(RUN) ruff check .
	$(RUN) mypy
	$(RUN) pytest -q
	$(RUN) shellcheck scripts/*.sh
	cd dashboard && npm run check

demo:
	@bash scripts/mock.sh demo

dashboard:
	@bash scripts/mock.sh dashboard

mock-up:
	@bash scripts/mock.sh up

mock-down:
	@bash scripts/mock.sh down

wheel-test:
	@bash scripts/wheel.sh

image:
	@bash scripts/image.sh build

image-test image-scan:
	@bash scripts/image.sh $(@:image-%=%)

manifests:
	@bash scripts/image.sh manifests

kind-up kind-demo kind-test kind-down:
	@bash scripts/kind.sh $(@:kind-%=%)

lab-up lab-record lab-status lab-report lab-down:
	@bash scripts/lab.sh $(@:lab-%=%)

roles-down:
	@bash scripts/lab.sh roles-down

nightly-on nightly-email nightly-off:
	@bash scripts/nightly.sh $(@:nightly-%=%)
