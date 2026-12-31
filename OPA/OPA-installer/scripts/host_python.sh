#!/usr/bin/env bash
set -euo pipefail
scripts="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
home="${OPA_HOST_HOME:?Specify the host workspace}"
python="$(uv run --no-project --python 3.12 python -I -B -c '
from pathlib import Path
import json, os, sys
sys.path.insert(0, sys.argv[1])
from host_versions import CURRENT
profile = os.getenv("OPA_ACCEPTANCE_HOME")
if profile:
    print(json.loads((Path(profile) / "acceptance.json").read_bytes())["gateway_python"])
else:
    print(Path(os.environ["OPA_HOST_HOME"]) / CURRENT["venv"] / "bin/python")
' "$scripts")"
[[ -x "$python" ]] || { echo 'Run bash scripts/setup.sh first.' >&2; exit 1; }
exec "$python" "$@"
