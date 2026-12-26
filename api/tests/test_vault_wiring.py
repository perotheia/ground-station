"""The API carries and does not sign (step 2, lines 2, 3, 5, 19): what it asks of the signer, what it says when
the signer is away, and the list of boards it writes for the move. Keys and certificates are made in the test."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from conftest import KEY
from vaulthelp import REPO, a_station, a_vault, run_word


@pytest.fixture
def api(tmp_path, monkeypatch):
    a_vault(tmp_path, monkeypatch, fleets=("main", "second"))
    from fastapi.testclient import TestClient
    from gs_api.app import create_app
    return TestClient(create_app())


def _csr(cn: str) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    return (x509.CertificateSigningRequestBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
            .sign(ec.generate_private_key(ec.SECP256R1()), hashes.SHA256())
            .public_bytes(serialization.Encoding.PEM).decode())


def test_no_file_of_the_api_the_fleet_tools_or_the_page_opens_a_fleets_key():
    """Read from the tree: the vault's folder, a CA's key file and a release key's file are named in vault/
    only. (tools/swp-publish.sh read the release key from a folder of the host until sec/G5.)"""
    words = re.compile(r"ca\.key|security-vault|GS_VAULT_DIR|GS_VAULT_PATH|_private_ca|release\.key|artifact-signing-key")
    found = []
    for top in ("api/gs_api", "fleet", "tools", "web", "enroll", "contrib"):
        for f in (REPO / top).rglob("*"):
            if f.is_file() and f.suffix in (".py", ".sh", ".template", ".in", ".conf", ".js", ".jsx") \
                    and "node_modules" not in f.parts and words.search(f.read_text(errors="replace")):
                found.append(str(f.relative_to(REPO)))
    assert found == [], f"a fleet's key or the vault is named outside vault/: {found}"
    assert "load_pem_private_key" not in (REPO / "api/gs_api/vault_client.py").read_text()
    # what the API does load is its OWN client key, from its own folder
    pki = (REPO / "api/gs_api/routers/pki.py").read_text()
    assert pki.count("load_pem_private_key") == 1 and "(d / OWN_KEY).read_bytes()" in pki


def _board(api, unit: str, run: str, headers=KEY):
    return api.post("/api/pki/board-certificate", json={"device_id": unit, "csr_pem": _csr(unit), "run": run}, headers=headers)


def test_a_boards_certificate_is_of_the_fleet_that_the_stations_run_names(api):
    """Each fleet has its station; the fleet of a board's certificate is the one whose station signed the
    run. Nothing the carrier says changes it."""
    from cryptography import x509
    cas = {f: x509.load_pem_x509_certificate(api.get(f"/api/pki/ca?fleet={f}", headers=KEY).json()["ca_pem"].encode())
           for f in ("main", "second")}
    assert cas["main"].subject != cas["second"].subject
    for fleet, unit in (("main", "unit-7"), ("second", "unit-8")):
        r = _board(api, unit, run_word([unit], fleet), headers={**KEY, "X-GS-Fleet": "main"})     # (the header is not asked)
        assert r.status_code == 200 and r.json()["fleet"] == fleet, r.text
        x509.load_pem_x509_certificate(r.json()["cert_pem"].encode()).verify_directly_issued_by(cas[fleet])
    r = _board(api, "unit-7", run_word(["unit-7"], "second"))                 # a unit is of ONE fleet (G8)
    assert r.status_code == 403 and "another fleet" in r.json()["detail"]
    # a station of one fleet signs nothing for another: its certificate is not that fleet's
    r = _board(api, "unit-9", run_word(["unit-9"], "second", station=a_station("main")))
    assert r.status_code == 403 and "cert_pem" not in r.json(), r.text
    r = _board(api, "unit-9", run_word(["unit-9"], "nope", station=a_station("main")))
    assert r.status_code == 404, r.text


def test_the_signer_is_asked_with_no_key_at_all(api, monkeypatch):
    """Since sec/G4a nothing of the signer asks for the API key, and the API sends it nowhere: also when a
    caller's own headers carry one."""
    from gs_api import vault_client
    seen = []
    real = vault_client.transport

    def spy(method, path, body=None, headers=None):
        seen.append((path.split("?")[0], dict(headers or {})))
        return real(method, path, body, headers)
    monkeypatch.setattr(vault_client, "transport", spy)
    api.get("/api/pki/ca", headers=KEY), api.get("/api/pki/fleets", headers=KEY), api.get("/api/pki/issued", headers=KEY)
    assert _board(api, "unit-1", run_word(["unit-1"])).status_code == 200
    assert [(p, sorted(h)) for p, h in seen] == [("/v1/ca", []), ("/v1/fleets", []), ("/v1/issued", []),
                                                 ("/v1/board-certificate", [])]
    assert KEY["X-GS-Key"] not in json.dumps([[p, h, ] for p, h in seen])
    assert "GS_API_KEY" not in (REPO / "api/gs_api/vault_client.py").read_text()
    assert api.post("/api/pki/sign", json={"device_id": "unit-2", "csr_pem": _csr("unit-2")}, headers=KEY).status_code in (404, 405)
    assert "unit-2" not in [row["device_id"] for row in api.get("/api/pki/issued", headers=KEY).json()["issued"]]


