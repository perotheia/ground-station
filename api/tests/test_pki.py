"""The signer gives each caller its own kind (security model, rule A3).

Over the network the route signs for the roles `rig` and `operator` only. The roles of the ground station's own
services and of stations (`gs`, `station`) are made at the host, and so is every certificate with a reserved
name. Certificates and keys are made in the test; nothing here is a real fleet's.
"""
from __future__ import annotations

import pytest

from conftest import KEY, A_RUN
from vaulthelp import a_vault, host_cert, person_cert, web_cert, a_station, run_word

from gs_vault.store import Refused


def _csr(cn: str) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])).sign(key, hashes.SHA256()))
    return csr.public_bytes(serialization.Encoding.PEM).decode()


def _role_of(cert_pem: str) -> tuple[str, str, list[str]]:
    """(CN, the role in the URI name, the DNS names) of a certificate."""
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    c = x509.load_pem_x509_certificate(cert_pem.encode())
    san = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    uri = san.get_values_for_type(x509.UniformResourceIdentifier)
    assert len(uri) == 1 and uri[0].startswith("theia:")
    return (c.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value, uri[0].split(":")[1],
            san.get_values_for_type(x509.DNSName))


@pytest.fixture
def signer(tmp_path, monkeypatch):
    a_vault(tmp_path, monkeypatch)       # the vault with the fleet "main", and the signer behind the API
    a_station()                          # and the station that the fleet owner made at the host
    from fastapi.testclient import TestClient
    from gs_api.app import create_app
    return TestClient(create_app())


def _sign(c, device_id: str, role: str | None, headers=KEY, run: str | None = None):
    """A board's certificate as colony's play asks for it: the board's request and a station's run that names
    the unit. The route gives a board's certificate and no other: a `role` in the body is a field it does
    not know."""
    body = {"device_id": device_id, "csr_pem": _csr(device_id),
            "run": run_word([device_id]) if run is None else run}
    if role not in (None, "rig"):
        body["role"] = role
    return c.post("/api/pki/board-certificate", json=body, headers=headers)


def _given(c) -> list[dict]:
    """What the fleet's CA gave, but for the station of these tests (made at the host by the fixture)."""
    return [r for r in c.get("/api/pki/issued", headers=KEY).json()["issued"] if r.get("device_id") != "station-01"]


@pytest.mark.parametrize("role", ["operator", "service", "release"])
@pytest.mark.parametrize("marks", [{}, {"X-GS-Door": "page", "X-GS-Fleet": "main", "X-GS-Caller": "alice", "X-GS-Role": "operator"},
                                   {"X-GS-Caller": "alice"}])
def test_the_key_buys_no_persons_certificate_by_any_door(signer, role, marks, tmp_path):
    """Step 2, line 9: the API key gives no person's certificate, at the host's door or by the page, for a
    new person or for one who is listed and holds a certificate; also not with a station's run beside it."""
    for listed in (False, True):
        if listed:
            person_cert(tmp_path, "alice", roles=("operator", "service", "release"))
        before = signer.get("/api/pki/issued", headers=KEY).json()["count"]
        for run in (None, "", A_RUN):
            r = _sign(signer, "alice", role, headers={**KEY, **marks}, run=run)
            assert r.status_code in (403, 422) and "cert_pem" not in r.json(), r.text
        assert signer.get("/api/pki/sign", headers=KEY).status_code == 404
        r = signer.post("/api/pki/sign", json={"device_id": "alice", "csr_pem": _csr("alice"), "role": role}, headers={**KEY, **marks})
        assert r.status_code in (403, 404, 405), r.text                    # the route that signed for the key is gone
        assert signer.get("/api/pki/issued", headers=KEY).json()["count"] == before


def test_the_key_alone_buys_no_boards_certificate_either(signer):
    """Step 2's last line for the key: it obtains no signature anywhere, the host's door included. Without a
    station's run, with a word that is none, with a run for another unit: nothing."""
    for run in ("", A_RUN, "not-a-run", run_word(["unit-0002"])):
        r = _sign(signer, "unit-0001", "rig", run=run)
        assert r.status_code in (403, 422) and "cert_pem" not in r.json(), (run[:12], r.text)
    assert "station" in _sign(signer, "unit-0001", "rig", run="").json()["detail"]
    assert _given(signer) == []


