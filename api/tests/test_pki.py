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
