"""Select tests by the actual imported Gateway checkout, including isolated smoke runs."""
from importlib.util import find_spec
import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "OPA-installer/scripts"))
from host_versions import check_host


def gateway_revision():
    spec = find_spec("agent_gateway")
    if not spec or not spec.origin:
        raise pytest.UsageError("Gateway tests require an installed Agent Gateway checkout")
    root = Path(spec.origin).resolve().parents[1]
    configured = os.getenv("OPA_GATEWAY_ROOT")
    if configured and Path(configured).resolve() != root:
        raise pytest.UsageError(f"Imported Gateway from {root}, expected {configured}")
    return check_host("gateway", root)["gateway"]["revision"]


REVISION = gateway_revision() if os.getenv("OPA_NATIVE_SDK_TEST") else None
REQUIRES_6FE = pytest.mark.skipif(
    REVISION in (None, "9ba942ac"), reason=f"requires native Gateway SDK (loaded {REVISION})"
)

# The V2 plugin uses extension hooks. Only the legacy patch modifies the host
# TUI handlers and Web dispatcher exercised by these tests.
_gateway = find_spec("agent_gateway")
REQUIRES_LEGACY_CHANNELS = pytest.mark.skipif(
    not (_gateway and _gateway.origin and
         (Path(_gateway.origin).parent / "opa_service/runtime.py").is_file()),
    reason="requires the patched Gateway 9ba942ac channel handlers",
)
