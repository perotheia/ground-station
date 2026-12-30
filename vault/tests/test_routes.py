"""The signer's routes: no key opens them, and none of them is a deed of the fleet owner (step 2, lines 2, 3)."""
from __future__ import annotations

from pathlib import Path

from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from conftest import csr_for, signed
from gs_vault import signer, store
from gs_vault.app import app


@pytest.fixture
def http(vault):
    return TestClient(app)


def test_the_routes_are_these_and_no_deed_of_the_host_is_among_them(http):
    routes = sorted((r.path, sorted(r.methods - {"HEAD"})) for r in app.routes)
    assert routes == [("/healthz", ["GET"]), ("/v1/artifact-check", ["POST"]), ("/v1/asset-deed", ["POST"]),
                      ("/v1/board-certificate", ["POST"]), ("/v1/ca", ["GET"]), ("/v1/check", ["GET"]), ("/v1/fleets", ["GET"]),
                      ("/v1/issued", ["GET"]), ("/v1/person-certificate", ["POST"]), ("/v1/provision-run", ["POST"]),
                      ("/v1/release-key", ["GET"]), ("/v1/release-signature", ["POST"]), ("/v1/renew", ["POST"]),
                      ("/v1/unit-followed", ["POST"]), ("/v1/units", ["GET"]), ("/v1/update-key", ["POST"])]
    for path in ("/v1/fleet-new", "/v1/fleets/a", "/v1/cert", "/v1/web-cert", "/v1/move-in", "/v1/people", "/v1/log",
                 "/v1/person-add", "/v1/person-roles", "/v1/person-remove", "/v1/people/ada", "/v1/unit-revoke",
                 "/v1/unit-restore", "/v1/strike", "/v1/units", "/v1/units/rig-1"):
        assert http.post(path, json={"fleet": "a"}).status_code in (404, 405)


def test_with_no_fleet_in_the_vault_the_signer_says_what_the_owner_does(http):
    assert http.get("/healthz").json() == {"ok": True, "fleets": 0}
    r = http.get("/v1/ca")
    assert r.status_code == 503 and "vaultctl fleet-new" in r.json()["detail"]
    assert http.get("/v1/fleets").json() == {"fleets": []}


def test_the_page_learns_fleet_name_and_role_from_the_certificate_itself(http):
    signer.fleet_new("a"), signer.fleet_new("b")
    cert = signer.host_cert("a", "station-1", "station", csr_for("station-1")[1])["cert_pem"]
    r = http.get("/v1/check", headers={"X-GS-Fleet": "a", "X-Client-Cert": quote(cert)})
    assert r.status_code == 204
    assert (r.headers["X-GS-Fleet"], r.headers["X-GS-Caller"], r.headers["X-GS-Role"]) == ("a", "station-1", "station")
    assert http.get("/v1/check", headers={"X-GS-Fleet": "b", "X-Client-Cert": quote(cert)}).status_code == 403
    assert http.get("/v1/check", headers={"X-GS-Fleet": "a"}).status_code == 403
    # the page gets a yes or a no, whatever was wrong
    assert http.get("/v1/check", headers={"X-GS-Fleet": "a", "X-Client-Cert": "junk"}).status_code == 403
    assert http.get("/v1/check", headers={"X-GS-Fleet": "nope", "X-Client-Cert": quote(cert)}).status_code == 403
    assert http.get("/v1/check", headers={"X-GS-Fleet": "../a", "X-Client-Cert": quote(cert)}).status_code == 403
    # and the place of the page says which roles it is for
    ok = {"X-GS-Fleet": "a", "X-Client-Cert": quote(cert)}
    assert http.get("/v1/check?roles=operator", headers=ok).status_code == 403
    assert http.get("/v1/check?roles=operator,station", headers=ok).status_code == 204
    # who names no fleet means the station's first
    assert http.get("/v1/check", headers={"X-Client-Cert": quote(cert)}).headers["X-GS-Fleet"] == "a"


def test_a_renewal_by_the_route_needs_the_proof_and_no_key(http):
    signer.fleet_new("a")
    key, csr = csr_for("fleet-gs")
    cert = signer.host_cert("a", "fleet-gs", "gs", csr)["cert_pem"]
    text, sig = signed(key, "renew", "a", csr_pem=csr)
    body = {"fleet": "a", "text": text.decode(), "signature": sig, "cert_pem": cert}
    r = http.post("/v1/renew", json=body, headers={"X-GS-Key": "whatever the API holds"})
    assert r.status_code == 200 and r.json()["role"] == "gs"
    assert http.post("/v1/renew", json=body).status_code == 403                       # once
    assert http.post("/v1/renew", json={**body, "signature": "AAAA"}).status_code == 403
    assert http.post("/v1/renew", json={**body, "role": "station"}).status_code == 422   # no field for it
    assert http.get("/v1/issued?fleet=a").json()["count"] == 2


def test_with_no_fleet_the_page_is_told_that_the_signer_cannot_say(http):
    assert http.get("/v1/check", headers={"X-Client-Cert": "x"}).status_code == 503


