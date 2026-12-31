"""Stable command line for the Jiuwenswarm plugin installer."""
from .jiuwenswarm.install_owner import (
    install, install_collaboration, legacy_install,
    legacy_secretary_files, main, plugin_files,
)
from opa_tool_common.schemas import legacy_secretary_plugin

if __name__ == "__main__":
    main()
