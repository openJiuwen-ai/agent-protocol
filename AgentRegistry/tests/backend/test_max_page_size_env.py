"""A2X_REGISTRY_MAX_PAGE_SIZE 解析：默认 / 自定义 / 非法 fail-fast。"""

from __future__ import annotations

import pytest

from a2x_registry.backend import startup
from a2x_registry.register.pagination import MAX_PAGE_SIZE_DEFAULT


def test_default_when_unset(monkeypatch):
    monkeypatch.delenv("A2X_REGISTRY_MAX_PAGE_SIZE", raising=False)
    assert startup._resolve_max_page_size() == MAX_PAGE_SIZE_DEFAULT == 4000


def test_custom_value(monkeypatch):
    monkeypatch.setenv("A2X_REGISTRY_MAX_PAGE_SIZE", "50")
    assert startup._resolve_max_page_size() == 50


def test_invalid_raises(monkeypatch):
    monkeypatch.setenv("A2X_REGISTRY_MAX_PAGE_SIZE", "abc")
    with pytest.raises(ValueError):
        startup._resolve_max_page_size()


def test_non_positive_raises(monkeypatch):
    monkeypatch.setenv("A2X_REGISTRY_MAX_PAGE_SIZE", "0")
    with pytest.raises(ValueError):
        startup._resolve_max_page_size()