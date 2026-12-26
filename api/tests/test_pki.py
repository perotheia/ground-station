"""The signer gives each caller its own kind (security model, rule A3).

Over the network the route signs for the roles `rig` and `operator` only. The roles of the ground station's own
services and of stations (`gs`, `station`) are made at the host, and so is every certificate with a reserved
name. Certificates and keys are made in the test; nothing here is a real fleet's.
"""
from __future__ import annotations

import pytest

from conftest import KEY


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
    monkeypatch.setenv("GS_PKI_DIR", str(tmp_path / "fleet-ca"))
    from fastapi.testclient import TestClient
    from gs_api.app import create_app
    return TestClient(create_app())


def _sign(c, device_id: str, role: str | None, headers=KEY):
    body = {"device_id": device_id, "csr_pem": _csr(device_id)}
    if role is not None:
        body["role"] = role
    return c.post("/api/pki/sign", json=body, headers=headers)


@pytest.mark.parametrize("role", ["rig", "operator", None])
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
    assert r.status_code == 403, r.text
    assert "host" in r.json()["detail"]
    assert not any(row["role"] == role for row in signer.get("/api/pki/issued", headers=KEY).json()["issued"])


@pytest.mark.parametrize("role", ["rig", "operator"])
@pytest.mark.parametrize("name", ["fleet-gs\n", "gs-web\n", "unit-0001\n", "\nunit-0001", "unit\n-0001"])
def test_a_name_with_a_line_break_is_not_a_name(signer, name, role):
    """A pattern's `$` also matches before a line end: "fleet-gs" with a line break behind it walked past the
    reserved names and was signed. The whole text must be the name."""
    r = _sign(signer, name, role)
    assert r.status_code == 422, r.text
    assert not signer.get("/api/pki/issued", headers=KEY).json()["issued"]


@pytest.mark.parametrize("role", ["rig", "operator", "gs"])
@pytest.mark.parametrize("name", ["fleet-gs", "Fleet-GS", "gs.fleet.theia", "rig.fleet.theia", "fleet.theia",
                                  "x.gs.fleet.theia"])
def test_reserved_names_are_refused_with_any_role(signer, name, role):
    """`fleet-gs` is the name com's tables know the ground station by; `<role>.fleet.theia` is the name a client
    checks a server of that role by. Neither is a unit's or a person's name."""
    r = _sign(signer, name, role)
    assert r.status_code == 403, r.text
    assert not signer.get("/api/pki/issued", headers=KEY).json()["issued"]


def test_unknown_role_is_not_a_role(signer):
    assert _sign(signer, "unit-0001", "root").status_code == 422


def test_no_key_no_signature(signer):
    assert _sign(signer, "unit-0001", "rig", headers={}).status_code == 401


def test_the_ground_stations_own_certificate_is_still_made_and_renewed(signer, monkeypatch):
    """From inside (at the host) the role gs is made as before: first use, then renewal near its end."""
    from cryptography import x509
    from gs_api.routers import pki
    monkeypatch.setenv("GS_PKI_DAYS", "10")              # under 15 days left: it is near its end at once
    ca, key, short = pki.gs_client_identity()
    cn, role, _ = _role_of(short.decode())
    assert (cn, role) == ("fleet-gs", "gs") and b"PRIVATE KEY" in key
    x509.load_pem_x509_certificate(short).verify_directly_issued_by(x509.load_pem_x509_certificate(ca))

    monkeypatch.setenv("GS_PKI_DAYS", "90")
    crt = pki.gs_client_identity()[2]                    # renewed
    assert crt != short and _role_of(crt.decode())[:2] == ("fleet-gs", "gs")
    assert pki.gs_client_identity()[2] == crt            # fresh: the same one
    rows = signer.get("/api/pki/issued", headers=KEY).json()["issued"]
    assert [(r["device_id"], r["role"]) for r in rows] == [("fleet-gs", "gs")] * 2


# ── at the host: what no request can ask (gs_api.hostpki) ────────────────────────────────────────────────

