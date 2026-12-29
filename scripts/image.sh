#!/usr/bin/env bash
# Builds the Docker images, proves that they work, or looks for known security holes in them.
# Usage: ./scripts/image.sh build | test | scan | manifests
set -euo pipefail
cd "$(dirname "$0")/.."

# Tools run as images with a fixed digest, so a moved tag cannot bring in other code.
readonly trivy="ghcr.io/aquasecurity/trivy:0.77.0@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36"
readonly kubeconform="ghcr.io/yannh/kubeconform:v0.8.0@sha256:faffaf43f95aa6425306e1ab8d6fcad72acb9049158f38e574c085ea1ec0f64e"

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
run_image() {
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
  output="$(run_image scan)"
  echo "$output"
  [[ "$output" == *"8 problems, up to \$72.84 a month. 8 of 8 checks ran."* ]]
  # A new container reads the scan back, so the volume really keeps it.
  [[ "$(run_image show)" == *"8 problems"* ]]
  echo "image: OK"
}

# Fails on a serious hole that has a fix. The scanner reads the image from a pipe, so it needs
# neither the Docker socket nor any file of this project.
find_holes() {
  docker save spendsweep:dev | docker run --rm -i --entrypoint sh "$trivy" -c \
    'cat >/tmp/image.tar && trivy image --input /tmp/image.tar --scanners vuln \
       --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 --no-progress'
  echo "image scan: OK"
}

# Compares every Kubernetes file with the official schema of the version the cluster runs.
check_manifests() {
  kubectl kustomize deploy/k8s \
    | docker run --rm -i "$kubeconform" -strict -summary -kubernetes-version 1.37.0 -
}

case "${1:-}" in
  build) build ;;
  test) test_image ;;
  scan) find_holes ;;
  manifests) check_manifests ;;
  *)
    echo "usage: $0 build | test | scan | manifests" >&2
    exit 2
    ;;
esac
