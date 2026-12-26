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
