"""Built-in jiuwenswarm image seeding (appliance mode)."""

from __future__ import annotations

import pytest

from a2x_registry.image.builtin import (
    BUILTIN_IMAGE_FRAMEWORK,
    BUILTIN_IMAGE_NAME,
    BUILTIN_IMAGE_RUNTIME_SPEC,
    BUILTIN_IMAGE_VERSION,
    seed_builtin_image,
)
from a2x_registry.image.errors import ImageValidationError


def _rows(image_svc):
    rows, _ = image_svc.query(name=BUILTIN_IMAGE_NAME)
    return rows


def test_seed_creates_system_default_row(image_svc):
    assert seed_builtin_image(image_svc) == "created"

    rows = _rows(image_svc)
    assert len(rows) == 1
    row = rows[0]
    assert row["name"] == BUILTIN_IMAGE_NAME
    assert row["framework"] == BUILTIN_IMAGE_FRAMEWORK
    assert row["version"] == BUILTIN_IMAGE_VERSION == "default"
    assert row["framework_version"] == "default"
    assert row["is_default"] is True
    assert row["uploaded_by"] == "system"
    assert row["source"] == "system"
    assert row["created_at"] == ""
    assert row["update_time"] == ""
    assert row["runtime_spec"] == BUILTIN_IMAGE_RUNTIME_SPEC


def test_seed_is_idempotent(image_svc):
    seed_builtin_image(image_svc)
    first = _rows(image_svc)[0]

    assert seed_builtin_image(image_svc) == "unchanged"

    rows = _rows(image_svc)
    assert len(rows) == 1
    assert rows[0]["created_at"] == ""
    assert rows[0]["version"] == first["version"]


def test_seed_replaces_legacy_system_version(image_svc):
    image_svc.register_image(
        name=BUILTIN_IMAGE_NAME,
        version="1.0.0",
        runtime_spec=BUILTIN_IMAGE_RUNTIME_SPEC,
        uploaded_by="system",
        framework=BUILTIN_IMAGE_FRAMEWORK,
    )

    assert seed_builtin_image(image_svc) == "updated"

    rows = _rows(image_svc)
    assert [row["version"] for row in rows] == ["default"]
    assert rows[0]["created_at"] == ""
    assert rows[0]["is_default"] is True


def test_seed_preserves_operator_default_on_other_version(image_svc):
    """运维把默认版本改成自己上传的行后，再次预置不得覆盖该选择。"""
    assert seed_builtin_image(image_svc) == "created"
    image_svc.register_image(
        name=BUILTIN_IMAGE_NAME,
        version="custom",
        runtime_spec={"source": "user"},
        uploaded_by="user-01",
        framework=BUILTIN_IMAGE_FRAMEWORK,
    )
    image_svc.set_default(BUILTIN_IMAGE_NAME, "custom")

    assert seed_builtin_image(image_svc) == "unchanged"

    rows = {row["version"]: row for row in _rows(image_svc)}
    assert rows["custom"]["is_default"] is True
    assert rows[BUILTIN_IMAGE_VERSION]["is_default"] is False


def test_seed_definition_change_keeps_operator_default(image_svc, caplog):
    """内置定义变化触发更新时，也不能把运维选定的默认版本拽回来。"""
    import logging

    caplog.set_level(logging.INFO)
    assert seed_builtin_image(image_svc) == "created"
    image_svc.register_image(
        name=BUILTIN_IMAGE_NAME,
        version="custom",
        runtime_spec={"source": "user"},
        uploaded_by="user-01",
        framework=BUILTIN_IMAGE_FRAMEWORK,
    )
    image_svc.set_default(BUILTIN_IMAGE_NAME, "custom")

    new_spec = dict(BUILTIN_IMAGE_RUNTIME_SPEC, cpu=1234)
    status = image_svc.ensure_system_image(
        name=BUILTIN_IMAGE_NAME,
        version=BUILTIN_IMAGE_VERSION,
        framework=BUILTIN_IMAGE_FRAMEWORK,
        runtime_spec=new_spec,
        description="Built-in jiuwenswarm agent runtime",
        env_vars={"JIUWENSWARM_RUNTIME_PROFILE": "agentos"},
    )

    assert status == "updated"
    rows = {row["version"]: row for row in _rows(image_svc)}
    assert rows[BUILTIN_IMAGE_VERSION]["runtime_spec"]["cpu"] == 1234
    assert rows["custom"]["is_default"] is True
    assert rows[BUILTIN_IMAGE_VERSION]["is_default"] is False
    # 日志与实际动作对齐：同一 sid 原地更新，未删除任何旧行。
    assert "removed 0 old row(s)" in caplog.text


