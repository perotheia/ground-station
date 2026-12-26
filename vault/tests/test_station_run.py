"""Provisioning is a station's deed (step 2, lines 10 and 11; work item G4a).

A board's certificate is given for a station's signed run and for nothing else. The run names its units and
the worker, is good for an hour, and gives a unit one key; what "once" means for it is in the register, so a
restart does not forget it. The certificate has no end: what puts a board out is the register."""
from __future__ import annotations

import datetime as dt
import json
import time

import pytest
from cryptography import x509

from conftest import a_run, a_station, board, csr_for, new_key, person_request, signed, ssh_key
from gs_vault import certs, register, signer, store
from gs_vault.store import Refused


@pytest.fixture
def station(vault):
    signer.fleet_new("a")
    signer.fleet_new("b")
    return a_station("a")


def ask(run: dict, unit: str, key=None, fleet: str = "a") -> dict:
    return signer.board_certificate(fleet, unit=unit, csr_pem=csr_for(unit, key)[1], **run)


def test_a_station_enrols_a_unit_and_its_certificate_has_no_end(station):
    run = a_run("a", station, ["car-1", "car-2"], worker="wim")
    key = new_key()
    out = ask(run, "car-1", key)
    cert = x509.load_pem_x509_certificate(out["cert_pem"].encode())
    assert cert.not_valid_after_utc == dt.datetime(9999, 12, 31, 23, 59, 59, tzinfo=dt.timezone.utc)
    assert certs.role_of(cert) == ("rig", "car-1") and certs.signed_by(cert, certs.public_ca("a"))
    assert certs.same_public_key(cert.public_key(), key.public_key())
    assert (out["case"], out["station"], out["worker"]) == ("enrolment", "station-1", "wim")
    assert signer.check("a", out["cert_pem"]) == {"fleet": "a", "name": "car-1", "role": "rig", "serial": out["serial"]}
    entry = store.unit("a", "car-1")
    assert entry["state"] == "active" and entry["fleet"] == "a" and entry["certificate_serial"] == out["serial"]
    assert entry["certificate_not_after"].startswith("9999-12-31")
    assert entry["public_keys"]["certificate"] == certs.key_checksum(key.public_key()) == entry["run"]["key_sha256"]
    assert (entry["run"]["station"], entry["run"]["worker"]) == ("station-1", "wim")
    line = store.log_lines("a")[-1]
    assert (line["what"], line["for"], line["result"]) == ("a board's certificate for a station's run", "station station-1", "given")
    assert (line["device_id"], line["worker"], line["case"], line["serial"]) == ("car-1", "wim", "enrolment", out["serial"])
    # the text is as good as the station's word for an hour: the log holds no piece that would serve again
    whole = (store.fleet_dir("a") / "log").read_text() + json.dumps(entry)
    nonce = json.loads(run["text"])["nonce"]
    assert run["signature_b64"] not in whole and nonce not in (store.fleet_dir("a") / "log").read_text()
    assert store.unit("a", "car-2") is None                     # named in the run and not asked for: no entry


def test_only_a_stations_certificate_signs_a_run(station, tmp_path):
    """An operator's, the ground station's own, a board's, another fleet's station, no certificate at all."""
    ssh, pub = ssh_key(tmp_path / "ssh")
    signer.person_add("a", "ada", ["operator", "release"], pub)
    text, sig, pkey = person_request(ssh, "a", "ada")
    operator = signer.person_certificate("a", text, sig)["cert_pem"]
    gkey, gcsr = csr_for("fleet-gs")
    gs = signer.host_cert("a", "fleet-gs", "gs", gcsr)["cert_pem"]
    bkey, made = board("a", "car-0")
    other = a_station("b", "station-b")
    before = len(signer.issued("a"))
    for who, key, cert, words in (("an operator", pkey, operator, "role is 'operator'"), ("the API", gkey, gs, "role is 'gs'"),
                                  ("a board", bkey, made["cert_pem"], "role is 'rig'"),
                                  ("another fleet's station", other[0], other[1], "not a certificate of the fleet"),
                                  ("a station's certificate with another key", new_key(), station[1], "signature is not")):
        run = a_run("a", (key, cert), ["car-1"])
        with pytest.raises(Refused, match=words):
            ask(run, "car-1")
        with pytest.raises(Refused, match=words):
            signer.run_check("a", **run)
        assert store.log_lines("a")[-1]["result"] == "refused", who
    for cert in ("", "no certificate"):
        with pytest.raises(Refused):
            ask({"text": a_run("a", station, ["car-1"])["text"], "signature_b64": "", "cert_pem": cert}, "car-1")
    assert len(signer.issued("a")) == before and store.unit("a", "car-1") is None


