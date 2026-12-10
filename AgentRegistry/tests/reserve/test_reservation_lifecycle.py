"""Reserve (reservation lease lifecycle) feature tests.

A reservation lease lets one caller hold N services from a dataset
for a TTL. Lifecycle:

  reserve (n=2)              → returns holder_id + reservation list
  extend  (ttl_seconds=60)   → bumps TTL on every entry the holder owns
  release one sid            → drops a single reservation
  release all under holder   → clears whatever remains

All four steps must succeed in lite mode because Agent Team
coordination depends on them.
"""

from __future__ import annotations

import pytest


def test_reservation_lifecycle(lite_app, dataset, agent_card):
    sids = []
    for i in range(2):
        r = lite_app.post(
            f"/api/datasets/{dataset}/services/a2a",
            json={"agent_card": agent_card(f"resv-{i}"), "persistent": True},
        )
        assert r.status_code == 200, r.text
        sids.append(r.json()["service_id"])

    r = lite_app.post(
        f"/api/datasets/{dataset}/reservations",
        json={"filters": {}, "n": 2, "ttl_seconds": 30},
    )
    assert r.status_code == 200, r.text
    holder = r.json()["holder_id"]
    assert len(r.json()["reservations"]) == 2

    r = lite_app.post(
        f"/api/datasets/{dataset}/reservations/{holder}/extend",
        json={"ttl_seconds": 60},
    )
    assert r.status_code == 200

    r = lite_app.delete(
        f"/api/datasets/{dataset}/reservations/{holder}/{sids[0]}"
    )
    assert r.status_code == 200

    r = lite_app.delete(f"/api/datasets/{dataset}/reservations/{holder}")
    assert r.status_code == 200


def test_reserve_zero_claims_nothing(lite_app, dataset):
    r = lite_app.post(
        f"/api/datasets/{dataset}/services/generic",
        json={"name": "only-service", "description": "d"},
    )
    assert r.status_code == 200, r.text

    r = lite_app.post(
        f"/api/datasets/{dataset}/reservations",
        json={"filters": {}, "n": 0, "ttl_seconds": 60, "holder_id": "h0"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["reservations"] == []

    # n=0 不得静默锁住服务：另一个 holder 应能立刻拿到同一个服务。
    r = lite_app.post(
        f"/api/datasets/{dataset}/reservations",
        json={"filters": {}, "n": 1, "ttl_seconds": 60, "holder_id": "h1"},
    )
    assert r.status_code == 200, r.text
    assert len(r.json()["reservations"]) == 1


@pytest.mark.parametrize("bad_ttl", ["abc", None, 1.5, True])
def test_extend_rejects_non_integer_ttl(lite_app, dataset, bad_ttl):
    """A non-integer ttl_seconds is a client error (400), never a 500."""
    r = lite_app.post(
        f"/api/datasets/{dataset}/reservations/nobody/extend",
        json={"ttl_seconds": bad_ttl},
    )
    assert r.status_code == 400, r.text
    assert "ttl_seconds" in r.json()["detail"]


def test_extend_accepts_numeric_string_ttl(lite_app, dataset):
    """Numeric strings are parsed as ints; the missing lease is a 404."""
    r = lite_app.post(
        f"/api/datasets/{dataset}/reservations/nobody/extend",
        json={"ttl_seconds": "60"},
    )
    assert r.status_code == 404, r.text
