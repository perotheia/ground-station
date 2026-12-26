"""The security vault for the API's tests: a vault in a temporary folder with its fleets, and the signer's own
application in place of the ground station's network. What the fleet owner does at the host (vaultctl) the
helpers below do by calling the signer's functions."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO / "vault") not in sys.path:
    sys.path.insert(0, str(REPO / "vault"))


def a_vault(tmp: Path, monkeypatch, fleets: tuple[str, ...] = ("main",)) -> Path:
    from fastapi.testclient import TestClient
    from gs_api import vault_client
    from gs_vault import signer, store
    from gs_vault.app import app
    v = tmp / "security-vault"
    v.mkdir(mode=0o700, exist_ok=True)
    monkeypatch.setenv("GS_VAULT_DIR", str(v))
    monkeypatch.setenv("GS_WEB_TLS_DIR", str(tmp / "web-tls"))
    monkeypatch.setenv("GS_OWN_DIR", str(tmp / "gs-own"))
    for f in fleets:
        if f not in store.fleets():
            signer.fleet_new(f)
    http = TestClient(app)

    def transport(method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
        r = http.request(method, path, json=body, headers=headers)
        return r.status_code, (r.json() if r.content else {})
    monkeypatch.setattr(vault_client, "transport", transport)
    return v


def web_cert(names: list[str], ips: list[str], fleet: str = "main") -> Path:
    """vaultctl web-cert: the page's key and certificate, in <GS_WEB_TLS_DIR>/<fleet>."""
    import os
    from gs_vault import signer
    return signer.web_cert(fleet, names, ips, Path(os.environ["GS_WEB_TLS_DIR"]))


def host_cert(role: str, name: str, csr_pem: str, fleet: str = "main") -> str:
    """vaultctl cert: the ground station's own or a station's certificate."""
    from gs_vault import signer
    return signer.host_cert(fleet, name, role, csr_pem)["cert_pem"]


def any_cert(name: str, role: str, csr_pem: str, fleet: str = "main", days: int = 30) -> dict:
    """A certificate of any role straight from the fleet's CA, for a test that needs a caller of that role."""
    from gs_vault import certs
    return certs.issue(fleet, name, role, csr_pem, days=days)


# ---- people (step 2, lines 6 to 9): SSH keys made in the test, requests signed as a person's tool signs ----

def ssh_key(folder: Path, name: str = "id_ed25519") -> tuple[Path, str]:
    """A person's SSH key for this test: the private file (0600) and the public line."""
    import subprocess
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    f = folder / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(f)], check=True, capture_output=True)
    return f, (folder / (name + ".pub")).read_text()


def list_person(fleet: str, name: str, public_key: str, roles=("operator",)) -> dict:
    """vaultctl person-add: the fleet owner's deed at the host."""
    from gs_vault import signer
    return signer.person_add(fleet, name, list(roles), public_key)


def person_request(keyfile: Path, fleet: str, name: str, csr_pem: str, **fields) -> dict:
    """The body a person's tool posts to the page's open place: the signed text and its SSH signature."""
    import json
    import secrets
    import subprocess
    import time
    body = {"purpose": "person-certificate", "fleet": fleet, "time": int(time.time()), "nonce": secrets.token_urlsafe(18),
            "name": name, "csr_pem": csr_pem, **fields}
    text = json.dumps(body)
    sig = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(keyfile), "-n", "theia-vault-person-certificate"],
                         input=text.encode(), capture_output=True, check=True).stdout.decode()
    return {"text": text, "signature": sig}


def person_cert(tmp: Path, name: str, role: str = "operator", fleet: str = "main", roles=None) -> dict:
    """The whole way of a person, at the signer: listed by the fleet owner with a new SSH key, then their own
    certificate for a request signed with it. Returns the signer's answer plus `key_pem`, the certificate's key."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    from gs_vault import people, signer
    ssh = tmp / f"ssh-{fleet}-{name}"
    if people.get(fleet, name) is None:
        keyfile, pub = ssh_key(ssh)
        list_person(fleet, name, pub, roles or (role,))
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])).sign(key, hashes.SHA256()))
    body = person_request(ssh / "id_ed25519", fleet, name, csr.public_bytes(serialization.Encoding.PEM).decode(), role=role)
    out = signer.person_certificate(fleet, body["text"].encode(), body["signature"])
    return {**out, "key_pem": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                serialization.NoEncryption()).decode()}
