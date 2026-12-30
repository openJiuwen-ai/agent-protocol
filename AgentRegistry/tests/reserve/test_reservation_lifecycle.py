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


@pytest.mark.parametrize("bad_ttl", ["abc", None, 1.5])
def test_extend_rejects_non_integer_ttl(lite_app, dataset, bad_ttl):
    """A truly non-integer ttl_seconds is a wire-layer 422, never a 500.

    Pydantic validates the body type at the wire layer, matching the sibling
    ``create_reservation`` endpoint which uses
    ``ReservationRequest.ttl_seconds: int``. Non-numeric strings, ``null``
    and floats with a fractional part are rejected before ``_run`` so they
    can never surface as an unmapped 500.
    """
    r = lite_app.post(
        f"/api/datasets/{dataset}/reservations/nobody/extend",
        json={"ttl_seconds": bad_ttl},
    )
    assert r.status_code == 422, r.text


@pytest.mark.parametrize("ok_ttl", [60, "60", True])
def test_extend_accepts_coercible_ttl(lite_app, dataset, ok_ttl):
    """Numeric strings and bools are coerced to int by Pydantic — the same
    wire contract as ``create_reservation`` (both use ``ttl_seconds: int``).

    No lease is held for this holder, so the parsed request reaches the
    service layer and returns 404 — proving the body was accepted, i.e. it is
    neither a 500 (old bug) nor a 422 (type rejection).
    """
    r = lite_app.post(
        f"/api/datasets/{dataset}/reservations/nobody/extend",
        json={"ttl_seconds": ok_ttl},
    )
    assert r.status_code == 404, r.text
