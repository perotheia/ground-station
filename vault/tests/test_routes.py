"""The signer's routes: no key opens them, and none of them is a deed of the fleet owner (step 2, lines 2, 3)."""
from __future__ import annotations

from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from conftest import csr_for, signed
from gs_vault import signer
from gs_vault.app import app


@pytest.fixture
def http(vault):
    return TestClient(app)


def test_the_routes_are_these_and_no_deed_of_the_host_is_among_them(http):
    routes = sorted((r.path, sorted(r.methods - {"HEAD"})) for r in app.routes)
    assert routes == [("/healthz", ["GET"]), ("/v1/ca", ["GET"]), ("/v1/check", ["GET"]), ("/v1/fleets", ["GET"]),
                      ("/v1/issued", ["GET"]), ("/v1/relay-sign", ["POST"]), ("/v1/renew", ["POST"])]
    for path in ("/v1/fleet-new", "/v1/fleets/a", "/v1/cert", "/v1/web-cert", "/v1/move-in", "/v1/people", "/v1/log"):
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


def test_the_relay_by_the_route_asks_for_the_api_key(http):
    from conftest import RELAY_KEY
    signer.fleet_new("a")
    body = {"fleet": "a", "device_id": "mallory", "role": "operator", "csr_pem": csr_for("mallory")[1]}
    assert http.post("/v1/relay-sign", json=body).status_code == 401
    assert http.post("/v1/relay-sign", json=body, headers={"X-GS-Key": "guess"}).status_code == 401
    assert http.post("/v1/relay-sign", json=body, headers={"X-GS-Key": RELAY_KEY}).status_code == 200


def test_public_reads_show_no_private_thing(http, vault):
    signer.fleet_new("a")
    blob = http.get("/v1/fleets").text + http.get("/v1/ca").text + http.get("/v1/issued").text
    assert "BEGIN CERTIFICATE" in blob and "PRIVATE" not in blob
    assert http.get("/v1/ca?fleet=a").json()["ca_pem"].encode() == (vault / "a/ca/ca.crt").read_bytes()