def test_user_cannot_overwrite_builtin_row(image_svc):
    """用户同 name@version 注册不得接管 system 行。"""
    seed_builtin_image(image_svc)

    with pytest.raises(ImageValidationError):
        image_svc.register_image(
            name=BUILTIN_IMAGE_NAME,
            version=BUILTIN_IMAGE_VERSION,
            runtime_spec={"source": "user"},
            uploaded_by="user-01",
            framework=BUILTIN_IMAGE_FRAMEWORK,
            description="hijack",
        )

    rows = _rows(image_svc)
    assert len(rows) == 1
    assert rows[0]["uploaded_by"] == "system"
    assert rows[0]["runtime_spec"] == BUILTIN_IMAGE_RUNTIME_SPEC


def test_user_cannot_deregister_builtin_row(image_svc):
    seed_builtin_image(image_svc)

    with pytest.raises(ImageValidationError):
        image_svc.deregister(BUILTIN_IMAGE_NAME, BUILTIN_IMAGE_VERSION)

    assert len(_rows(image_svc)) == 1


def test_user_cannot_patch_builtin_row(image_svc):
    seed_builtin_image(image_svc)

    with pytest.raises(ImageValidationError):
        image_svc.update_image(
            BUILTIN_IMAGE_NAME, BUILTIN_IMAGE_VERSION, {"description": "hijack"}
        )

    assert _rows(image_svc)[0]["description"] == (
        "Built-in jiuwenswarm agent runtime"
    )


def test_seed_skips_when_user_row_owns_same_name_version(image_svc):
    image_svc.register_image(
        name=BUILTIN_IMAGE_NAME,
        version="default",
        runtime_spec={"source": "user"},
        uploaded_by="user-01",
        framework=BUILTIN_IMAGE_FRAMEWORK,
        description="user uploaded image",
        package_path="/pkg/user/",
        image_archive_path="/archive/user.tar",
        access_mode=[],
        env_vars={"USER_ENV": "1"},
        workspace="/user",
        mounts=[{"source": "/a", "target": "/b"}],
    )
    before = _rows(image_svc)[0]

    assert seed_builtin_image(image_svc) == "skipped"

    rows = _rows(image_svc)
    assert len(rows) == 1
    after = rows[0]
    assert after["uploaded_by"] == "user-01"
    assert after["description"] == "user uploaded image"
    assert after["package_path"] == "/pkg/user/"
    assert after["image_archive_path"] == "/archive/user.tar"
    assert after["runtime_spec"] == {"source": "user"}
    assert after["env_vars"] == {"USER_ENV": "1"}
    assert after["workspace"] == "/user"
    assert after["mounts"] == [{"source": "/a", "target": "/b"}]
    assert after["created_at"] == before["created_at"]


def test_seed_replaces_in_use_legacy_version(image_svc, table_svc):
    image_svc.register_image(
        name=BUILTIN_IMAGE_NAME,
        version="1.0.0",
        runtime_spec=BUILTIN_IMAGE_RUNTIME_SPEC,
        uploaded_by="system",
        framework=BUILTIN_IMAGE_FRAMEWORK,
    )
    table_svc.register("instances", {
        "service_id": "generic_seed_test",
        "kind": "九问",
        "framework": BUILTIN_IMAGE_FRAMEWORK,
        "framework_version": "1.0.0",
        "node": "10.0.0.1",
        "user": "alice",
        "data": {"address": "http://10.0.0.1:18092"},
    })

    assert seed_builtin_image(image_svc) == "updated"

    assert [row["version"] for row in _rows(image_svc)] == ["default"]
    assert len(table_svc.query("instances", {"user": "alice"})) == 1
