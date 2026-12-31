"""Deployment selection for the OPA Work plugin."""


def uses_work_plugin(config):
    """Select Work from its actual deployment, before registering Web or Direct."""
    personal = config.get("personal_web", False)
    fixed = "service_config" in config
    if not isinstance(personal, bool) or (fixed and (personal or config.get("web_account_login"))):
        raise ValueError("select either personal Web or a fixed Work deployment")
    if fixed and not isinstance(config["service_config"], dict):
        raise ValueError("fixed Work requires service_config")
    # Never silently turn an obsolete deployment selector into an ordinary session.
    if "contract_version" in config or "phase2" in config:
        raise ValueError("retired OPA selector; use personal_web or service_config")
    if not (personal or fixed):
        if any(k in config for k in ("service_factory", "verify_isolation")):
            raise ValueError("Work requires personal_web or service_config")
        return False
    if config.get("mode") != "collaboration" or config.get("adapter") != "extensions_v2":
        raise ValueError("Work requires native collaboration")
    if "peer_binding" in config:
        raise ValueError("Work requires Relay")
    if config.get("dispatch_reports", []) != []:
        raise ValueError("Service does not support usage/delivery dispatch events")
    return True