def test_the_fleets_state_is_shown_with_what_the_owner_has_to_do(api, tmp_path):
    assert api.get("/api/pki/fleets").status_code == 401
    got = api.get("/api/pki/fleets", headers=KEY).json()["fleets"]
    nobody = "nobody is listed for this fleet"                 # said until the fleet owner lists the first person
    assert [(f["fleet"], f["default"], [n.split(",")[0] for n in f["notices"]]) for f in got] == [
        ("main", True, [nobody]), ("second", False, [nobody])]
    assert all(f["ca_not_after"].startswith("9999-12-31") for f in got)
    state = tmp_path / "security-vault/second/state.json"
    state.write_text(json.dumps({"keys_in_two_places": True}))
    second = api.get("/api/pki/fleets", headers=KEY).json()["fleets"][1]
    assert second["keys_in_two_places"] and "finish the move (vaultctl move-in second --finish)" in " ".join(second["notices"])


def test_at_its_start_the_api_says_what_the_signer_says(api, tmp_path, caplog):
    import logging
    from gs_api import app as gs_app
    (tmp_path / "security-vault/main/state.json").write_text(json.dumps({"keys_in_two_places": True}))
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        gs_app._say_vault_state()
    assert "fleet main: this fleet's keys are in two places" in caplog.text


def test_when_the_signer_is_away_the_api_says_so_and_signs_nothing(api, monkeypatch):
    from fastapi import HTTPException
    from gs_api import vault_client

    def away(*_a, **_k):
        raise HTTPException(status_code=503, detail=f"{vault_client.DOWN}: connection refused")
    monkeypatch.setattr(vault_client, "transport", away)
    for r in (api.get("/api/pki/ca", headers=KEY),
              _board(api, "unit-1", run_word(["unit-1"]))):
        assert r.status_code == 503 and "gs-vault" in r.json()["detail"]
    assert api.get("/api/health").status_code == 200


def test_the_real_transport_reports_a_signer_that_is_not_there(monkeypatch):
    from fastapi import HTTPException
    from gs_api import vault_client
    monkeypatch.setenv("GS_VAULT_URL", "http://127.0.0.1:9")            # the discard port: nothing answers
    monkeypatch.setattr(vault_client, "transport", vault_client._http)
    with pytest.raises(HTTPException) as e:
        vault_client.ask("GET", "/v1/fleets")
    assert e.value.status_code == 503 and vault_client.DOWN in e.value.detail


def test_the_list_of_boards_for_the_move_is_the_update_servers_accepted_devices(wire, mender, tmp_path, monkeypatch, capsys):
    """hostpki units -> vaultctl move-in --units: every accepted board with a name is on the list and comes
    into the register as active; a pending one is not on it."""
    a_vault(tmp_path, monkeypatch, fleets=())
    from gs_api import hostpki
    from gs_vault import signer, store
    accepted = sorted({(a.get("identity_data") or {}).get("device_id") for a in mender.auth_devices()
                       if a.get("status") == "accepted" and (a.get("identity_data") or {}).get("device_id")})
    others = [a for a in mender.auth_devices() if a.get("status") != "accepted"]
    assert accepted, "the recorded answers have no accepted device with a name"
    assert hostpki.main(["units"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [u["unit"] for u in listed["units"]] == accepted
    assert not {(a.get("identity_data") or {}).get("device_id") for a in others} & set(accepted)
    f = tmp_path / "units.json"
    f.write_text(json.dumps(listed))
    old = _old_ca(tmp_path / "old")
    signer.move_in("main", old, None, signer.read_units(f), yes=True)
    assert sorted(u["unit"] for u in store.units("main")) == accepted
    assert {u["state"] for u in store.units("main")} == {"active"}


def _old_ca(folder: Path) -> Path:
    """A station's CA from before the vault, at its old place."""
    import datetime as dt
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    from gs_vault import certs
    folder.mkdir(parents=True)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "perotheia fleet CA")])
    now = dt.datetime.now(dt.timezone.utc)
    crt = certs.ca_certificate(key, name, now - dt.timedelta(days=30), now + dt.timedelta(days=3000))
    (folder / "ca.key").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                      serialization.NoEncryption()))
    (folder / "ca.crt").write_bytes(crt.public_bytes(serialization.Encoding.PEM))
    return folder
