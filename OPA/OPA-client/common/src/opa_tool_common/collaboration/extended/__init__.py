"""Executable tool sets for the Work plugin."""

from .. import PLUGIN_ID as PLUGIN
OWNER = frozenset(("opa_find", "opa_send", "opa_task", "opa_close"))
RECEPTION = frozenset(("opa_reply", "opa_notify"))
LOCAL = frozenset(("secretary_read", "secretary_write", "secretary_command", "secretary_external"))
ALL = OWNER | RECEPTION | LOCAL | {"workspace_read", "workspace_tool"}
