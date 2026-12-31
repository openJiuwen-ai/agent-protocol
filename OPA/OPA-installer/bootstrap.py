"""Loaded by the installed entry points, in either Gateway loader order."""
import os
import sys
from pathlib import Path


def activate():
    root = Path(__file__).resolve().parent
    lib = root / "lib"
    for name in ("opa_tool_common", "opa_gateway_plugins", "opa_service"):
        module = sys.modules.get(name)
        if module and not Path(module.__file__).resolve().is_relative_to(lib):
            raise ImportError(f"Another instance already loaded {name}")
    # No .pth or venv changes. Host third-party packages take precedence.
    if str(lib) not in sys.path:
        sys.path.insert(0, str(lib))
    if str(root / "vendor") not in sys.path:
        sys.path.append(str(root / "vendor"))
    if __name__ == "opa_application" and not os.getenv("OPA_INSTANCE_PASSWORD"):
        if sys.stdin and sys.stdin.isatty():
            from getpass import getpass
            os.environ["OPA_INSTANCE_PASSWORD"] = getpass("OPA Center password: ")
        if not os.getenv("OPA_INSTANCE_PASSWORD"):
            raise RuntimeError("Set OPA_INSTANCE_PASSWORD in the Gateway service environment")


activate()
