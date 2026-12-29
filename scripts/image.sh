#!/usr/bin/env bash
# Builds the Docker images, or proves that they work.
# Usage: ./scripts/image.sh build | test
set -euo pipefail
cd "$(dirname "$0")/.."

readonly net=spendsweep-image-test
readonly keys=(-e AWS_ACCESS_KEY_ID=testing -e AWS_SECRET_ACCESS_KEY=testing
  -e AWS_SESSION_TOKEN=testing -e AWS_ENDPOINT_URL=http://mock-aws:5000)

build() {
  docker build -f deploy/Dockerfile -t spendsweep:dev .
  docker build -f deploy/Dockerfile -t spendsweep-mock:dev --target mock .
  docker image ls --filter reference='spendsweep*'
}

clean() {
  docker rm -f "$net" >/dev/null 2>&1 || true
  docker volume rm "$net" >/dev/null 2>&1 || true
  docker network rm "$net" >/dev/null 2>&1 || true
}

# The image as strictly as in Kubernetes: nothing can be written except the database volume.
scan() {
  docker run --rm --read-only --user 10001 --cap-drop ALL --security-opt no-new-privileges \
    --network "$net" "${keys[@]}" -v "$net:/data" \
    -v "$PWD/spendsweep.lab.toml:/etc/spendsweep/spendsweep.toml:ro" \
    spendsweep:dev "$@" --config /etc/spendsweep/spendsweep.toml
}

test_image() {
  local output
  clean
  trap clean EXIT
  docker network create "$net" >/dev/null
  docker run -d --name "$net" --network "$net" --network-alias mock-aws \
    --read-only --tmpfs /tmp spendsweep-mock:dev >/dev/null
  docker exec "$net" python -c '
import time, urllib.request
for _ in range(60):
    try:
        urllib.request.urlopen("http://127.0.0.1:5000/moto-api/", timeout=5)
        break
    except OSError:
        time.sleep(1)
else:
    raise SystemExit("the mock AWS did not answer")'
  docker exec "${keys[@]}" "$net" python scripts/seed_mock.py >/dev/null
  output="$(scan scan)"
  echo "$output"
  [[ "$output" == *"8 problems, up to \$72.84 a month. 8 of 8 checks ran."* ]]
  # A new container reads the scan back, so the volume really keeps it.
  [[ "$(scan show)" == *"8 problems"* ]]
  echo "image: OK"
}

case "${1:-}" in
  build) build ;;
  test) test_image ;;
  *)
    echo "usage: $0 build | test" >&2
    exit 2
    ;;
esac