@pytest.mark.parametrize("role", ["rig", None])
def test_network_roles_are_signed(signer, role):
    r = _sign(signer, "unit-0001", role)
    assert r.status_code == 200, r.text
    cn, got, dns = _role_of(r.json()["cert_pem"])
    assert cn == "unit-0001" and got == (role or "rig")
    assert f"{got}.fleet.theia" in dns


@pytest.mark.parametrize("role", ["gs", "station"])
def test_host_only_roles_are_refused_over_the_network(signer, role):
    """The API key does not buy the ground station's own role, nor a station's."""
    r = _sign(signer, "unit-0001", role)
    assert r.status_code == 422 and "cert_pem" not in r.json(), r.text     # the route knows no role: a board's only
    assert not any(row["role"] == role for row in _given(signer))


@pytest.mark.parametrize("role", ["rig"])
@pytest.mark.parametrize("name", ["fleet-gs\n", "gs-web\n", "unit-0001\n", "\nunit-0001", "unit\n-0001"])
def test_a_name_with_a_line_break_is_not_a_name(signer, name, role):
    """A pattern's `$` also matches before a line end: "fleet-gs" with a line break behind it walked past the
    reserved names and was signed. The whole text must be the name."""
    r = _sign(signer, name, role)
    assert r.status_code == 422, r.text
    assert not _given(signer)


@pytest.mark.parametrize("role", ["rig", "operator", "gs"])
@pytest.mark.parametrize("name", ["fleet-gs", "Fleet-GS", "gs.fleet.theia", "rig.fleet.theia", "fleet.theia",
                                  "x.gs.fleet.theia"])
def test_reserved_names_are_refused_with_any_role(signer, name, role):
    """`fleet-gs` is the name com's tables know the ground station by; `<role>.fleet.theia` is the name a client
    checks a server of that role by. Neither is a unit's or a person's name."""
    r = _sign(signer, name, role)
    assert r.status_code == (403 if role == "rig" else 422), r.text
    assert not _given(signer)


def test_unknown_role_is_not_a_role(signer):
    assert _sign(signer, "unit-0001", "root").status_code == 422


def test_the_key_is_not_asked_the_stations_run_is(signer):
    """colony's play holds no key of the host: at the host's door the board's certificate is asked without
    one, and only the station's run buys it."""
    assert _sign(signer, "unit-0001", "rig", headers={}).status_code == 200
    r = signer.post("/api/pki/board-certificate", json={"device_id": "unit-0002", "csr_pem": _csr("unit-0002")})
    assert r.status_code == 403 and "station" in r.json()["detail"]
    assert signer.get("/api/devices").status_code == 401             # every other call still asks the key


def test_the_ground_stations_own_certificate_is_the_owners_first_and_then_renewed_by_its_own_proof(signer, monkeypatch):
    """The API's own client key is its own, not a fleet's. The first certificate is the fleet owner's deed at
    the host; near its end gs-api asks the signer again with a request that the current key signs."""
    import datetime as dt
    from cryptography import x509
    from gs_api import hostpki
    from gs_api.routers import pki
    with pytest.raises(RuntimeError, match="vaultctl cert main fleet-gs --role gs"):
        pki.gs_client_identity()                         # nothing is made by itself any more
    hostpki.take_cert("main", host_cert("gs", "fleet-gs", hostpki.csr("main")))      # the owner's one line
    ca, key, first = pki.gs_client_identity()
    cn, role, _ = _role_of(first.decode())
    assert (cn, role) == ("fleet-gs", "gs") and b"PRIVATE KEY" in key
    x509.load_pem_x509_certificate(first).verify_directly_issued_by(x509.load_pem_x509_certificate(ca))
    assert pki.gs_client_identity()[2] == first          # fresh: the same one

    monkeypatch.setattr(pki, "RENEW_BELOW", dt.timedelta(days=100))      # now it is near its end
    _, key2, second = pki.gs_client_identity()
    assert second != first and key2 != key and _role_of(second.decode())[:2] == ("fleet-gs", "gs")
    monkeypatch.setattr(pki, "RENEW_BELOW", dt.timedelta(days=15))
    assert pki.gs_client_identity()[2] == second
    rows = _given(signer)
    assert [(r["device_id"], r["role"], r["for"]) for r in rows] == [
        ("fleet-gs", "gs", "at the host"), ("fleet-gs", "gs", "gs fleet-gs")]


