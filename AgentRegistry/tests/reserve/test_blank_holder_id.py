"""A blank holder_id must not lock a service under a lease nobody can release.

``DELETE /api/datasets/{dataset}/reservations/{holder_id}`` needs a non-empty
path segment, so a lease created with ``holder_id=""`` cannot be released
through the bulk endpoint and keeps the service reserved until its TTL expires.
Clients that serialise an optional string field as an empty string (Go/Java
zero values, empty form values) hit exactly this.
"""

from __future__ import annotations

import pytest


def _add_service(lite_app, dataset, name: str) -> None:
    r = lite_app.post(
        f"/api/datasets/{dataset}/services/generic",
        json={"name": name, "description": "d"},
    )
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_holder_id_is_replaced_by_a_generated_one(lite_app, dataset, blank):
    _add_service(lite_app, dataset, name="svc-blank")

    r = lite_app.post(
        f"/api/datasets/{dataset}/reservations",
        json={"filters": {}, "n": 1, "ttl_seconds": 60, "holder_id": blank},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    holder = body["holder_id"]
    assert holder.strip(), "the response must carry a holder_id that can be released"
    assert len(body["reservations"]) == 1

    # The generated holder can drive the bulk release endpoint.
    rel = lite_app.delete(f"/api/datasets/{dataset}/reservations/{holder}")
    assert rel.status_code == 200, rel.text
    assert rel.json()["released"], "the lease should have been released"

    # ... and the service is free again for the next caller.
    again = lite_app.post(
        f"/api/datasets/{dataset}/reservations",
        json={"filters": {}, "n": 1, "ttl_seconds": 60, "holder_id": "h2"},
    )
    assert again.status_code == 200, again.text
    assert len(again.json()["reservations"]) == 1


def test_explicit_holder_id_is_still_honoured(lite_app, dataset):
    _add_service(lite_app, dataset, name="svc-explicit")

    r = lite_app.post(
        f"/api/datasets/{dataset}/reservations",
        json={"filters": {}, "n": 1, "ttl_seconds": 60, "holder_id": "h1"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["holder_id"] == "h1"
