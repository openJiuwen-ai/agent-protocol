"""Resolve source inputs relative to the OPA extension, independently of cwd."""
import json
import os
from pathlib import Path


INSTALLER = Path(__file__).resolve().parents[1]
ROOT = INSTALLER.parent
DEFAULTS = {
    "service": "service",
    "common": "plugins/common",
    "gateway": "plugins/gateway",
    "worker": "plugins/worker",
    "ca": "installer/config/opa-ioa-ca.crt",
    "examples": "examples",
    "host": "examples/opa-quickstart",
}


def load_paths(root):
    config = root / INSTALLER.name / "config/opa-layout.json"
    overrides = json.loads(config.read_bytes()) if config.is_file() else {}
    if not isinstance(overrides, dict) or overrides.keys() - DEFAULTS.keys():
        raise ValueError(f"Invalid source layout: {config}")
    paths = {}
    for key, value in (DEFAULTS | overrides).items():
        path = Path(value)
        if (path.anchor or not path.parts or ".." in path.parts
                or not (root / path).resolve().is_relative_to(root.resolve())):
            raise ValueError(f"Invalid OPA source path for {key}: {value}")
        paths[key] = root / path
    return paths


PATHS = load_paths(ROOT)
SERVICE, COMMON, WORKER, GATEWAY = (PATHS[k] for k in ("service", "common", "worker", "gateway"))
GATEWAY_PROJECTS = (SERVICE, COMMON, GATEWAY)
WORKER_PROJECTS = (COMMON, WORKER)
PROJECTS = (SERVICE, COMMON, WORKER, GATEWAY)


def host_home():
    return Path(os.environ.get("OPA_HOST_HOME") or PATHS["host"]).resolve()
