"""Built-in image seeding for appliance mode.

The appliance ships one built-in agent carrier (``jiuwenswarm``) that is not
produced by the image-processing module. Seeding it through the image
registry keeps ``GET /api/images`` the single source for the management
plane's agent cards; the query API does not special-case static entries.

The row is system-owned (``uploaded_by="system"``). Its version is fixed to
``default`` so a jiuwenswarm package upgrade cannot create a second image
row; when the runtime spec changes, the same row is refreshed in place.
"""

from __future__ import annotations

from typing import Any, Dict

from .service import ImageService

# ══ 不可配置常量（进程内固定）════════════════════════════════════════
BUILTIN_IMAGE_NAME = "jiuwenswarm"
BUILTIN_IMAGE_FRAMEWORK = "jiuwenswarm"
# Synthetic version: the built-in carrier is not versioned by the image
# pipeline. Fixing it avoids duplicate rows when the installed package changes.
BUILTIN_IMAGE_VERSION = "default"
BUILTIN_IMAGE_DESCRIPTION = "Built-in jiuwenswarm agent runtime"

# Same shape the gateway uses for the built-in agent (supervisor sandbox,
# AgentServer on 18092). The registry stores it as an opaque runtime_spec.
BUILTIN_IMAGE_RUNTIME_SPEC: Dict[str, Any] = {
    "sandbox_type": "supervisor",
    "runtime": "python3.11",
    "rootfs": {
        "imageurl": "jiuwenswarm-agent-runtime:latest",
        "user": "agentos",
    },
    "cmds": [
        ["sh", "-c", "exec jiuwenswarm-agentserver --port 18092"],
    ],
    "probes": {
        "startup": {
            "tcpSocket": {"port": 18092},
            "initialDelaySeconds": 3,
            "periodSeconds": 3,
            "timeoutSeconds": 2,
            "failureThreshold": 6,
        },
        "liveness": {
            "tcpSocket": {"port": 18092},
            "timeoutSeconds": 2,
            "failureThreshold": 3,
        },
    },
    "cpu": 2000,
    "memory": 4096,
}

# Per-user workspace/env are added by the gateway at launch time; only the
# static runtime profile belongs to the built-in image row.
BUILTIN_IMAGE_ENV_VARS = {"JIUWENSWARM_RUNTIME_PROFILE": "agentos"}


def seed_builtin_image(svc: ImageService) -> str:
    """Create or refresh the system-owned built-in image row.

    Returns a short status string for logging (``"unchanged"`` /
    ``"created"`` / ``"updated"`` / ``"skipped"``).
    """
    return svc.ensure_system_image(
        name=BUILTIN_IMAGE_NAME,
        framework=BUILTIN_IMAGE_FRAMEWORK,
        version=BUILTIN_IMAGE_VERSION,
        description=BUILTIN_IMAGE_DESCRIPTION,
        runtime_spec=BUILTIN_IMAGE_RUNTIME_SPEC,
        access_mode=[],
        env_vars=BUILTIN_IMAGE_ENV_VARS,
    )
