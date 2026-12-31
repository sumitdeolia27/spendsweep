#!/usr/bin/env bash
# Builds the package from a clean copy, installs it far from this folder and opens its dashboard.
# Also proves that a package without the dashboard's script cannot be built. Needs the network.
set -euo pipefail
cd "$(dirname "$0")/.."

work="$(mktemp -d)"
server=""
trap '[[ -z "$server" ]] || kill "$server" 2>/dev/null || true; rm -rf "$work"' EXIT

mkdir "$work/source" "$work/away"
cp -R pyproject.toml uv.lock hatch_build.py src "$work/source/"
mkdir "$work/source/dashboard"
cp -R dashboard/package.json dashboard/package-lock.json dashboard/tsconfig.json dashboard/src \
  "$work/source/dashboard/"
script="$work/source/src/spendsweep/web/static/app.js"
rm -f "$script"

if uv build --wheel --out-dir "$work/broken" "$work/source" >"$work/log" 2>&1; then
  echo "wheel: a package without the dashboard was built" >&2
  exit 1
fi
if ! grep -q "the dashboard is not built yet" "$work/log"; then
  cat "$work/log" >&2
  echo "wheel: the build failed for another reason" >&2
  exit 1
fi

(cd "$work/source/dashboard" && npm ci --ignore-scripts --no-fund --no-audit && npm run build)
uv build --wheel --out-dir "$work/dist" "$work/source"

uv export --quiet --project "$work/source" --locked --no-dev --no-emit-project >"$work/locked.txt"
uv venv --quiet --python 3.13 "$work/venv"
VIRTUAL_ENV="$work/venv" uv pip install --quiet -r "$work/locked.txt" "$work"/dist/*.whl

cd "$work/away"
unset PYTHONPATH SPENDSWEEP_CONFIG
export SPENDSWEEP_DB="$work/away/new.db" port=8799
echo 'regions = ["ap-south-1"]' >spendsweep.toml
"$work/venv/bin/python" -c '
import pathlib, sys, spendsweep
assert pathlib.Path(spendsweep.__file__).is_relative_to(sys.prefix), spendsweep.__file__'
"$work/venv/bin/spendsweep" serve --port "$port" &
server=$!
for _ in $(seq 60); do
  if curl -sf -o page.html "http://127.0.0.1:$port/"; then break; fi
  kill -0 "$server" # stopped by itself: its message is above
  sleep 0.5
done
grep -q 'src="/static/app.js"' page.html
curl -sf -o app.js "http://127.0.0.1:$port/static/app.js"
cmp app.js "$script"
[[ "$(curl -sf "http://127.0.0.1:$port/api/overview")" == '{"scan":null}' ]]
echo "wheel: OK, $(wc -c <app.js) bytes of dashboard"
