"""实例管理 router 测试（memory 后端，TestClient）。

仅覆盖 HTTP 专属关注点：端点路由 + 状态码映射 + 未装配 404。
业务逻辑（过滤 / include_unhealthy / instance_id / status 落库）
由 test_instance_service.py 覆盖，此处不重复。
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from a2x_registry.instance.deps import set_instance_service
from a2x_registry.instance.router import router as instance_router
from a2x_registry.instance.service import InstanceService

from .conftest import make_entry


def _make_app() -> FastAPI:
    """构建只挂 instance router 的最小 app。"""
    app = FastAPI()
    app.include_router(instance_router)
    return app


@pytest.fixture
def client(instance_svc):
    """TestClient，instance_svc fixture 已注入全局 deps。"""
    app = _make_app()
    return TestClient(app)


def _register(client, entry=None):
    if entry is None:
        entry = make_entry()
    return client.post("/api/instances", json=entry)


# ── POST /api/instances ────────────────────────────────────────

def test_post_register_success(client):
    r = _register(client)
    assert r.status_code == 200
    body = r.json()
    assert body["service_id"] == make_entry()["service_id"]
    assert body["kind"] == "三方"
    assert body["status"] == "运行"
    assert body["created_at"]
    assert body["last_active_at"]


def test_post_invalid_kind_400(client):
    entry = make_entry(kind="xxx")
    r = client.post("/api/instances", json=entry)
    assert r.status_code == 400


def test_post_missing_field_400(client):
    entry = make_entry()
    # node/address 已改为可选（缺省写空串）；user 仍必填
    del entry["user"]
    r = client.post("/api/instances", json=entry)
    # pydantic 先拦（422）或 service 拦（400），都算「校验失败」
    assert r.status_code in (400, 422)


def test_post_not_assembled_404():
    """未装配实例模块 → 404。"""
    set_instance_service(None)
    app = _make_app()
    c = TestClient(app)
    r = c.post("/api/instances", json=make_entry())
    assert r.status_code == 404


# ── PATCH /api/instances/{sid} ─────────────────────────────────

def test_patch_update_success(client):
    _register(client)
    sid = make_entry()["service_id"]
    r = client.patch(f"/api/instances/{sid}", json={"node": "10.0.0.9", "address": "10.9.9.9:8080"})
    assert r.status_code == 200
    body = r.json()
    assert body["node"] == "10.0.0.9"
    assert body["address"] == "10.9.9.9:8080"


def test_patch_invalid_status_400(client):
    """status 不在 运行/停止/异常 枚举 → 400。"""
    _register(client)
    sid = make_entry()["service_id"]
    r = client.patch(f"/api/instances/{sid}", json={"status": "running"})
    assert r.status_code == 400


def test_patch_not_found_404(client):
    r = client.patch("/api/instances/generic_nope", json={"node": "10.0.0.1"})
    assert r.status_code == 404


# ── DELETE /api/instances/{sid} ────────────────────────────────

def test_delete_existing(client):
    _register(client)
    sid = make_entry()["service_id"]
    r = client.delete(f"/api/instances/{sid}")
    assert r.status_code == 200
    assert r.json() == {"service_id": sid, "deleted": True}


def test_delete_missing_idempotent(client):
    r = client.delete("/api/instances/generic_nope")
    assert r.status_code == 200
    assert r.json() == {"service_id": "generic_nope", "deleted": False}


# ── GET /api/instances ─────────────────────────────────────────

def test_get_list_all(client):
    _register(client, make_entry(user="alice", framework="langchain", node="192.168.0.11"))
    _register(client, make_entry(user="bob", framework="langchain", node="192.168.0.12"))
    r = client.get("/api/instances")
    assert r.status_code == 200
    assert len(r.json()) == 2


def test_get_list_unknown_filter_keys_ignored(client):
    """未知 filter key（如 instance_id / foo）被忽略：200 + 无过滤效果（V1.2 固化口径）。

    白名单外的 query 参数按忽略语义处理（OpenAPI 未定义 400），
    instance_id 不是查询维度（需求澄清 §1.1）。
    """
    _register(client, make_entry(user="alice", framework="langchain", node="192.168.0.11"))
    _register(client, make_entry(user="bob", framework="langchain", node="192.168.0.12"))
    for q in ("foo=bar", "instance_id=yr-inst-x"):
        r = client.get(f"/api/instances?{q}")
        assert r.status_code == 200
        assert len(r.json()) == 2


# ── GET /api/instances 分页 + size 上限 → 400 ───────────────────

def _limited_client(table_svc, limit=3):
    set_instance_service(InstanceService(table_svc, max_page_size=limit))
    return TestClient(_make_app())


def test_get_list_pagination_headers(table_svc):
    c = _limited_client(table_svc, limit=10)
    for i in range(3):
        _register(c, make_entry(user=f"u{i}", framework="langchain"))
    r = c.get("/api/instances", params={"size": 2, "page": 1})
    assert r.status_code == 200
    assert r.headers["X-Total-Count"] == "3"
    assert len(r.json()) == 2
    set_instance_service(None)


def test_get_list_size_over_limit_400(table_svc):
    c = _limited_client(table_svc)
    for i in range(4):
        _register(c, make_entry(user=f"u{i}", framework="langchain"))
    r = c.get("/api/instances", params={"size": 4})
    assert r.status_code == 400
    assert "size" in r.json()["detail"]
    set_instance_service(None)


def test_get_list_all_over_limit_400(table_svc):
    c = _limited_client(table_svc)
    for i in range(4):
        _register(c, make_entry(user=f"u{i}", framework="langchain"))
    r = c.get("/api/instances")
    assert r.status_code == 400
    assert "result set" in r.json()["detail"]
    set_instance_service(None)