def test_the_api_keeps_only_a_certificate_that_is_its_own_keys(signer):
    from gs_api import hostpki
    from gs_api.routers import pki
    hostpki.csr("main")
    with pytest.raises(SystemExit, match="not for the ground station's own key"):
        hostpki.take_cert("main", host_cert("gs", "fleet-gs", _csr("fleet-gs")))     # another key's
    with pytest.raises(SystemExit, match="no certificate came"):
        hostpki.take_cert("main", "")
    assert not (pki.own_dir("main") / pki.OWN_CERT).exists()


def test_a_renewal_the_signer_refuses_leaves_the_files_as_they_are(signer, monkeypatch, tmp_path):
    import datetime as dt
    from gs_api import hostpki
    from gs_api.routers import pki
    hostpki.take_cert("main", host_cert("gs", "fleet-gs", hostpki.csr("main")))
    first = pki.gs_client_identity()
    serial = signer.get("/api/pki/issued", headers=KEY).json()["issued"][-1]["serial"]
    (tmp_path / "security-vault/main/register/struck").write_text(serial + "\n")    # the owner struck it
    monkeypatch.setattr(pki, "RENEW_BELOW", dt.timedelta(days=100))
    assert pki.gs_client_identity() == first


# ── at the host: what no request can ask (vaultctl) ────────────────────────────────────────────────

