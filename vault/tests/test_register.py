"""The register and the list of struck certificates (step 2, line 16), and the log's bound (line 18)."""
from __future__ import annotations

import datetime as dt
import json

import pytest
from fastapi.testclient import TestClient

from conftest import RELAY_KEY, csr_for, person_request, signed, ssh_key
from gs_vault import register, signer, store, vaultctl
from gs_vault.app import app
from gs_vault.store import Refused


@pytest.fixture
def fleets(vault):
    signer.fleet_new("a")
    signer.fleet_new("b")


def board(fleet: str, name: str):
    key, csr = csr_for(name)
    return key, signer.relay_sign(fleet, name, "rig", csr, key=RELAY_KEY)


def person(tmp_path, fleet: str, name: str, role: str = "operator") -> dict:
    ssh, pub = ssh_key(tmp_path / f"ssh-{fleet}-{name}")
    signer.person_add(fleet, name, [role], pub)
    text, sig, _key = person_request(ssh, fleet, name)
    return signer.person_certificate(fleet, text, sig)


def test_a_boards_certificate_makes_its_entry_in_the_fleets_register(fleets):
    _, out = board("a", "rig-1")
    e = store.unit("a", "rig-1")
    assert (e["unit"], e["fleet"], e["state"], e["lifecycle"], e["vehicle"]) == ("rig-1", "a", "active", "enrolled", None)
    assert e["certificate_serial"] == out["serial"] and len(e["public_keys"]["certificate"]) == 64
    since = e["since"]
    _, again = board("a", "rig-1")                           # a new certificate: the same entry, its key anew
    e2 = store.unit("a", "rig-1")
    assert e2["certificate_serial"] == again["serial"] != out["serial"] and e2["since"] == since
    board("b", "rig-9")
    with TestClient(app) as http:
        one = http.get("/v1/units", params={"fleet": "a"}).json()
        assert [u["unit"] for u in one["units"]] == ["rig-1"] and one["count"] == 1
        every = http.get("/v1/units").json()
        assert sorted((u["fleet"], u["unit"]) for u in every["units"]) == [("a", "rig-1"), ("b", "rig-9")]
        assert every["fleets"] == ["a", "b"] and every["default"] == "a"
        assert "PRIVATE" not in json.dumps(every)
        assert http.get("/v1/units", params={"fleet": "nope"}).status_code == 404


def test_a_unit_is_of_one_fleet(fleets):
    board("a", "rig-1")
    key, csr = csr_for("rig-1")
    with pytest.raises(Refused, match="a unit of another fleet"):
        signer.relay_sign("b", "rig-1", "rig", csr, key=RELAY_KEY)
    assert store.unit("b", "rig-1") is None and register.fleet_of("rig-1") == "a"


def test_a_revoked_unit_gets_nothing_and_its_certificate_is_let_in_nowhere(fleets, capsys):
    _, out = board("a", "rig-1")
    assert signer.check("a", out["cert_pem"])["name"] == "rig-1"
    assert vaultctl.main(["unit-revoke", "a", "rig-1", "--why", "taken from the car park", "--wait", "0"]) == 0
    said = capsys.readouterr().out
    assert "is revoked" in said and "no word from the API" in said
    e = store.unit("a", "rig-1")
    assert (e["state"], e["state_why"]) == ("revoked", "taken from the car park")
    row = store.log_lines("a")[-1]
    assert (row["what"], row["for"], row["result"], row["unit"]) == ("a unit is revoked", "at the host", "given", "rig-1")
    with pytest.raises(Refused, match="revoked"):                 # at once: the next check of its certificate
        signer.check("a", out["cert_pem"])
    with TestClient(app) as http:
        from urllib.parse import quote
        r = http.get("/v1/check", headers={"X-GS-Fleet": "a", "X-Client-Cert": quote(out["cert_pem"])})
        assert r.status_code == 403 and "revoked" in r.json()["detail"]
        assert [u["state"] for u in http.get("/v1/units", params={"fleet": "a"}).json()["units"]] == ["revoked"]
    with pytest.raises(Refused, match="gets no certificate until the fleet owner restores it"):
        board("a", "rig-1")
    assert vaultctl.main(["units", "a"]) == 0 and '"state": "revoked"' in capsys.readouterr().out
    # twice, and a unit that is none
    assert vaultctl.main(["unit-revoke", "a", "rig-1", "--wait", "0"]) != 0 and "revoked already" in capsys.readouterr().err
    assert vaultctl.main(["unit-revoke", "a", "rig-7", "--wait", "0"]) != 0 and "not a unit in the register" in capsys.readouterr().err
    assert vaultctl.main(["unit-revoke", "b", "rig-1", "--wait", "0"]) != 0     # another fleet's owner's command: not its unit
    capsys.readouterr()
    assert [r["result"] for r in store.log_lines("a") if r["what"] == "a unit is revoked"] == ["given", "refused", "refused"]
    # restored: active again, and it gets a certificate again
    assert vaultctl.main(["unit-restore", "a", "rig-1"]) == 0 and "accepts it there again" in capsys.readouterr().out
    assert store.unit("a", "rig-1")["state"] == "active" and signer.check("a", out["cert_pem"])["name"] == "rig-1"
    board("a", "rig-1")
    assert store.log_lines("a")[-2]["what"] == "a unit is restored"