def test_the_host_makes_the_web_doors_certificate(signer, tmp_path):
    """Role gs, the door's own name, the names and addresses it answers by, and a server's certificate only:
    the door's key opens nothing as a caller."""
    from cryptography import x509
    from cryptography.x509.oid import ExtendedKeyUsageOID
    from gs_api import hostpki
    d = hostpki.make_web_cert(["gs.example.test"], ["192.0.2.10"])
    assert d == tmp_path / "fleet-ca" / "web" and sorted(p.name for p in d.iterdir()) == ["ca.crt", "web.crt", "web.key"]
    assert (d / "web.key").stat().st_mode & 0o777 == 0o600
    crt = x509.load_pem_x509_certificate((d / "web.crt").read_bytes())
    crt.verify_directly_issued_by(x509.load_pem_x509_certificate((d / "ca.crt").read_bytes()))
    cn, role, dns = _role_of((d / "web.crt").read_text())
    assert (cn, role) == ("gs-web", "gs") and {"gs-web", "gs.fleet.theia", "gs.example.test"} <= set(dns)
    san = crt.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert [str(a) for a in san.get_values_for_type(x509.IPAddress)] == ["192.0.2.10"]
    assert list(crt.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [ExtendedKeyUsageOID.SERVER_AUTH]
    # a unit's and a person's certificate are a caller's too, as before
    unit = x509.load_pem_x509_certificate(_sign(signer, "unit-0001", "rig").json()["cert_pem"].encode())
    assert ExtendedKeyUsageOID.CLIENT_AUTH in unit.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value


@pytest.mark.parametrize("bad", [(["not a name"], []), ([], ["not-an-address"])])
def test_the_host_command_refuses_a_bad_name_or_address(signer, bad):
    from gs_api import hostpki
    with pytest.raises(SystemExit):
        hostpki.make_web_cert(*bad)


def test_the_host_signs_the_host_roles_and_nothing_else(signer, monkeypatch, capsys):
    import io
    from gs_api import hostpki
    for role in ("gs", "station"):
        monkeypatch.setattr("sys.stdin", io.StringIO(_csr("station-01")))
        assert hostpki.main(["sign", "--role", role, "--id", "station-01"]) == 0
        assert _role_of(capsys.readouterr().out)[:2] == ("station-01", role)
    for role in ("rig", "operator"):                     # a unit and a person ask the route
        with pytest.raises(SystemExit):
            hostpki.main(["sign", "--role", role, "--id", "unit-0001"])
        with pytest.raises(SystemExit):
            hostpki.sign_host_role(role, "unit-0001", _csr("unit-0001"))
    with pytest.raises(SystemExit):                      # the signer's own checks hold at the host too
        hostpki.sign_host_role("station", "station-01", _csr("another-name"))


# ── by the page a person gets only their own certificate again ───────────────────────────────────────────

def _by_the_page(caller: str) -> dict:
    """The headers gs-web sets on a call it lets through (web/nginx.conf.template)."""
    return {**KEY, "X-GS-Door": "page", "X-GS-Caller": caller}


def test_by_the_page_a_person_renews_their_own_certificate(signer):
    r = _sign(signer, "alice", "operator", headers=_by_the_page("alice"))
    assert r.status_code == 200 and _role_of(r.json()["cert_pem"])[:2] == ("alice", "operator")


@pytest.mark.parametrize("device_id, role", [("bob", "operator"),        # another person
                                             ("unit-0001", "rig"),       # a board
                                             ("alice", "rig"),           # their own name as a board
                                             ("alice", "gs"), ("fleet-gs", "operator")])
def test_by_the_page_nothing_else_is_signed(signer, device_id, role):
    before = signer.get("/api/pki/issued", headers=KEY).json()["count"]
    r = _sign(signer, device_id, role, headers=_by_the_page("alice"))
    assert r.status_code == 403, r.text
    assert signer.get("/api/pki/issued", headers=KEY).json()["count"] == before


@pytest.mark.parametrize("headers", [{"X-GS-Door": "page"},                          # the page's mark, no name
                                     {"X-GS-Door": "page", "X-GS-Caller": ""},
                                     {"X-GS-Door": "anything", "X-GS-Caller": "bob"}])  # any mark is the page's
def test_a_marked_call_without_the_callers_own_name_is_refused(signer, headers):
    assert _sign(signer, "alice", "operator", headers={**KEY, **headers}).status_code == 403


def test_at_the_hosts_door_a_new_person_and_a_board_are_signed(signer):
    """No mark: the host's door (the key). The first certificate of a person, and every board's."""
    assert _sign(signer, "bob", "operator").status_code == 200
    assert _sign(signer, "unit-0001", "rig").status_code == 200
    # a name alone, without the page's mark, narrows nothing and widens nothing
    assert _sign(signer, "unit-0002", "rig", headers={**KEY, "X-GS-Caller": "alice"}).status_code == 200


# ── no certificate that could stand in for a server of the ground station ────────────────────────────────

def test_a_persons_certificate_is_a_callers_only(signer):
    from cryptography import x509
    from cryptography.x509.oid import ExtendedKeyUsageOID
    crt = x509.load_pem_x509_certificate(_sign(signer, "alice", "operator").json()["cert_pem"].encode())
    assert list(crt.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [ExtendedKeyUsageOID.CLIENT_AUTH]
    board = x509.load_pem_x509_certificate(_sign(signer, "unit-0001", "rig").json()["cert_pem"].encode())
    assert set(board.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == {
        ExtendedKeyUsageOID.CLIENT_AUTH, ExtendedKeyUsageOID.SERVER_AUTH}        # com serves and calls


@pytest.mark.parametrize("role", ["rig", "operator"])
@pytest.mark.parametrize("name", ["gs-web", "GS-Web", "localhost", "LocalHost", "x.localhost", "docker.mender.io",
                                  "updates.example.test", "also.example.test"])
def test_the_names_of_the_stations_servers_are_given_to_nobody(signer, monkeypatch, role, name):
    monkeypatch.setenv("MENDER_SERVER", "https://updates.example.test:443")
    monkeypatch.setenv("GS_RESERVED_NAMES", "also.example.test, more.example.test")
    r = _sign(signer, name, role)
    assert r.status_code == 403, r.text
    assert signer.get("/api/pki/issued", headers=KEY).json()["count"] == 0


@pytest.mark.parametrize("role", ["rig", "operator"])
def test_what_the_page_answers_by_is_given_to_nobody(signer, role):
    """Every name and address given to web-cert is reserved from then on, for every role."""
    from gs_api import hostpki
    assert _sign(signer, "gs.example.test", role).status_code == 200      # before the page has it: an ordinary name
    hostpki.make_web_cert(["gs.example.test"], ["192.0.2.10", "127.0.0.1"])
    for name in ("gs.example.test", "GS.Example.Test", "192.0.2.10", "127.0.0.1"):
        assert _sign(signer, name, role).status_code == 403, name
    assert _sign(signer, "other.example.test", role).status_code == 200


@pytest.mark.parametrize("role", ["rig", "operator"])
@pytest.mark.parametrize("name", ["fleet-gs.", "fleet.theia.", "gs-web.", "localhost.", "unit-0001.", "a..b"])
def test_a_name_with_a_dot_at_the_end_or_an_empty_label_is_refused(signer, role, name):
    r = _sign(signer, name, role)
    assert r.status_code in (403, 422), r.text
    assert signer.get("/api/pki/issued", headers=KEY).json()["count"] == 0


def test_the_host_command_gives_a_servers_name_to_nobody_either(signer):
    from gs_api import hostpki
    hostpki.make_web_cert(["gs.example.test"], [])
    for role, name in (("station", "gs-web"), ("gs", "gs-web"), ("station", "localhost"), ("station", "gs.example.test"),
                       ("station", "fleet-gs"), ("station", "station-01.")):
        with pytest.raises(SystemExit):
            hostpki.sign_host_role(role, name, _csr(name.rstrip(".")))
    assert "BEGIN CERTIFICATE" in hostpki.sign_host_role("gs", "fleet-gs", _csr("fleet-gs"))   # its own name, its own role
    with pytest.raises(SystemExit):
        hostpki.make_web_cert(["gs.example.test."], [])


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
    r = signer.post("/api/pki/sign", headers=KEY, json={
        "device_id": name, "role": role, "csr_pem": csr.public_bytes(serialization.Encoding.PEM).decode()}).json()
    d = tmp_path / f"{role}-{name}"
    d.mkdir()
    (d / "key").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))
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


def test_every_certificate_names_its_key_and_the_key_that_signed_it(signer):
    from gs_api import hostpki
    ca_ski, ca_aki = _key_ids(signer.get("/api/pki/ca", headers=KEY).json()["ca_pem"])
    assert ca_ski == ca_aki
    pems = [_sign(signer, "unit-0001", "rig").json()["cert_pem"], _sign(signer, "alice", "operator").json()["cert_pem"],
            (hostpki.make_web_cert([], ["127.0.0.1"]) / "web.crt").read_text(),
            hostpki.sign_host_role("station", "station-01", _csr("station-01"))]
    for pem in pems:
        ski, aki = _key_ids(pem)
        assert aki == ca_ski and ski != ca_ski


def test_a_ca_from_before_is_written_anew_only_by_the_hosts_deed(tmp_path, monkeypatch, caplog):
    """A fleet whose CA certificate has no key identifier (made before this). The signer changes nothing of it
    by itself: it signs as before and says at its start what to do. The host's command replaces the
    certificate by one for the same key, name and dates and keeps the former file; what was signed before
    still verifies, and what is signed after verifies with the former file too."""
    import datetime as dt
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    from gs_api.routers import pki
    d = tmp_path / "fleet-ca"
    d.mkdir()
    monkeypatch.setenv("GS_PKI_DIR", str(d))
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "perotheia fleet CA"),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, "perotheia fleet")])
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    former = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
              .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=30))
              .not_valid_after(now + dt.timedelta(days=3000))
              .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
              .sign(key, hashes.SHA256()))
    (d / "ca.key").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                 serialization.NoEncryption()))
    (d / "ca.crt").write_bytes(former.public_bytes(serialization.Encoding.PEM))
    key_file_before = (d / "ca.key").read_bytes()
    old_leaf_key = ec.generate_private_key(ec.SECP256R1())
    old_leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "unit-old")]))
                .issuer_name(name).public_key(old_leaf_key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
                .sign(key, hashes.SHA256()))

    from gs_api import hostpki
    ca_file_before = (d / "ca.crt").read_bytes()
    # the signer signs with the CA as it is, and touches nothing of it
    pki.issue(pki.SignRequest(device_id="unit-0000", role="rig", csr_pem=_csr("unit-0000")))
    assert pki.ca_names_its_key() is False
    assert (d / "ca.crt").read_bytes() == ca_file_before and not (d / "ca.crt.before-key-id").exists()
    # at its start it says so, with the command
    import logging
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        pki.say_ca_state()
    assert "hostpki ca-key-id" in caplog.text and (d / "ca.crt").read_bytes() == ca_file_before
    # the fleet owner's deed at the host
    assert hostpki.main(["ca-key-id"]) == 0
    assert pki.ca_names_its_key() is True
    with pytest.raises(SystemExit, match="nothing to do"):      # once: a second time there is nothing to do
        hostpki.main(["ca-key-id"])

    new_leaf = x509.load_pem_x509_certificate(
        pki.issue(pki.SignRequest(device_id="unit-0001", role="rig", csr_pem=_csr("unit-0001")))["cert_pem"].encode())
    now_ca = x509.load_pem_x509_certificate((d / "ca.crt").read_bytes())
    assert now_ca.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
    assert now_ca.public_key().public_numbers() == former.public_key().public_numbers()      # the same key
    assert (now_ca.subject, now_ca.not_valid_before_utc, now_ca.not_valid_after_utc) == (
        former.subject, former.not_valid_before_utc, former.not_valid_after_utc)
    assert (d / "ca.crt.before-key-id").read_bytes() == former.public_bytes(serialization.Encoding.PEM)
    for ca in (former, now_ca):                      # both files verify what was signed before and after
        old_leaf.verify_directly_issued_by(ca)
        new_leaf.verify_directly_issued_by(ca)
    # the same, as a TLS library sees it (openssl's chain check), where openssl is there
    import shutil
    import subprocess
    if shutil.which("openssl"):
        (tmp_path / "former.crt").write_bytes(former.public_bytes(serialization.Encoding.PEM))
        (tmp_path / "new-leaf.crt").write_bytes(new_leaf.public_bytes(serialization.Encoding.PEM))
        (tmp_path / "old-leaf.crt").write_bytes(old_leaf.public_bytes(serialization.Encoding.PEM))

        def verify(ca: str, leaf: str, *flags: str) -> int:
            return subprocess.run(["openssl", "verify", *flags, "-CAfile", str(ca), str(tmp_path / leaf)],
                                  capture_output=True).returncode
        assert verify(tmp_path / "former.crt", "new-leaf.crt") == 0          # a board's old copy, a new certificate
        assert verify(d / "ca.crt", "old-leaf.crt") == 0                     # the new file, an old certificate
        assert verify(d / "ca.crt", "new-leaf.crt", "-x509_strict") == 0     # a strict client with the new file
        assert verify(tmp_path / "former.crt", "new-leaf.crt", "-x509_strict") != 0   # ...and why it needs the new file
    again = (d / "ca.crt").read_bytes()
    pki.issue(pki.SignRequest(device_id="unit-0002", role="rig", csr_pem=_csr("unit-0002")))
    assert (d / "ca.crt").read_bytes() == again       # once, not at every load
    assert (d / "ca.key").read_bytes() == key_file_before      # the CA's key is not touched


