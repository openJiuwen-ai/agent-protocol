#!/usr/bin/env bash
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec uv run --no-project --python 3.12 --with pip --with 'setuptools>=68' --with wheel --with cryptography \
    python -I -B "$here/linux_release.py" build "$@"
