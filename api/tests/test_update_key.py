"""A unit's update key (revisor's ruling (b), after the nuc test of 26 December 2026).

The update server is told of a unit (preauthorize) and accepts a unit only with the update key that a station's
run entered into the register for it. Whoever learns a unit's id and offers their own key gets nothing; a
pending key that is not the register's stays pending for a person to look at; a known unit's key changes only
by its renewal at a station, never at the update server."""
from __future__ import annotations

import pytest

from conftest import KEY, FakeMender, new_pubkey
from vaulthelp import a_station, a_vault, board_cert, run_word


def _csr(cn: str) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    k = ec.generate_private_key(ec.SECP256R1())
    return (x509.CertificateSigningRequestBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
            .sign(k, hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode())


class Mender(FakeMender):
    """The update server, with preauthorize, which the shared stand-in does not have."""
    def preauthorize(self, identity_data, pubkey):
        self.add_pending(identity_data.get("device_id"), pubkey=pubkey)
        d = self.auth[-1]
        d["status"] = d["auth_sets"][-1]["status"] = "preauthorized"
        return {"id": d["id"]}

    def set_auth_status(self, device_id, auth_set_id, status):
        for d in self.auth:
            for a in d["auth_sets"]:
                if d["id"] == device_id and a["id"] == auth_set_id:
                    a["status"] = status


@pytest.fixture
def world(tmp_path, monkeypatch, wire, mender):
    from gs_api import fleetbind
    a_vault(tmp_path, monkeypatch)
    a_station()
    mender.__class__ = fleetbind.bound_mender(Mender)
    return wire(), mender


UNIT = "61cccf8a-e464-4a4c-b012-aeff0263f24c"


def _enter(c, unit: str, pem: str, headers=KEY, run: str | None = None):
    return c.post("/api/pki/update-key", json={"device_id": unit, "pubkey_pem": pem,
                                                "run": run_word([unit]) if run is None else run}, headers=headers)


def _connect(c, unit: str):
    return c.post("/api/devices/connect", json={"identity": unit, "name": "demo"}, headers=KEY)


def _status(m, unit):
    d = next(d for d in m.auth if (d.get("identity_data") or {}).get("device_id") == unit)
    return d["status"], [a["status"] for a in d["auth_sets"]]


def test_connect_accepts_a_pending_key_only_when_it_is_the_registers(world, monkeypatch):
    from gs_api.routers import devices
    monkeypatch.setattr(devices, "_observed", lambda: {"by_name": {}})        # connect's second half, not tested here
    monkeypatch.setattr(devices, "_aggregator", lambda: "none")
    c, m = world
    board_cert(UNIT, _csr(UNIT))
    right = new_pubkey()
    # no update key in the register yet: nothing is accepted, the set stays pending
    m.add_pending(UNIT, pubkey=right)
    r = _connect(c, UNIT)
    assert r.status_code == 403 and "holds no update key" in r.json()["detail"], r.text
    assert _status(m, UNIT) == ("pending", ["pending"]) and m.accepted == []
    # the station's run enters the key
    r = _enter(c, UNIT, right)
    assert r.status_code == 200 and r.json()["entered"] is True, r.text
    # a known id with a FOREIGN key (someone who learnt the id): refused, says so, stays pending
    m.add_pending(UNIT, pubkey=new_pubkey())
    m.auth[-1]["auth_sets"].reverse()                     # the foreign set first, as connect takes the first pending
    r = _connect(c, UNIT)
    assert r.status_code == 403 and "not the unit's update key" in r.json()["detail"], r.text
    assert m.accepted == [] and _status(m, UNIT)[1] == ["pending", "pending"]
    # control: only the right key pending: accepted
    m.auth[-1]["auth_sets"] = [a for a in m.auth[-1]["auth_sets"] if a["pubkey"] == right]
    r = _connect(c, UNIT)
    assert r.status_code == 200 and r.json()["mender"]["newly_accepted"] is True and len(m.accepted) == 1, r.text


def test_preauthorize_passes_only_the_registers_key(world):
    c, m = world
    board_cert(UNIT, _csr(UNIT))
    right = new_pubkey()
    body = {"controller_id": UNIT, "name": "demo-nuc-6", "fleet": "ivx-emu"}
    r = c.post("/api/devices/preauthorize", json={**body, "pubkey": right}, headers=KEY)
    assert r.status_code == 403 and "holds no update key" in r.json()["detail"], r.text     # nothing in the register
    assert _enter(c, UNIT, right).status_code == 200
    r = c.post("/api/devices/preauthorize", json={**body, "pubkey": new_pubkey()}, headers=KEY)
    assert r.status_code == 403 and "not the unit's update key" in r.json()["detail"], r.text  # the caller's own key
    assert not any((d.get("identity_data") or {}).get("device_id") == UNIT for d in m.auth)
    r = c.post("/api/devices/preauthorize", json={**body, "pubkey": right}, headers=KEY)       # control
    assert r.status_code in (200, 201), r.text
    assert _status(m, UNIT) == ("preauthorized", ["preauthorized"])


def test_an_update_key_is_entered_once_and_a_known_units_key_does_not_change_by_this_route(world):
    c, _m = world
    board_cert(UNIT, _csr(UNIT))
    right = new_pubkey()
    assert _enter(c, UNIT, right).json()["entered"] is True
    assert _enter(c, UNIT, right).json()["entered"] is False                 # the same key again: nothing changes
    r = _enter(c, UNIT, new_pubkey())
    assert r.status_code == 409 and "changes only by its renewal" in r.json()["detail"], r.text
    # a unit in no register, a run for another unit, no run: refused
    assert _enter(c, "77221ee6-7179-4a0a-a0c5-b4f6370dbbc2", new_pubkey()).status_code in (403, 404, 422)
    assert _enter(c, UNIT, new_pubkey(), run=run_word(["another-unit"])).status_code in (403, 422)
    assert _enter(c, UNIT, new_pubkey(), run="").status_code in (403, 422)


def test_by_the_page_only_the_station_that_signed_the_run_enters_an_update_key(world):
    c, _m = world
    board_cert(UNIT, _csr(UNIT))
    page = {**KEY, "X-GS-Door": "page", "X-GS-Fleet": "main"}
    for headers in ({**page, "X-GS-Caller": "alice", "X-GS-Role": "operator"},
                    {**page, "X-GS-Caller": "station-01", "X-GS-Role": "operator"},
                    {**page, "X-GS-Caller": "station-02", "X-GS-Role": "station"}):
        a_station("main", "station-02")
        r = _enter(c, UNIT, new_pubkey(), headers=headers)
        assert r.status_code == 403, (headers, r.text)
    r = _enter(c, UNIT, new_pubkey(), headers={**page, "X-GS-Caller": "station-01", "X-GS-Role": "station"})
    assert r.status_code == 200 and r.json()["station"] == "station-01", r.text                # control


def test_the_provision_play_enters_the_key_it_read_with_its_run_and_then_accepts(world, monkeypatch):
    """colony's play reads the board's key over ssh; the follower enters it with the provision's run (kept in
    memory), and auto_accept then takes the pending set with that key. Without the run nothing is accepted."""
    from gs_api.routers import rigs
    c, m = world
    board_cert(UNIT, _csr(UNIT))
    key = new_pubkey()
    m.add_pending(UNIT, pubkey=key)
    assert rigs._enter_update_key(UNIT, key, "") .startswith("the station's run of this provision is no longer")
    ok, _id, why = rigs.auto_accept(m, UNIT, key, timeout=0.05)
    assert not ok and m.accepted == [], why                                   # no register key: not accepted
    assert rigs._enter_update_key(UNIT, key, run_word([UNIT])) == ""
    ok, _id, why = rigs.auto_accept(m, UNIT, key, timeout=0.05)
    assert ok and len(m.accepted) == 1, why


@pytest.mark.parametrize("how", ["accept_device", "set_auth_status accepted", "set_auth_status preauthorized"])
def test_every_way_to_take_a_set_at_the_update_server_asks_for_the_registers_key(world, how):
    from gs_api import fleetbind
    c, m = world
    board_cert(UNIT, _csr(UNIT))
    right = new_pubkey()
    assert _enter(c, UNIT, right).status_code == 200
    m.add_pending(UNIT, pubkey=new_pubkey())                                  # a foreign key for the known id
    m.add_pending(UNIT, pubkey=right)
    d = next(d for d in m.auth if (d.get("identity_data") or {}).get("device_id") == UNIT)
    foreign, good = d["auth_sets"]
    take = {"accept_device": lambda s: m.accept_device(d["id"], s["id"]),
            "set_auth_status accepted": lambda s: m.set_auth_status(d["id"], s["id"], "accepted"),
            "set_auth_status preauthorized": lambda s: m.set_auth_status(d["id"], s["id"], "preauthorized")}[how]
    with pytest.raises(fleetbind.Refused, match="not the unit's update key"):
        take(foreign)
    assert foreign["status"] == "pending"
    take(good)                                                                # control: the register's key
    m.set_auth_status(d["id"], foreign["id"], "rejected")                     # rejecting asks for no key


def test_the_followers_step_after_a_provision_enters_the_key_and_forgets_the_run(world, monkeypatch, colony):
    from gs_api.routers import rigs
    c, m = world
    board_cert(UNIT, _csr(UNIT))
    key = new_pubkey()
    m.add_pending(UNIT, pubkey=key)
    monkeypatch.setattr(rigs, "_mender", lambda: m)
    monkeypatch.setattr(rigs, "_rig_class", lambda col, rec: ("debian", None))
    monkeypatch.setattr(rigs, "_log", lambda col, rec: "")
    monkeypatch.setattr(rigs, "ACCEPT_TIMEOUT", 0.05)
    f = {"run": run_word([UNIT])}
    try:
        rigs._after_provision(colony, {"rig": UNIT, "mender_pubkey": key, "extra": {}}, f)
    except Exception:  # noqa: BLE001: what comes after the accept (tags, services) is not this test's
        pass
    assert "run" not in f and len(m.accepted) == 1, f
