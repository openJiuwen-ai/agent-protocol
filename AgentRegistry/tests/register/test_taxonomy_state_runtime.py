"""分类树状态：运行时创建的数据集也要拿到状态，而不是被当成“未托管”放行。

历史缺陷：``_taxonomy_states`` 只在启动阶段为当时已发现的数据集填写，
通过 API 新建并注册的数据集没有缓存条目，``check_taxonomy_state`` 返回
``None``，A2X 搜索据此跳过检查，直接在打开 taxonomy.json 时抛
``FileNotFoundError``（HTTP 500）。
"""

from __future__ import annotations

import json

from a2x_registry.register.models import (
    RegisterGenericRequest,
    TaxonomyState,
)
from a2x_registry.register.service import RegistryService, _compute_build_hash


def _service(tmp_path) -> RegistryService:
    svc = RegistryService(tmp_path / "database")
    svc.create_dataset("ds1")
    svc.register_generic(RegisterGenericRequest(
        dataset="ds1",
        name="天气查询",
        description="查询城市天气和预报",
    ))
    return svc


def test_runtime_dataset_state_is_resolved_lazily(tmp_path):
    svc = _service(tmp_path)

    assert svc.check_taxonomy_state("ds1") == TaxonomyState.NONEXISTENT
    # Resolved state is cached for subsequent calls.
    assert svc.get_taxonomy_state("ds1") == TaxonomyState.NONEXISTENT


def test_unknown_dataset_stays_unmanaged(tmp_path):
    svc = RegistryService(tmp_path / "database")
    assert svc.check_taxonomy_state("no_such_dataset") is None
    assert svc.refresh_taxonomy_state("no_such_dataset") is None


def test_refresh_marks_dataset_available_after_build(tmp_path):
    """A stale NONEXISTENT cache must not outlive the build that fixed it."""
    svc = _service(tmp_path)
    assert svc.check_taxonomy_state("ds1") == TaxonomyState.NONEXISTENT

    taxonomy_dir = svc.dataset_dir("ds1") / "taxonomy"
    taxonomy_dir.mkdir()
    (taxonomy_dir / "taxonomy.json").write_text(
        json.dumps({"root": "root", "categories": {}}), encoding="utf-8")
    (taxonomy_dir / "class.json").write_text(
        json.dumps({"categories": {}}), encoding="utf-8")
    current_hash = _compute_build_hash(svc.list_services("ds1"))
    (taxonomy_dir / "build_config.json").write_text(
        json.dumps({"service_hash": current_hash}), encoding="utf-8")

    assert svc.refresh_taxonomy_state("ds1") == TaxonomyState.AVAILABLE
    assert svc.check_taxonomy_state("ds1") == TaxonomyState.AVAILABLE


def test_missing_class_file_is_nonexistent(tmp_path):
    """taxonomy.json + build_config.json without class.json is a half-written
    build: A2XSearch would fail opening class.json, so the state must be
    NONEXISTENT rather than AVAILABLE."""
    svc = _service(tmp_path)

    taxonomy_dir = svc.dataset_dir("ds1") / "taxonomy"
    taxonomy_dir.mkdir()
    (taxonomy_dir / "taxonomy.json").write_text(
        json.dumps({"root": "root", "categories": {}}), encoding="utf-8")
    current_hash = _compute_build_hash(svc.list_services("ds1"))
    (taxonomy_dir / "build_config.json").write_text(
        json.dumps({"service_hash": current_hash}), encoding="utf-8")

    assert svc.check_taxonomy_state("ds1") == TaxonomyState.NONEXISTENT