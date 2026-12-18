# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Security unit tests for A2X Registry cluster add_peer SSRF and error redaction."""

from __future__ import annotations

import socket
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from a2x_registry.cluster.router import AddPeerRequest, add_peer
from a2x_registry.cluster.transport import TransportError


@pytest.mark.parametrize(
    "bad_addr",
    [
        "http://127.0.0.1:8080",
        "http://localhost:9000",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5:8000",
        "http://192.168.1.2:8000",
        "file:///etc/passwd",
        "gopher://127.0.0.1:6379/_INFO",
    ],
)
def test_add_peer_blocks_ssrf_targets_before_connecting(bad_addr: str, monkeypatch) -> None:
    monkeypatch.delenv("A2X_CLUSTER_ALLOW_PRIVATE_PEERS", raising=False)
    store = MagicMock()
    with pytest.raises(HTTPException) as exc_info:
        add_peer(AddPeerRequest(address=bad_addr), store=store)
    assert exc_info.value.status_code == 400
    store.connect_peer.assert_not_called()


def test_add_peer_redacts_upstream_response_body_on_transport_error(monkeypatch) -> None:
    monkeypatch.delenv("A2X_CLUSTER_ALLOW_PRIVATE_PEERS", raising=False)
    store = MagicMock()
    store.connect_peer.side_effect = TransportError("HTTP 500: SECRET_INTERNAL_TOKEN=xyz123")
    fake_addr = [(2, 1, 6, "", ("93.184.216.34", 443))]
    with patch("socket.getaddrinfo", return_value=fake_addr):
        with pytest.raises(HTTPException) as exc_info:
            add_peer(AddPeerRequest(address="https://peer.example.com"), store=store)
    assert exc_info.value.status_code == 502
    assert "SECRET_INTERNAL_TOKEN" not in str(exc_info.value.detail)
    assert exc_info.value.detail == "peer unreachable"


def test_add_peer_allows_private_when_explicitly_enabled(monkeypatch) -> None:
    monkeypatch.setenv("A2X_CLUSTER_ALLOW_PRIVATE_PEERS", "1")
    store = MagicMock()
    peer = MagicMock()
    peer.to_summary.return_value = {"node_id": "n1", "address": "http://10.0.0.5:8000"}
    store.connect_peer.return_value = peer
    res = add_peer(AddPeerRequest(address="http://10.0.0.5:8000"), store=store)
    assert res["peer"]["node_id"] == "n1"


@pytest.mark.parametrize("allow_private", ["0", "1"])
@pytest.mark.parametrize("address", ["https://peer.example.com:99999", "https://[2001:db8::1"])
def test_malformed_peer_returns_bad_request(address, allow_private, monkeypatch):
    monkeypatch.setenv("A2X_CLUSTER_ALLOW_PRIVATE_PEERS", allow_private)
    store = MagicMock()
    with pytest.raises(HTTPException) as exc_info:
        add_peer(AddPeerRequest(address=address), store=store)
    assert exc_info.value.status_code == 400
    store.connect_peer.assert_not_called()


@pytest.mark.parametrize(
    "address",
    ["http://[::1]:8000", "http://[::ffff:127.0.0.1]:8000", "http://100.64.0.1:8000"],
)
def test_non_public_address_is_rejected(address, monkeypatch):
    monkeypatch.delenv("A2X_CLUSTER_ALLOW_PRIVATE_PEERS", raising=False)
    store = MagicMock()
    with pytest.raises(HTTPException) as exc_info:
        add_peer(AddPeerRequest(address=address), store=store)
    assert exc_info.value.status_code == 400
    store.connect_peer.assert_not_called()


@pytest.mark.parametrize("resolved", [[], ["8.8.8.8", "10.0.0.1"]])
def test_peer_dns_must_return_public_addresses(resolved, monkeypatch):
    monkeypatch.delenv("A2X_CLUSTER_ALLOW_PRIVATE_PEERS", raising=False)
    store = MagicMock()
    answers = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, 443)) for ip in resolved]
    with patch("socket.getaddrinfo", return_value=answers):
        with pytest.raises(HTTPException) as exc_info:
            add_peer(AddPeerRequest(address="https://peer.example.com"), store=store)
    assert exc_info.value.status_code == 400
    store.connect_peer.assert_not_called()