def test_a_boards_certificate_without_an_entry_is_let_in_nowhere(fleets):
    _, out = board("a", "rig-1")
    store.unit_file("a", "rig-1").unlink()
    with pytest.raises(Refused, match="not a unit in the register"):
        signer.check("a", out["cert_pem"])


def test_the_fleet_owner_strikes_a_certificate_and_it_is_refused_at_the_next_call(fleets, tmp_path, capsys):
    from urllib.parse import quote
    ada, bob, eve = person(tmp_path, "a", "ada"), person(tmp_path, "a", "bob"), person(tmp_path, "a", "eve")
    other = person(tmp_path, "b", "ada")
    with TestClient(app) as http:
        def lets_in(cert: dict, fleet: str = "a") -> int:
            return http.get("/v1/check", headers={"X-GS-Fleet": fleet, "X-Client-Cert": quote(cert["cert_pem"])}).status_code
        assert [lets_in(ada), lets_in(bob), lets_in(eve), lets_in(other, "b")] == [204] * 4
        assert vaultctl.main(["strike", "a", ada["serial"], "--why", "her laptop is gone"]) == 0
        assert "is struck" in capsys.readouterr().out
        assert [lets_in(ada), lets_in(bob), lets_in(eve), lets_in(other, "b")] == [403, 204, 204, 204]
        # the forms a person or openssl writes a serial in
        n = int(bob["serial"], 16)
        colons = ":".join(f"{n:040X}"[i:i + 2] for i in range(0, 40, 2))
        assert vaultctl.main(["strike", "a", colons]) == 0 and vaultctl.main(["strike", "a", "0x" + eve["serial"].upper()]) == 0
        assert [lets_in(ada), lets_in(bob), lets_in(eve), lets_in(other, "b")] == [403, 403, 403, 204]
    capsys.readouterr()
    with pytest.raises(Refused, match="struck"):
        signer.check("a", ada["cert_pem"])
    rows = [r for r in store.log_lines("a") if r["what"] == "a certificate is struck"]
    assert [(r["for"], r["result"]) for r in rows] == [("at the host", "given")] * 3
    assert rows[0]["serial"] == format(int(ada["serial"], 16), "x") and rows[0]["why"] == "her laptop is gone"
    assert vaultctl.main(["struck", "a"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 3 and lines[0].split()[0] == format(int(ada["serial"], 16), "x") and "her laptop is gone" in lines[0]
    assert signer.struck("a") == {int(c["serial"], 16) for c in (ada, bob, eve)} and signer.struck("b") == set()
    for bad in ("not-a-number", "", "12 34", "0", "f" * 41):
        assert vaultctl.main(["strike", "a", bad]) != 0, bad
        assert "serial number" in capsys.readouterr().err
    assert len(signer.struck("a")) == 3
    assert [r["result"] for r in store.log_lines("a") if r["what"] == "a certificate is struck"][3:] == ["refused"] * 5


def _gs(fleet: str = "a"):
    key, csr = csr_for("fleet-gs")
    return key, signer.host_cert(fleet, "fleet-gs", "gs", csr)["cert_pem"]


def test_the_api_says_what_the_update_server_did_about_a_revoked_unit(fleets, tmp_path, capsys):
    """The word is the API's own, proved by its certificate of the role gs; it is a note, not a state."""
    board("a", "rig-1")
    board("a", "rig-2")
    key, cert = _gs()
    with TestClient(app) as http:
        def say(k, c, **f):
            text, sig = signed(k, "unit-followed", "a", **f)
            return http.post("/v1/unit-followed", json={"fleet": "a", "text": text.decode(), "signature": sig, "cert_pem": c})
        r = say(key, cert, unit="rig-1", update_server="rejected")
        assert r.status_code == 403 and "revoked unit only" in r.json()["detail"]          # it is active
        register.revoke("a", "rig-1")
        assert vaultctl._the_update_servers_word("a", "rig-1", 0).startswith("the update server: no word from the API")
        r = say(key, cert, unit="rig-1", update_server="rejected")
        assert r.status_code == 200 and r.json()["update_server"]["says"] == "rejected"
        assert "REJECTED there" in vaultctl._the_update_servers_word("a", "rig-1", 0)
        assert store.unit("a", "rig-1")["state"] == "revoked" and store.unit("a", "rig-2")["state"] == "active"
        assert say(key, cert, unit="rig-1", update_server="failed", detail="the update server answered 500\n again").status_code == 200
        word = vaultctl._the_update_servers_word("a", "rig-1", 0)
        assert "could NOT have it rejected (the update server answered 500 again)" in word
        # nobody else's word, no other word, and no state is changed by it
        bkey, b = board("a", "rig-3")
        register.revoke("a", "rig-2")
        assert say(bkey, b["cert_pem"], unit="rig-2", update_server="rejected").status_code == 403
        skey, scsr = csr_for("station-1")
        station = signer.host_cert("a", "station-1", "station", scsr)["cert_pem"]
        assert say(skey, station, unit="rig-2", update_server="rejected").status_code == 403
        for f in ({"unit": "rig-2", "update_server": "active"}, {"unit": "rig-2", "update_server": "accepted"},
                  {"unit": "../x", "update_server": "rejected"}, {"update_server": "rejected"}, {"unit": "rig-2"}):
            assert say(key, cert, **f).status_code == 422, f
        assert "update_server" not in store.unit("a", "rig-2")
        okey, other = _gs("b")                                   # the API's certificate of another fleet
        text, sig = signed(okey, "unit-followed", "a", unit="rig-2", update_server="rejected")
        assert http.post("/v1/unit-followed", json={"fleet": "a", "text": text.decode(), "signature": sig,
                                                    "cert_pem": other}).status_code == 403
    # a unit that is restored is said nothing of any more
    register.restore("a", "rig-1")
    assert "update_server" not in store.unit("a", "rig-1")
    # and the owner's command waits for the word
    register.revoke("a", "rig-3")
    import threading
    def later():
        e = store.unit("a", "rig-3")
        e["update_server"] = {"says": "not known there", "time": "t"}
        store.write_unit("a", e)
    threading.Timer(1.2, later).start()
    assert "not known there; nothing to reject" in vaultctl._the_update_servers_word("a", "rig-3", 20)


def test_refusals_for_callers_who_proved_nothing_cannot_fill_the_log(fleets, monkeypatch):
    """theia: the page's rate is per address, so many addresses could write refusals without end."""
    t0 = dt.datetime(2026, 12, 26, 12, 0, 5, tzinfo=dt.timezone.utc)
    clock = {"now": t0}
    monkeypatch.setattr(store, "now", lambda: clock["now"])
    before = len(store.log_lines("a", 10**6))
    for _ in range(500):
        store.log("a", "a person's certificate", "unknown", False, "no key that is listed for this name signed this")
    assert len(store.log_lines("a", 10**6)) == before + 1                       # each kind once a minute
    for i in range(200):                                                         # 200 kinds: so many lines and no more
        store.log("a", "a person's certificate", "unknown", False, f"reason number {i}")
    assert len(store.log_lines("a", 10**6)) == before + store.UNKNOWN_LINES_A_MINUTE
    # what was given, and a refusal for someone who proved who they are, is never held back
    for i in range(40):
        store.log("a", "a person's certificate", "operator ada", True, serial=str(i))
        store.log("a", "a release signature", "ada", False, "the role release is not listed for 'ada'")
    assert len(store.log_lines("a", 10**6)) == before + store.UNKNOWN_LINES_A_MINUTE + 80
    assert not [r for r in store.log_lines("b", 10**6) if r.get("for") == "unknown"]    # a fleet's bound is its own
    store.log("b", "a person's certificate", "unknown", False, "no key that is listed for this name signed this")
    assert len([r for r in store.log_lines("b", 10**6) if r.get("for") == "unknown"]) == 1
    # the minute is over: the count of what was held back is one line, and the next refusal is written again
    clock["now"] = t0 + dt.timedelta(seconds=70)
    store.log("a", "a person's certificate", "unknown", False, "no key that is listed for this name signed this")
    rows = store.log_lines("a", 10**6)
    assert rows[-2]["what"].startswith("more refusals for callers who proved nothing")
    assert rows[-2]["more"] == 499 + 200 - (store.UNKNOWN_LINES_A_MINUTE - 1) and rows[-2]["in_the_minute_from"].startswith("2026-12-26T12:00:00")
    assert rows[-1]["reason"].startswith("no key that is listed")
    # also a line that is not a refusal brings the count out
    for _ in range(5):
        store.log("a", "a person's certificate", "unknown", False, "no key that is listed for this name signed this")
    clock["now"] = t0 + dt.timedelta(seconds=140)
    store.log("a", "a unit is revoked", "at the host", True, unit="x")
    assert store.log_lines("a", 10**6)[-2]["more"] == 5


def test_the_log_and_the_register_are_the_vaults_users_alone(fleets, vault):
    board("a", "rig-1")
    register.strike("a", "abc123")
    for f in (vault / "a" / "log", store.unit_file("a", "rig-1"), vault / "a" / "register" / "struck"):
        assert f.stat().st_mode & 0o777 == 0o600, f
    for d in (vault, vault / "a", vault / "a" / "register", vault / "a" / "register" / "units"):
        assert d.stat().st_mode & 0o077 == 0, d
    # a line is only ever added: the log from before is the beginning of the log after
    old = (vault / "a" / "log").read_bytes()
    store.log("a", "a unit is revoked", "at the host", True)
    assert (vault / "a" / "log").read_bytes().startswith(old)
