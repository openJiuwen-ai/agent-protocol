"""RegistryTableService.count 契约（SQL 后端）。

count 只计数、不物化/排序行，结果须与 query_paginated 的 total 一致；
only_status 语义同 query_paginated（缺省 data.status 视为 运行）。
"""

from __future__ import annotations

import pytest

from a2x_registry.common.db import connect, init_schema
from a2x_registry.register.service import RegistryTableService


@pytest.fixture
def svc():
    backend = connect({"kind": "memory"})
    init_schema(backend.conn)
    s = RegistryTableService(backend)
    s.create_registry("instances", "instance")
    return s


def _seed(s, n):
    for i in range(n):
        s.register("instances", {
            "service_id": f"i{i}", "kind": "三方", "framework": "opencode",
            "framework_version": "v0.1.0", "node": "n1", "user": f"u{i}",
            "data": {},
        })


def test_count_matches_total(svc):
    _seed(svc, 3)
    assert svc.count("instances") == 3
    assert svc.count("instances") == svc.query_paginated("instances")[1]
    assert svc.count("instances", {"user": "u1"}) == 1


def test_count_only_status(svc):
    _seed(svc, 2)
    assert svc.count("instances", only_status="运行") == 2
    svc.register("instances", {
        "service_id": "i0", "kind": "三方", "framework": "opencode",
        "framework_version": "v0.1.0", "node": "n1", "user": "u0",
        "data": {"status": "停止"},
    })
    assert svc.count("instances", only_status="运行") == 1
    assert svc.count("instances", only_status="停止") == 1


def test_count_unknown_registry_zero(svc):
    assert svc.count("nope") == 0