"""Shared A2X_REGISTRY_MODE parsing used by every backend entry path.

``A2X_REGISTRY_MODE`` decides route mounting (backend/app.py), registry
assembly (backend/startup.py) and CLI validation (backend/__main__.py).
A single resolver keeps the accepted value set in one place: every caller
validates instead of silently falling back, so a typo like ``Appliance``
fails fast rather than booting the deprecated dataset surface.
"""

from __future__ import annotations

import os

MODE_ENV_VAR = "A2X_REGISTRY_MODE"
GENERIC_MODE = ""
APPLIANCE_MODE = "appliance"
_VALID_MODES = (GENERIC_MODE, APPLIANCE_MODE)


def resolve_registry_mode(env: dict[str, str] | None = None) -> str:
    """Read and validate ``A2X_REGISTRY_MODE`` (defaults to the process env).

    Returns the canonical mode: ``""`` (generic) or ``"appliance"``. The
    value is stripped but otherwise case-sensitive; anything else raises
    ``ValueError`` so invalid spellings never fall back to generic.
    """
    raw = (env if env is not None else os.environ).get(MODE_ENV_VAR, "").strip()
    if raw not in _VALID_MODES:
        raise ValueError(
            f"unknown {MODE_ENV_VAR}={raw!r}; "
            f"accepts only '' (generic) or '{APPLIANCE_MODE}'"
        )
    return raw