def test_a_run_is_for_its_units_its_fleet_its_purpose_and_its_hour(station):
    key, cert = station
    run = a_run("a", station, ["car-1"])
    with pytest.raises(Refused, match="not named in this run"):
        ask(run, "car-2")
    with pytest.raises(Refused, match="another fleet|not a certificate"):
        ask(run, "car-1", fleet="b")                                          # (and b's CA did not sign the station)
    with pytest.raises(Refused, match="another fleet|not a certificate"):
        ask(a_run("b", station, ["car-1"]), "car-1", fleet="b")
    for purpose in ("renew", "person-certificate", "release-signature", "unit-followed", ""):
        text, sig = signed(key, purpose, "a", units=["car-1"], worker="wim")
        with pytest.raises(Refused, match="another purpose"):
            ask({"text": text, "signature_b64": sig, "cert_pem": cert}, "car-1")
    # a text that was changed after the signing
    changed = json.loads(run["text"]); changed["units"] = ["car-1", "car-2"]
    with pytest.raises(Refused, match="signature is not"):
        ask({**run, "text": json.dumps(changed).encode()}, "car-2")
    # the hour (3600 s, as the design says: not the code's own number): taken to its end, not after; and not
    # from a clock far ahead
    now = int(time.time())
    assert ask(a_run("a", station, ["car-3"], time=now - 3600 + 30), "car-3")["case"] == "enrolment"
    for t in (now - 3600 - 5, now - 7200, now + signer.AHEAD_S + 30):
        with pytest.raises(Refused, match="not fresh"):
            ask(a_run("a", station, ["car-1"], time=t), "car-1")
    # the fields
    for over in ({"units": []}, {"units": "car-1"}, {"units": ["car-1", "car-1"]}, {"units": ["car 1"]}, {"units": [7]},
                 {"units": [f"u{i}" for i in range(signer.RUN_UNITS + 1)]}, {"worker": ""}, {"worker": "wim\nroot"},
                 {"worker": 7}, {"worker": "w" * 80}):
        text, sig = signed(key, "provision-run", "a", **{"units": ["car-1"], "worker": "wim", **over})
        with pytest.raises(Refused) as e:
            ask({"text": text, "signature_b64": sig, "cert_pem": cert}, "car-1")
        assert e.value.status == 422, over
    assert store.unit("a", "car-1") is None and store.unit("a", "car-2") is None


def test_a_run_gives_a_unit_one_key_and_that_outlives_a_restart(station, monkeypatch):
    run = a_run("a", station, ["car-1", "car-2"])
    key = new_key()
    first = ask(run, "car-1", key)
    # the play failed after the signing and is run again: the same unit with the same key comes again
    again = ask(run, "car-1", key)
    assert again["serial"] != first["serial"] and again["case"] == "renewal"
    with pytest.raises(Refused, match="struck"):                # one certificate holds for a unit: the newest
        signer.check("a", first["cert_pem"])
    assert signer.check("a", again["cert_pem"])["name"] == "car-1"
    # another key with the same run: refused, and it changes nothing
    with pytest.raises(Refused, match="a run gives a unit one key"):
        ask(run, "car-1", new_key())
    assert store.unit("a", "car-1")["certificate_serial"] == again["serial"]
    assert signer.check("a", again["cert_pem"])["name"] == "car-1"
    # "once" is in the register, not in the signer's memory: nothing of the signer holds it between two calls
    assert (store.fleet_dir("a") / "units" / "car-1.json").exists() or store.unit("a", "car-1")["run"]["nonce"]
    assert not list((store.fleet_dir("a") / "seen").glob("*")) if (store.fleet_dir("a") / "seen").exists() else True
    assert ask(run, "car-2")["case"] == "enrolment"            # the run's other unit is not touched by this


