"""Shared declarations for the Work plugin. No host imports here."""

WORKER_PAUSE = 12.0
PLUGIN_ID = "opa-collaboration-extended"
# Tools with bundled request/result schemas. This is not the list of enabled tools.
# Only extended.schema and the trusted per-turn grant select executable tools.
SCHEMA_TOOLS = frozenset(("opa_find", "opa_send", "opa_task", "opa_reply"))