def test_the_relay_is_gone_and_no_key_buys_a_boards_certificate(http, monkeypatch):
    """Step 2's last line for the API key: it obtains no signature anywhere. The route that signed for who
    held it is not there, the signer reads no key from its environment, and the route in its place gives a
    board's certificate for a station's run only."""
    signer.fleet_new("a")
    monkeypatch.setenv("GS_API_KEY", "the-key-of-the-api")          # even with one in the signer's hands
    body = {"fleet": "a", "device_id": "unit-9", "role": "rig", "csr_pem": csr_for("unit-9")[1]}
    for headers in ({}, {"X-GS-Key": "the-key-of-the-api"}):
        assert http.post("/v1/relay-sign", json=body, headers=headers).status_code == 404
        for path in ("/v1/board-certificate", "/v1/provision-run"):
            r = http.post(path, json=body, headers=headers)
            assert r.status_code == 422 and "cert_pem" not in r.json(), r.text
            r = http.post(path, json={"text": "{}", "signature": "", "cert_pem": "", "device_id": "unit-9",
                                      "csr_pem": body["csr_pem"]}, headers={**headers, "X-GS-Fleet": "a"})
            assert r.status_code in (403, 422) and "cert_pem" not in r.json(), r.text
    assert signer.issued("a") == [] and store.unit("a", "unit-9") is None
    src = "".join(f.read_text() for f in (Path(signer.__file__).parent).glob("*.py"))
    assert "GS_API_KEY" not in src and "x_gs_key" not in src and "relay" not in src.lower()


def test_a_stations_run_by_the_routes(http):
    """The two routes as the API uses them: the check before a play, then the board's certificate. The
    fleet is the one the run names; by the page the block names it too, and another fleet's run is refused."""
    from conftest import a_run, a_station
    signer.fleet_new("a")
    signer.fleet_new("b")
    run = a_run("b", a_station("b"), ["unit-9", "unit-10"])
    body = {"text": run["text"].decode(), "signature": run["signature_b64"], "cert_pem": run["cert_pem"]}
    r = http.post("/v1/provision-run", json={**body, "device_id": "unit-9"})
    assert r.status_code == 200 and r.json()["fleet"] == "b" and r.json()["station"] == "station-1", r.text
    assert r.json()["units"] == ["unit-9", "unit-10"] and r.json()["known"] is False and r.json()["worker"] == "wim"
    assert http.post("/v1/provision-run", json={**body, "device_id": "unit-11"}).status_code == 403
    assert http.post("/v1/provision-run", json=body, headers={"X-GS-Fleet": "a"}).status_code == 403
    assert store.unit("b", "unit-9") is None                                    # the check gave nothing
    key, csr = csr_for("unit-9")
    r = http.post("/v1/board-certificate", json={**body, "device_id": "unit-9", "csr_pem": csr}, headers={"X-GS-Fleet": "a"})
    assert r.status_code == 403 and "fleet" in r.json()["detail"]
    r = http.post("/v1/board-certificate", json={**body, "device_id": "unit-9", "csr_pem": csr})
    assert r.status_code == 200 and r.json()["fleet"] == "b" and r.json()["role"] == "rig", r.text
    assert signer.check("b", r.json()["cert_pem"])["name"] == "unit-9"
    assert "PRIVATE" not in r.text and store.unit("b", "unit-9")["run"]["station"] == "station-1"


def test_public_reads_show_no_private_thing(http, vault):
    signer.fleet_new("a")
    blob = http.get("/v1/fleets").text + http.get("/v1/ca").text + http.get("/v1/issued").text
    assert "BEGIN CERTIFICATE" in blob and "PRIVATE" not in blob
    assert http.get("/v1/ca?fleet=a").json()["ca_pem"].encode() == (vault / "a/ca/ca.crt").read_bytes()


def test_a_persons_certificate_by_the_route_is_for_the_fleet_that_the_caller_of_the_route_names(http, tmp_path):
    """The page's open place hands the request to this route with its block's fleet (X-GS-Fleet). The signed
    text must be for that fleet; nothing else that comes with the call is read."""
    from conftest import person_request, ssh_key
    signer.fleet_new("a"), signer.fleet_new("b")
    key, pub = ssh_key(tmp_path / "ada")
    signer.person_add("b", "ada", ["operator"], pub)

    def ask(fleet_in_text, **headers):
        text, sig, _ = person_request(key, fleet_in_text, "ada")
        return http.post("/v1/person-certificate", json={"text": text.decode(), "signature": sig}, headers=headers)
    r = ask("b", **{"X-GS-Fleet": "b"})
    assert r.status_code == 200 and r.json()["fleet"] == "b" and r.json()["role"] == "operator"
    assert ask("b", **{"X-GS-Fleet": "a"}).status_code == 403            # b's person in a's block
    assert ask("b").status_code == 403                                   # no fleet named: the station's first, a
    assert ask("b", **{"X-GS-Fleet": "nope"}).status_code == 403         # (and it does not say which fleets exist)
    # headers that mean something elsewhere mean nothing here
    r = ask("a", **{"X-GS-Fleet": "a", "X-GS-Key": "anything", "X-GS-Caller": "ada", "X-GS-Door": "page"})
    assert r.status_code == 403 and "no key that is listed" in r.json()["detail"]
    for body in ({"text": "x" * 9000, "signature": "s"}, {"text": "{}"}, {"signature": "s"}, {},
                 {"fleet": "b", "device_id": "ada", "role": "operator", "csr_pem": csr_for("ada")[1]}):
        assert http.post("/v1/person-certificate", json=body, headers={"X-GS-Fleet": "b"}).status_code == 422
    assert [r["device_id"] for r in signer.issued("b")] == ["ada"] and signer.issued("a") == []
