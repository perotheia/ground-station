"""A board's own image door through the station (UCM's UcmImageIf over com): the station says what, a person says when."""
from __future__ import annotations

import pytest
from conftest import KEY  # noqa: F401
from test_vehicles import _board, BASE  # noqa: F401

from gs_api import com_client


class Door:
    """UCM's image door on the board, as com answers for it."""

    def __init__(self):
        self.calls, self.offered, self.refuse, self.fail, self.valid = [], "pi4-2.0", "", None, True

    def image(self, target, **kw):
        self.calls.append(("image", target))
        if self.fail:
            raise self.fail
        return {"valid": self.valid, "runs": "pi4-1.9", "offered": self.offered, "step": "offered", "reason": "",
                "checked_at": 1, "at": 2}

    def check(self, target, **kw):
        self.calls.append(("check", target))
        return {"accepted": not self.refuse, "reason": self.refuse, "try": 0}

    def install(self, target, release, **kw):
        self.calls.append(("install", target, release))
        ok = not self.refuse and release == self.offered
        return {"accepted": ok, "reason": self.refuse or ("" if ok else f"'{release}' is not the release on offer"), "try": 0}


@pytest.fixture
def door(monkeypatch):
    d = Door()
    monkeypatch.setattr(com_client, "image", d.image)
    monkeypatch.setattr(com_client, "image_check", d.check)
    monkeypatch.setattr(com_client, "image_install", d.install)
    return d


@pytest.fixture
def one(wire, mender, colony, door):
    did = _board(mender, colony, "car-a", 0, address="100.64.0.100")
    return wire(), did


def test_read_check_install(one, door):
    c, did = one
    r = c.get(f"/api/ucm/{did}/image", headers=KEY)
    assert r.status_code == 200 and r.json()["offered"] == "pi4-2.0" and door.calls[-1] == ("image", "100.64.0.100:7700"), r.text
    r = c.post(f"/api/ucm/{did}/image/check", headers=KEY)
    assert r.status_code == 200 and door.calls[-1] == ("check", "100.64.0.100:7700"), r.text
    r = c.post(f"/api/ucm/{did}/image/install", headers=KEY, json={})
    assert r.status_code == 200 and r.json()["release"] == "pi4-2.0", "with no release named: the one on offer"
    assert door.calls[-1] == ("install", "100.64.0.100:7700", "pi4-2.0")


def test_ucm_refusals_are_said(one, door):
    c, did = one
    r = c.post(f"/api/ucm/{did}/image/install", headers=KEY, json={"release": "pi4-9.9"})
    assert r.status_code == 409 and "not the release on offer" in r.json()["detail"], "the station names no other release"
    door.refuse = "the car is not parked"
    r = c.post(f"/api/ucm/{did}/image/install", headers=KEY, json={})
    assert r.status_code == 409 and r.json()["detail"] == "the car is not parked"
    door.refuse, door.offered = "", ""
    r = c.post(f"/api/ucm/{did}/image/install", headers=KEY, json={})
    assert r.status_code == 409 and "no release is offered" in r.json()["detail"]
    assert not any(k[0] == "install" for k in door.calls[-1:]), "nothing is asked with nothing on offer"
    door.valid = False
    assert c.get(f"/api/ucm/{did}/image", headers=KEY).status_code == 409


def test_the_key_is_asked_and_com_errors_are_told(one, door):
    c, did = one
    assert c.post(f"/api/ucm/{did}/image/check").status_code == 401
    assert c.post(f"/api/ucm/{did}/image/install", json={}).status_code == 401
    assert not [k for k in door.calls if k[0] in ("check", "install")], "without the key nothing reaches the board"
    door.fail = RuntimeError("com does not answer")
    assert c.get(f"/api/ucm/{did}/image", headers=KEY).status_code == 502
    assert c.get("/api/ucm/no-such-device/image", headers=KEY).status_code == 404


def test_a_second_board_of_a_vehicle_has_no_door_of_its_own(wire, mender, colony, door):
    _board(mender, colony, "car-a", 0)
    b = _board(mender, colony, "car-b", 1)
    r = wire().post(f"/api/ucm/{b}/image/install", headers=KEY, json={})
    assert r.status_code == 409 and "goes with the vehicle's" in r.json()["detail"]
    assert not door.calls


def test_the_register_is_asked_by_the_unit_not_by_the_shown_name(wire, mender, colony, door, monkeypatch):
    """A car's name in the fleet list is its host's; the register knows it by its Mender identity (the unit id)."""
    from gs_api import fleetbind
    did = _board(mender, colony, "a8bb66b7-0000-4000-8000-000000000001", 0, address="100.64.0.100")
    mender.set_tags(did, {"name": "pi4-bench"})          # the host's name, as an IVX car shows it
    units = {"a8bb66b7-0000-4000-8000-000000000001": {"fleet": "main", "state": "active"}}
    monkeypatch.setattr(fleetbind, "register", lambda: {"default": "main", "units": units})
    c = wire()
    assert c.get(f"/api/ucm/{did}/image", headers=KEY).status_code == 200
    units.clear()
    r = c.get(f"/api/ucm/{did}/image", headers=KEY)
    assert r.status_code == 403 and "a8bb66b7" in r.text, "a unit out of the register is not served"