def _a_ca_from_before(d, *, issuer_key=None, issuer_cn=None, key_file_of=None):
    """Write ca.key and a ca.crt without key identifier into d. issuer_*: signed by another authority.
    key_file_of: ca.key holds this other key (the two files do not belong together)."""
    import datetime as dt
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    d.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "perotheia fleet CA")])
    issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer_cn)]) if issuer_cn else name
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    crt = (x509.CertificateBuilder().subject_name(name).issuer_name(issuer).public_key(key.public_key())
           .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
           .not_valid_after(now + dt.timedelta(days=300))
           .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
           .sign(issuer_key or key, hashes.SHA256()))
    (d / "ca.key").write_bytes((key_file_of or key).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (d / "ca.crt").write_bytes(crt.public_bytes(serialization.Encoding.PEM))


def _refused_and_untouched(d, monkeypatch, match: str) -> None:
    from gs_api import hostpki
    from gs_api.routers import pki
    monkeypatch.setenv("GS_PKI_DIR", str(d))
    before = {p.name: p.read_bytes() for p in d.iterdir()}
    with pytest.raises(ValueError, match=match):
        pki.rewrite_ca_certificate()
    with pytest.raises(SystemExit, match=match):
        hostpki.main(["ca-key-id"])
    assert {p.name: p.read_bytes() for p in d.iterdir()} == before          # nothing changed, nothing added


def test_a_ca_that_another_authority_signed_is_not_written_anew(tmp_path, monkeypatch):
    """It would become self-signed, and no copy of it on a board would match any more."""
    from cryptography.hazmat.primitives.asymmetric import ec
    _a_ca_from_before(tmp_path / "ca", issuer_key=ec.generate_private_key(ec.SECP256R1()), issuer_cn="a company's root")
    _refused_and_untouched(tmp_path / "ca", monkeypatch, "not self-signed")


def test_a_ca_whose_own_signature_does_not_verify_is_not_written_anew(tmp_path, monkeypatch):
    """Issuer and subject are the same name, but another key signed it."""
    from cryptography.hazmat.primitives.asymmetric import ec
    _a_ca_from_before(tmp_path / "ca", issuer_key=ec.generate_private_key(ec.SECP256R1()))
    _refused_and_untouched(tmp_path / "ca", monkeypatch, "not self-signed")


def test_a_certificate_that_is_not_the_key_files_is_not_written_anew(tmp_path, monkeypatch):
    """ca.crt and ca.key do not belong together: a certificate for the other key would match no board's copy."""
    from cryptography.hazmat.primitives.asymmetric import ec
    _a_ca_from_before(tmp_path / "ca", key_file_of=ec.generate_private_key(ec.SECP256R1()))
    _refused_and_untouched(tmp_path / "ca", monkeypatch, "not the certificate of ca.key")


def test_a_station_without_a_ca_or_with_a_new_one_is_told_nothing(signer, tmp_path, caplog):
    import logging
    from gs_api.routers import pki
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        assert pki.ca_names_its_key() is None                       # no CA yet, and asking makes none
        pki.say_ca_state()
        assert not (tmp_path / "fleet-ca" / "ca.crt").exists()
        _sign(signer, "unit-0001", "rig")                           # the first use makes it, conformant
        assert pki.ca_names_its_key() is True
        pki.say_ca_state()
    assert "ca-key-id" not in caplog.text