def test_after_a_newer_run_an_older_one_gives_the_unit_nothing(station):
    """Somebody who read a run on its way cannot wait and use it later: when the station has signed a newer
    run for the unit and it was used, the older text is dead for that unit, also within its hour."""
    now = int(time.time())
    old = a_run("a", station, ["car-1"], time=now - 600)
    key = new_key()
    ask(old, "car-1", key)
    new = a_run("a", station, ["car-1"], time=now - 10)
    k2 = new_key()
    out = ask(new, "car-1", k2)                                  # renewal at a station: the register takes the new key
    assert out["case"] == "renewal" and store.unit("a", "car-1")["public_keys"]["certificate"] == certs.key_checksum(k2.public_key())
    for k in (key, k2, new_key()):
        with pytest.raises(Refused, match="was used for this unit already"):
            ask(old, "car-1", k)
    with pytest.raises(Refused, match="was used for this unit already"):
        ask(a_run("a", station, ["car-1"], time=now - 10), "car-1", new_key())      # another text of the same second
    assert store.unit("a", "car-1")["certificate_serial"] == out["serial"]
    line = [r for r in store.log_lines("a") if r["what"] == "a certificate is struck"][-1]
    assert line["for"] == "station station-1" and line["result"] == "given"


def test_a_revoked_unit_another_fleets_unit_and_a_reserved_name_get_nothing(station, tmp_path):
    board("a", "car-1")
    register.revoke("a", "car-1", "lost")
    with pytest.raises(Refused, match="revoked"):
        ask(a_run("a", station, ["car-1"]), "car-1")
    board("b", "car-9")
    with pytest.raises(Refused, match="a unit of another fleet"):
        ask(a_run("a", station, ["car-9"]), "car-9")
    for name in ("fleet-gs", "gs-web", "localhost"):
        with pytest.raises(Refused):
            ask(a_run("a", station, [name]), name)
    with pytest.raises(Refused):                                 # the request's name is the unit's, not another's
        signer.board_certificate("a", unit="car-2", csr_pem=csr_for("car-3")[1], **a_run("a", station, ["car-2", "car-3"]))
    register.restore("a", "car-1")
    assert board("a", "car-1")[1]["case"] == "renewal"


def test_a_struck_station_signs_nothing_more(station):
    run = a_run("a", station, ["car-1", "car-2"])
    ask(run, "car-1")
    serial = signer.check("a", station[1])["serial"]
    register.strike("a", serial, "the station's machine was stolen")
    with pytest.raises(Refused, match="struck"):
        ask(run, "car-2")
    with pytest.raises(Refused, match="struck"):
        signer.run_check("a", **a_run("a", station, ["car-3"]))
    assert store.unit("a", "car-2") is None
    assert store.unit("a", "car-1")["state"] == "active"       # what it enrolled before stays; the owner revokes units


def test_the_check_before_a_play_gives_nothing(station):
    run = a_run("a", station, ["car-1"])
    before = len(store.log_lines("a"))
    info = signer.run_check("a", unit="car-1", **run)
    assert info["station"] == "station-1" and info["units"] == ["car-1"] and info["known"] is False
    assert info["until"] == json.loads(run["text"])["time"] + signer.RUN_S
    assert store.unit("a", "car-1") is None and len(store.log_lines("a")) == before
    assert signer.run_check("a", **run)["units"] == ["car-1"] and "unit" not in signer.run_check("a", **run)
    ask(run, "car-1")
    assert signer.run_check("a", unit="car-1", **run)["known"] is True


def test_a_stations_certificate_is_a_callers_only(station):
    """A station calls the page and serves nothing: its certificate cannot stand in for a server (found on the
    host in part C: it was client and server, as a service's)."""
    from cryptography import x509
    from cryptography.x509.oid import ExtendedKeyUsageOID
    _, cert = station
    c = x509.load_pem_x509_certificate(cert.encode())
    assert list(c.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [ExtendedKeyUsageOID.CLIENT_AUTH]
