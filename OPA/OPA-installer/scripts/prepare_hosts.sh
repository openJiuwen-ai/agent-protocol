#!/usr/bin/env bash
set -euo pipefail

scripts="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
root="${OPA_HOST_HOME:?Specify the host workspace}"
gateway="${OPA_GATEWAY_ROOT:-}"
gateway_source=https://gitcode.com/openJiuwen/agent-gateway.git
swarm="${OPA_WORKSWARM_ROOT:-}"
source_repo=https://gitcode.com/openJiuwen/jiuwenswarm.git
skip_tui=false
prepare_web=false
branch_mode=default

while (($#)); do
    case "$1" in
        --gateway-root) gateway="${2:?missing Gateway path}"; shift 2 ;;
        --gateway-source) gateway_source="${2:?missing Gateway source}"; shift 2 ;;
        --oap-branch) branch_mode=on; shift ;;
        --no-oap-branch) branch_mode=off; shift ;;
        --workswarm-source) source_repo="${2:?missing WorkSwarm source}"; shift 2 ;;
        --native-root) swarm="${2:?missing native Jiuwenswarm path}"; shift 2 ;;
        --skip-tui) skip_tui=true; shift ;;
        --web) prepare_web=true; shift ;;
        --no-web) prepare_web=false; shift ;;
        --personal-web) prepare_web=true; shift ;;
        -h|--help)
            echo "Usage: bash scripts/setup.sh [--oap-branch|--no-oap-branch] [--gateway-root PATH] [--gateway-source URL_OR_PATH] [--workswarm-source URL_OR_PATH] [--native-root PATH] [--skip-tui] [--web|--personal-web|--no-web]"
            exit 0 ;;
        *) printf 'Unknown option: %s\n' "$1" >&2; exit 2 ;;
    esac
done

read -r gateway_revision swarm_version swarm_ref venv_name worker_revision target mode baseline < <(uv run --no-project --python 3.12 python -c '
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from host_versions import PAIRS, SWARM_VERSION
from gateway_source import resolve_gateway
pair = PAIRS[SWARM_VERSION]
gateway = resolve_gateway(pair["gateway"], sys.argv[2], {"on": True, "off": False}.get(sys.argv[3]),
                          Path(sys.argv[4]) if sys.argv[4] else None)
print(gateway["revision"], SWARM_VERSION, pair["jiuwenswarm"]["ref"], pair["venv"],
      gateway.get("worker_dependency", "-")[:9], gateway["commit"],
      "--oap-branch" if gateway.get("branch") else "--no-oap-branch", pair["gateway"]["revision"])
' "$scripts" "$gateway_source" "$branch_mode" "$gateway")
export OPA_SOURCE_GATEWAY_COMMIT="$target"
venv="$root/$venv_name"
python="$venv/bin/python"
[[ -x "$python" ]] || uv venv --python 3.12 "$venv"
variant=native
gateway="${gateway:-$root/.test-runtime/gateway-$variant-$gateway_revision}"
swarm="${swarm:-$root/.test-runtime/jiuwenswarm-$swarm_version}"
for command in git uv openssl; do
    command -v "$command" >/dev/null || { echo "Required command missing: $command" >&2; exit 1; }
done
if ! "$skip_tui"; then
    for command in node npm; do
        command -v "$command" >/dev/null || { echo "Required command missing: $command" >&2; exit 1; }
    done
fi

if [[ ! -d "$swarm" ]]; then
    mkdir -p -- "$(dirname -- "$swarm")"
    GIT_LFS_SKIP_SMUDGE=1 git -c http.proxy= clone --single-branch --branch "$swarm_ref" -- "$source_repo" "$swarm"
fi
if [[ ! -f "$swarm/jiuwenswarm/runtime/client_tools.py" ]]; then
    echo 'Native Jiuwenswarm with ClientTool support required; set --native-root.' >&2
    exit 1
fi

export UV_CACHE_DIR="${UV_CACHE_DIR:-$root/.test-runtime/uv-cache}"
export TMPDIR="$root/.test-runtime/tmp"
mkdir -p -- "$TMPDIR" "$root/.runtime"
"$python" "$scripts/prepare_gateway_checkout.py" --gateway "$gateway" --source "$gateway_source" --target "$target" "$mode"
gateway="$(cd -- "$gateway" && pwd)"
sdk="$gateway"
if [[ "$worker_revision" != - ]]; then
    sdk="${OPA_WORKER_GATEWAY_ROOT:-$root/.test-runtime/worker-gateway-$worker_revision}"
    "$python" "$scripts/prepare_gateway_checkout.py" --worker-sdk --gateway "$sdk" --source "$gateway_source"
fi
worker_override="$root/.runtime/native-worker-override-$swarm_version.txt"
"$python" "$scripts/host_overrides.py" --gateway "$gateway" --native "$swarm" --output "$root/.runtime/native-gateway-override-$swarm_version.txt" --worker-output "$worker_override" --worker-sdk "$sdk"
"$python" "$scripts/source_dependencies.py" --gateway "$gateway" --overrides "$root/.runtime/native-gateway-override-$swarm_version.txt"
worker="$root/.test-runtime/worker-$swarm_version"
[[ -x "$worker/bin/python" ]] || uv venv --python 3.12 "$worker"
"$worker/bin/python" "$scripts/source_dependencies.py" --gateway "$sdk" --overrides "$worker_override" --worker "$swarm"
for interpreter in "$python" "$worker/bin/python"; do
    uv --no-config pip check --python "$interpreter"
done
"$python" -I -B "$scripts/check_source_origin.py" "$gateway"
"$worker/bin/python" -I -B "$scripts/check_source_origin.py" "$gateway" --worker
if "$prepare_web"; then
    "$python" -I -B "$scripts/prepare_web.py" --native "$swarm"
fi
if ! "$skip_tui"; then
    (
        cd -- "$swarm/jiuwenswarm/channels/tui/frontend"
        npm ci
        npm run build
    )
fi
printf '%s\n' "$target" > "$root/.runtime/gateway-$swarm_version-$baseline.commit"
printf 'Acceptance environment ready at %s\n' "$venv"