def test_the_host_makes_the_web_doors_certificate(signer, tmp_path):
    """Role gs, the door's own name, the names and addresses it answers by, and a server's certificate only:
    the door's key opens nothing as a caller."""
    from cryptography import x509
    from cryptography.x509.oid import ExtendedKeyUsageOID
    d = web_cert(["gs.example.test"], ["192.0.2.10"])
    assert d == tmp_path / "web-tls" / "main" and sorted(p.name for p in d.iterdir()) == ["ca.crt", "web.crt", "web.key"]
    assert (d / "web.key").stat().st_mode & 0o777 == 0o600
    crt = x509.load_pem_x509_certificate((d / "web.crt").read_bytes())
    crt.verify_directly_issued_by(x509.load_pem_x509_certificate((d / "ca.crt").read_bytes()))
    cn, role, dns = _role_of((d / "web.crt").read_text())
    assert (cn, role) == ("gs-web", "gs") and {"gs-web", "gs.fleet.theia", "gs.example.test"} <= set(dns)
    san = crt.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert [str(a) for a in san.get_values_for_type(x509.IPAddress)] == ["127.0.0.1", "192.0.2.10"]
    assert list(crt.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [ExtendedKeyUsageOID.SERVER_AUTH]
    # a unit's and a person's certificate are a caller's too, as before
    unit = x509.load_pem_x509_certificate(_sign(signer, "unit-0001", "rig").json()["cert_pem"].encode())
    assert ExtendedKeyUsageOID.CLIENT_AUTH in unit.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value


@pytest.mark.parametrize("bad", [(["not a name"], []), ([], ["not-an-address"])])
def test_the_host_command_refuses_a_bad_name_or_address(signer, bad):
    with pytest.raises(Refused):
        web_cert(*bad)


def test_the_host_signs_the_host_roles_and_nothing_else(signer, monkeypatch, capsys):
    import io
    from gs_vault import vaultctl
    for role in ("gs", "station"):
        monkeypatch.setattr("sys.stdin", io.StringIO(_csr("station-01")))
        assert vaultctl.main(["cert", "main", "station-01", "--role", role]) == 0
        assert _role_of(capsys.readouterr().out)[:2] == ("station-01", role)
    for role in ("rig", "operator"):                     # a unit and a person ask by a request
        with pytest.raises(SystemExit):
            vaultctl.main(["cert", "main", "unit-0001", "--role", role])
        with pytest.raises(Refused):
            host_cert(role, "unit-0001", _csr("unit-0001"))
    with pytest.raises(Refused):                         # the signer's own checks hold at the host too
        host_cert("station", "station-01", _csr("another-name"))


# ── by the page nothing is signed on the API's word ──────────────────────────────────────────────

def _by_the_page(caller: str) -> dict:
    """The headers gs-web sets on a call it lets through (web/nginx.conf.template)."""
    return {**KEY, "X-GS-Door": "page", "X-GS-Fleet": "main", "X-GS-Caller": caller, "X-GS-Role": "operator"}


@pytest.mark.parametrize("device_id, role", [("alice", "operator"),      # their own (step 1 gave this one)
                                             ("bob", "operator"),        # another person
                                             ("unit-0001", "rig"),       # a board
                                             ("alice", "rig"),           # their own name as a board
                                             ("alice", "gs"), ("fleet-gs", "operator")])
def test_by_the_page_a_person_gets_nothing_signed(signer, device_id, role):
    before = signer.get("/api/pki/issued", headers=KEY).json()["count"]
    r = _sign(signer, device_id, role, headers=_by_the_page("alice"))     # (with a station's good run for that name)
    assert r.status_code in (403, 422) and "cert_pem" not in r.json(), r.text
    r = _sign(signer, device_id, None, headers=_by_the_page("station-01"))   # the station's name, a person's role
    assert r.status_code in (403, 422) and "cert_pem" not in r.json(), r.text
    assert signer.get("/api/pki/issued", headers=KEY).json()["count"] == before


# ── a station that prepares a unit's pack itself asks by the page (the security model's P6; nuc test, 26 Dec) ──

def _as_station(name: str = "station-01", fleet: str = "main") -> dict:
    return {**_by_the_page(name), "X-GS-Fleet": fleet, "X-GS-Role": "station"}


def test_by_the_page_a_station_gets_a_units_certificate_for_its_own_run_and_the_unit_is_in_the_register(signer):
    from gs_vault import store
    unit = "aee049b8-5df5-4898-8886-f9b24a7ad210"                        # a prepared unit is named by its device id
    assert store.unit("main", unit) is None
    r = _sign(signer, unit, None, headers=_as_station())
    assert r.status_code == 200 and r.json()["case"] == "enrolment" and r.json()["station"] == "station-01", r.text
    cn, role, dns = _role_of(r.json()["cert_pem"])
    assert (cn, role) == (unit, "rig") and r.json()["not_after"].startswith("9999-12-31"), r.text
    entry = store.unit("main", unit)
    assert entry["state"] == "active" and entry["run"]["station"] == "station-01", entry
    # control: the same request at the host's door, as colony's play makes it, is what it was
    assert _sign(signer, "unit-0009", None).status_code == 200


@pytest.mark.parametrize("who", ["person", "operator-named-like-the-station", "rig", "no-role", "another-station"])
def test_by_the_page_only_the_station_that_signed_the_run_gets_a_units_certificate(signer, who):
    a_station("main", "station-02")                                       # (its certificate is counted as issued)
    before = signer.get("/api/pki/issued", headers=KEY).json()["count"]
    headers = {"person": _by_the_page("alice"),
               "operator-named-like-the-station": _by_the_page("station-01"),
               "rig": {**_by_the_page("unit-0001"), "X-GS-Role": "rig"},
               "no-role": {k: v for k, v in _as_station().items() if k != "X-GS-Role"},
               "another-station": _as_station("station-02")}[who]         # its certificate opened the door; station-01 signed
    r = _sign(signer, "unit-0003", None, headers=headers)
    assert r.status_code == 403 and "cert_pem" not in r.json(), r.text
    assert signer.get("/api/pki/issued", headers=KEY).json()["count"] == before
    # control: the station that signed the run, with its own certificate
    assert _sign(signer, "unit-0003", None, headers=_as_station()).status_code == 200


def test_by_the_page_a_station_of_another_fleet_gets_nothing(signer, tmp_path, monkeypatch):
    a_vault(tmp_path, monkeypatch, fleets=("main", "second"))
    theirs = a_station("second", "station-01")                            # the same name, the other fleet's CA
    before = signer.get("/api/pki/issued", headers=KEY).json()["count"]
    # their run for a unit of main, by main's block; their run by their own block for main's name; main's run by their block
    for run, fleet in ((run_word(["unit-0004"], "main", station=theirs), "main"),
                       (run_word(["unit-0004"], "second", station=theirs), "main"),
                       (run_word(["unit-0004"], "main"), "second")):
        r = _sign(signer, "unit-0004", None, headers=_as_station(fleet=fleet), run=run)
        assert r.status_code in (403, 422) and "cert_pem" not in r.json(), (fleet, r.text)
    assert signer.get("/api/pki/issued", headers=KEY).json()["count"] == before
    assert _sign(signer, "unit-0004", None, headers=_as_station()).status_code == 200       # control


def test_by_the_page_one_run_gives_a_unit_one_key(signer):
    run = run_word(["unit-0005"])
    assert _sign(signer, "unit-0005", None, headers=_as_station(), run=run).status_code == 200
    r = _sign(signer, "unit-0005", None, headers=_as_station(), run=run)       # the same run, a new key
    assert r.status_code == 403 and "another key" in r.json()["detail"], r.text


@pytest.mark.parametrize("headers", [{"X-GS-Door": "page"},                          # the page's mark, no name
                                     {"X-GS-Door": "page", "X-GS-Caller": ""},
                                     {"X-GS-Door": "anything", "X-GS-Caller": "bob"}])  # any mark is the page's
def test_a_marked_call_without_the_callers_own_name_is_refused(signer, headers):
    assert _sign(signer, "alice", "operator", headers={**KEY, **headers}).status_code in (403, 422)
    assert _sign(signer, "unit-0001", "rig", headers={**KEY, **headers}).status_code == 403


def test_at_the_hosts_door_a_board_is_signed_and_no_person(signer):
    """No mark: the host's door, where colony's play asks. A board's certificate for a station's run; no person's."""
    assert _sign(signer, "bob", "operator").status_code == 422
    assert _sign(signer, "unit-0001", "rig").status_code == 200
    # a name alone, without the page's mark, narrows nothing and widens nothing
    assert _sign(signer, "unit-0002", "rig", headers={**KEY, "X-GS-Caller": "alice"}).status_code == 200


# ── no certificate that could stand in for a server of the ground station ────────────────────────────────

def test_a_persons_certificate_is_a_callers_only(signer, tmp_path):
    from cryptography import x509
    from cryptography.x509.oid import ExtendedKeyUsageOID
    crt = x509.load_pem_x509_certificate(person_cert(tmp_path, "alice")["cert_pem"].encode())
    assert list(crt.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [ExtendedKeyUsageOID.CLIENT_AUTH]
    board = x509.load_pem_x509_certificate(_sign(signer, "unit-0001", "rig").json()["cert_pem"].encode())
    assert set(board.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == {
        ExtendedKeyUsageOID.CLIENT_AUTH, ExtendedKeyUsageOID.SERVER_AUTH}        # com serves and calls


@pytest.mark.parametrize("name", ["gs-web", "GS-Web", "localhost", "LocalHost", "x.localhost", "docker.mender.io",
                                  "updates.example.test", "also.example.test"])
def test_the_names_of_the_stations_servers_are_given_to_nobody(signer, monkeypatch, name, tmp_path):
    monkeypatch.setenv("MENDER_SERVER", "https://updates.example.test:443")
    monkeypatch.setenv("GS_RESERVED_NAMES", "also.example.test, more.example.test")
    r = _sign(signer, name, "rig")
    assert r.status_code == 403, r.text
    with pytest.raises(Refused):                                          # and it is no person's name either
        person_cert(tmp_path, name)
    assert _given(signer) == []


def test_what_the_page_answers_by_is_given_to_nobody(signer, tmp_path):
    """Every name and address given to web-cert is reserved from then on, for a board and for a person."""
    assert _sign(signer, "gs.example.test", "rig").status_code == 200     # before the page has it: an ordinary name
    assert person_cert(tmp_path, "pages.example.test")["role"] == "operator"
    web_cert(["gs.example.test", "pages.example.test"], ["192.0.2.10", "127.0.0.1"])
    for name in ("gs.example.test", "GS.Example.Test", "192.0.2.10", "127.0.0.1"):
        assert _sign(signer, name, "rig").status_code == 403, name
        with pytest.raises(Refused):
            person_cert(tmp_path, name)
    with pytest.raises(Refused, match="name of the fleet's own"):          # listed before the page took the name
        person_cert(tmp_path, "pages.example.test")
    assert _sign(signer, "other.example.test", "rig").status_code == 200


@pytest.mark.parametrize("role", ["rig"])
@pytest.mark.parametrize("name", ["fleet-gs.", "fleet.theia.", "gs-web.", "localhost.", "unit-0001.", "a..b"])
def test_a_name_with_a_dot_at_the_end_or_an_empty_label_is_refused(signer, role, name):
    r = _sign(signer, name, role)
    assert r.status_code in (403, 422), r.text
    assert _given(signer) == []


def test_the_host_command_gives_a_servers_name_to_nobody_either(signer):
    web_cert(["gs.example.test"], [])
    for role, name in (("station", "gs-web"), ("gs", "gs-web"), ("station", "localhost"), ("station", "gs.example.test"),
                       ("station", "fleet-gs"), ("station", "station-01.")):
        with pytest.raises(Refused):
            host_cert(role, name, _csr(name.rstrip(".")))
    assert "BEGIN CERTIFICATE" in host_cert("gs", "fleet-gs", _csr("fleet-gs"))   # its own name, its own role
    with pytest.raises(Refused):
        web_cert(["gs.example.test."], [])


def _handshake(tmp_path, signer, name: str, role: str) -> None:
    """Serve TLS on loopback with the certificate the signer gives `name` for `role`; a client that trusts the
    fleet CA connects and checks the name. Raises what the client raises."""
    import socket
    import ssl
    import threading
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])).sign(key, hashes.SHA256()))
    d = tmp_path / f"{role}-{name}"
    d.mkdir()
    if role == "rig":
        r = signer.post("/api/pki/board-certificate", headers=KEY, json={
            "device_id": name, "run": run_word([name]), "csr_pem": csr.public_bytes(serialization.Encoding.PEM).decode()}).json()
        (d / "key").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()))
    else:                                    # a person's: by their signed request
        r = person_cert(tmp_path, name, role)
        (d / "key").write_text(r["key_pem"])
    (d / "crt").write_text(r["cert_pem"])
    (d / "ca").write_text(r["ca_pem"])
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(d / "crt", d / "key")
    lsock = socket.socket()
    lsock.bind(("127.0.0.1", 0))
    lsock.listen(1)

    def serve():
        try:
            conn, _ = lsock.accept()
            with server.wrap_socket(conn, server_side=True) as s:
                s.recv(1)
        except (ssl.SSLError, OSError):
            pass

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        client = ssl.create_default_context(cafile=str(d / "ca"))
        client.verify_flags |= ssl.VERIFY_X509_STRICT       # as Python checks by itself from 3.13 on
        with socket.create_connection(lsock.getsockname(), timeout=10) as raw:
            with client.wrap_socket(raw, server_hostname=name) as s:
                s.sendall(b"x")
    finally:
        t.join(timeout=10)
        lsock.close()


