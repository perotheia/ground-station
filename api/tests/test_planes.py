"""The planes' stores: one that cannot be read is said beside the list; missing buckets are made; a waiting device is
put away."""
from __future__ import annotations

import io
import json

import pytest

from conftest import KEY


class Store:
    """As much of boto3's S3 client as the catalogs use."""

    def __init__(self, buckets):
        self.buckets, self.refuse = buckets, False

    def list_buckets(self):
        if self.refuse:
            raise RuntimeError("AccessDenied")
        return {"Buckets": [{"Name": b} for b in self.buckets]}

    def create_bucket(self, Bucket):  # noqa: N803
        self.buckets[Bucket] = {}

    def get_paginator(self, _op):
        store = self

        class P:
            def paginate(self, Bucket):  # noqa: N803
                if store.refuse or Bucket not in store.buckets:
                    raise RuntimeError("NoSuchBucket" if not store.refuse else "AccessDenied")
                yield {"Contents": [{"Key": k} for k in store.buckets[Bucket]]}
        return P()

    def get_object(self, Bucket, Key):  # noqa: N803
        return {"Body": io.BytesIO(json.dumps(self.buckets[Bucket][Key]).encode())}

    def head_object(self, **_kw):
        raise RuntimeError("404")


@pytest.fixture
def plane(monkeypatch, wire):
    from gs_api import clients
    from gs_api.routers import deployments, planes
    pc = clients.PlaneClient.__new__(clients.PlaneClient)
    pc._runtime, pc._swp, pc._roles, pc._dists, pc._rollouts, pc._depot = names = ["runtime", "swp", "roles", "dists", "rollouts", "theia-depot"]
    pc._s3 = Store({n: {} for n in names})
    for mod in (clients, deployments, planes):
        monkeypatch.setattr(mod, "plane_client", lambda _s: pc)
    return pc, wire()


LISTS = {"/api/planes/runtime": "releases", "/api/planes/apps": "swp", "/api/planes/roles": "roles",
         "/api/planes/distributions": "distributions", "/api/deployments/rollouts": "rollouts"}


def test_a_store_that_refuses_is_said_beside_the_list(plane):
    pc, c = plane
    for url, field in LISTS.items():
        r = c.get(url, headers=KEY).json()
        assert r[field] == [] and "error" not in r, url
    pc._s3.refuse = True
    for url, field in LISTS.items():
        r = c.get(url, headers=KEY)
        assert r.status_code == 200 and r.json()[field] == [], url
        assert "the store " in r.json()["error"] and "AccessDenied" in r.json()["error"], url


def test_the_lists_still_list(plane):
    pc, c = plane
    pc._s3.buckets["runtime"]["0.3.4/index.json"] = {"plane": "runtime", "version": "0.3.4", "key": "0.3.4-amd64"}
    r = c.get("/api/planes/runtime", headers=KEY).json()
    assert [x["key"] for x in r["releases"]] == ["0.3.4-amd64"] and "error" not in r


def test_missing_buckets_are_made_when_the_store_answers(plane, monkeypatch):
    from gs_api import app
    pc, _c = plane
    del pc._s3.buckets["swp"], pc._s3.buckets["rollouts"]
    pc._s3.buckets["runtime"]["keep"] = {}
    pc._s3.refuse = True
    monkeypatch.setattr("time.sleep", lambda _s: setattr(pc._s3, "refuse", False))   # it answers a little later
    app._make_buckets()
    assert set(pc._s3.buckets) == {"runtime", "swp", "roles", "dists", "rollouts", "theia-depot"} and "keep" in pc._s3.buckets["runtime"]


def test_a_waiting_device_is_put_away_and_no_other(wire, mender, monkeypatch):
    said = []
    monkeypatch.setattr(mender, "set_auth_status", lambda *a: said.append(a), raising=False)
    mender.auth += [{"id": "w", "identity_data": {"mac": "02:00:00:00:00:01"}, "status": "pending",
                     "auth_sets": [{"id": "old", "status": "rejected"}, {"id": "new", "status": "pending"}]}]
    c = wire()
    assert c.post("/api/devices/w/reject").status_code == 401
    assert c.post("/api/devices/w/reject", headers=KEY).json()["rejected"] and said == [("w", "new", "rejected")]
    accepted = next(d["id"] for d in mender.auth if d["status"] == "accepted")
    assert c.post(f"/api/devices/{accepted}/reject", headers=KEY).status_code == 409
    assert c.post("/api/devices/nobody/reject", headers=KEY).status_code == 404 and len(said) == 1
