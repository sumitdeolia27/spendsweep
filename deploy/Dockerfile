# Two images from one file:
#   docker build -f deploy/Dockerfile -t spendsweep:dev .
#   docker build -f deploy/Dockerfile -t spendsweep-mock:dev --target mock .
ARG PYTHON=python:3.13-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f

# The dashboard: React and TypeScript in, one file out. Node never reaches the final image.
FROM node:24-trixie-slim@sha256:fc3d17e5f2086c620cceb5410af6a7b1e44e6e3079865fbd991101784c896fe6 AS dashboard
WORKDIR /app/dashboard
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci --ignore-scripts --no-fund --no-audit
COPY dashboard ./
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

# Installs the locked packages. uv itself never reaches the final image.
FROM ${PYTHON} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY hatch_build.py ./
COPY src ./src
COPY --from=dashboard /app/src/spendsweep/web/static/app.js ./src/spendsweep/web/static/
RUN uv sync --locked --no-dev --no-editable

# The same, plus moto. Only for the mock AWS.
FROM build AS build-mock
RUN uv sync --locked --no-editable --no-install-package mypy --no-install-package ruff \
    --no-install-package hypothesis --no-install-package shellcheck-py

FROM ${PYTHON} AS base
# Nothing is installed after this point, and old libraries inside pip have known security holes.
RUN python -m pip uninstall --yes --root-user-action=ignore pip \
    && rm -rf /usr/local/lib/python3.13/ensurepip
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /tmp app \
    && install -d -o 10001 -g 10001 /data
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

FROM base AS mock
COPY --from=build-mock /app/.venv /app/.venv
COPY scripts/seed_mock.py scripts/without.py ./scripts/
# Without this, about 1,350 built-in snapshots would look like yours.
ENV MOTO_EC2_LOAD_DEFAULT_AMIS=false
USER 10001:10001
EXPOSE 5000
CMD ["moto_server", "-H", "0.0.0.0", "-p", "5000"]

# Last, so that a build without --target makes this one.
FROM base AS final
COPY --from=build /app/.venv /app/.venv
ENV SPENDSWEEP_DB=/data/spendsweep.db
USER 10001:10001
VOLUME /data
ENTRYPOINT ["spendsweep"]
CMD ["--help"]