def test_a_persons_certificate_cannot_serve(signer, tmp_path):
    """Whoever holds an operator's certificate cannot stand in for a server: a client that checks the fleet CA
    and the name refuses it. A board's certificate serves (com does), which shows the check sees the difference."""
    import ssl
    with pytest.raises(ssl.SSLCertVerificationError):
        _handshake(tmp_path, signer, "alice", "operator")
    _handshake(tmp_path, signer, "unit-0001", "rig")


# ── a client that checks strictly (Python from 3.13 on) accepts the fleet's certificates ──────────────────

def _key_ids(pem: str):
    from cryptography import x509
    crt = x509.load_pem_x509_certificate(pem.encode())
    ski = crt.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value.digest
    aki = crt.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value.key_identifier
    return ski, aki


def test_every_certificate_names_its_key_and_the_key_that_signed_it(signer, tmp_path):
    ca_ski, ca_aki = _key_ids(signer.get("/api/pki/ca", headers=KEY).json()["ca_pem"])
    assert ca_ski == ca_aki
    pems = [_sign(signer, "unit-0001", "rig").json()["cert_pem"], person_cert(tmp_path, "alice")["cert_pem"],
            (web_cert([], ["127.0.0.1"]) / "web.crt").read_text(),
            host_cert("station", "station-01", _csr("station-01"))]
    for pem in pems:
        ski, aki = _key_ids(pem)
        assert aki == ca_ski and ski != ca_ski
