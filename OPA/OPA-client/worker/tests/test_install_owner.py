def test_legacy_plugin_install(tmp_path, monkeypatch):
    from opa_tool.install_owner import legacy_install
    from jiuwenswarm.server.runtime import extension_package_manager as packages
    monkeypatch.setattr(packages, "get_local_root", lambda kind: tmp_path)
    installed = []
    monkeypatch.setattr(packages, "install_plugin_package", installed.append)
    legacy_install()
    legacy_install()
    assert (tmp_path / "opa-owner/owner.py").is_file()
    assert installed == [{"id":"opa-owner"}] * 2
    legacy_install(commands=True)
    assert installed[-2:] == [{"id": "opa-owner"}, {"id": "opa-skill"}]
    assert (tmp_path / "opa-skill/manifest.json").is_file()
    assert set(p.name for p in tmp_path.iterdir()) == {"opa-owner", "opa-skill"}


def test_plugins_keep_roles_separate(tmp_path, monkeypatch):
    import json
    from opa_tool.install_owner import install
    from jiuwenswarm.server.runtime import extension_package_manager as packages

    monkeypatch.setattr(packages, "get_local_root", lambda kind: tmp_path)
    installed = []
    monkeypatch.setattr(packages, "install_plugin_package", installed.append)
    install()
    assert installed == [{"id": "opa-collaboration-owner"}, {"id": "opa-collaboration-secretary"}]
    shared = {"opa_find", "opa_send", "opa_task", "opa_close"}
    for role, expected in (("owner", shared), ("secretary", shared | {"opa_notify", "opa_reply"})):
        path = tmp_path / ("opa-collaboration-" + role)
        manifest = json.loads((path / "manifest.json").read_bytes())
        assert set(manifest["metadata"]["plugin_runtime"]["direct_tools"]) == expected
        assert len(manifest["tools"]) == len(expected)
        compile((path / "owner.py").read_bytes(), "owner.py", "exec")


def test_secretary_rail_filters_late_tools_and_denies_direct_batches():
    import asyncio
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock
    import pytest
    from opa_tool.install_owner import plugin_files

    def build(role):
        assets = plugin_files(role)
        namespace = {}
        exec(compile(assets["owner.py"], "owner.py", "exec"), namespace)
        find = namespace[role.title() + "OpaFind"]().card.input_params
        assert find["properties"]["cursor"] == {"type": "string"}
        assert find["anyOf"] == [{"required": ["exact_match"]}, {"required": ["intent"]}]
        assert assets["SKILL.md"].splitlines()[-1].decode() in namespace[role.title() + "OpaSend"]().card.description
        return namespace["RoleRail"]()

    cards = [NS(name="opa_reply")]
    execute = AsyncMock()
    manager = NS(list=lambda: cards, list_tool_info=None, execute=execute)
    agent = NS(ability_manager=manager)
    guard = build("secretary")
    guard.init(agent)
    cards += [NS(name="bash"), NS(name="read_file")]
    assert [c.name for c in manager.list()] == ["opa_reply"]
    with pytest.raises(ValueError):
        asyncio.run(manager.execute(None, cards, None))
    execute.assert_not_called()
    asyncio.run(manager.execute(None, cards[0], None))
    execute.assert_awaited_once()
    with pytest.raises(PermissionError):
        build("owner").init(agent)
    with pytest.raises(PermissionError):
        asyncio.run(guard.before_tool_call(NS(inputs=NS(tool_name="read_file"))))


def test_work_install_selects_one_plugin(monkeypatch):
    from opa_tool.jiuwenswarm import install_owner

    calls = []
    monkeypatch.setattr(install_owner, "_install", lambda plugin, **kwargs: calls.append(plugin))
    monkeypatch.setattr("sys.argv", ["install_owner", "--collaboration"])
    install_owner.main()
    assert calls == ["opa-collaboration-extended"]
