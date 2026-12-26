"""A vault in a temporary folder for each test; every key and certificate is made in the test."""
from __future__ import annotations

import base64
import json
import secrets
import sys
import time
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PEM = serialization.Encoding.PEM


@pytest.fixture(autouse=True)
def vault(tmp_path, monkeypatch):
    v = tmp_path / "security-vault"
    v.mkdir(mode=0o700)
    monkeypatch.setenv("GS_VAULT_DIR", str(v))
    monkeypatch.setenv("GS_WEB_TLS_DIR", str(tmp_path / "web-tls"))
    monkeypatch.delenv("GS_API_KEY", raising=False)   # the signer asks for no key and has none
    for var in ("MENDER_SERVER", "MENDER_SERVER_HOST", "GS_RESERVED_NAMES", "GS_PKI_DAYS", "GS_PKI_OPERATOR_DAYS"):
        monkeypatch.delenv(var, raising=False)
    return v


def new_key():
    return ec.generate_private_key(ec.SECP256R1())


def csr_for(name: str, key=None) -> tuple[object, str]:
    key = key or new_key()
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])).sign(key, hashes.SHA256()))
    return key, csr.public_bytes(PEM).decode()


def signed(key, purpose: str, fleet: str, **fields) -> tuple[bytes, str]:
    """A text as a caller makes it, and its signature (base64) by `key`."""
    body = {"purpose": purpose, "fleet": fleet, "time": int(time.time()), "nonce": secrets.token_urlsafe(18)}
    body.update(fields)
    text = json.dumps(body).encode()
    return text, base64.b64encode(key.sign(text, ec.ECDSA(hashes.SHA256()))).decode()


def a_station(fleet: str, name: str = "station-1") -> tuple[object, str]:
    """A station as the fleet owner makes one at the host: its key (made here, as on the station) and its
    certificate. The same name again gives the same station a new key and certificate."""
    from gs_vault import signer
    key, csr = csr_for(name)
    return key, signer.host_cert(fleet, name, "station", csr)["cert_pem"]


def a_run(fleet: str, station, units, worker: str = "wim", **over) -> dict:
    """A station's run for these units: the text, its signature, the station's certificate."""
    key, cert_pem = station
    text, sig = signed(key, "provision-run", fleet, units=list(units), worker=worker, **over)
    return {"text": text, "signature_b64": sig, "cert_pem": cert_pem}


_stations: dict = {}
_times: dict = {}


def board(fleet: str, unit: str, key=None, run: dict | None = None) -> tuple[object, dict]:
    """A board's key and its certificate, by a station's run for that one unit (the station of the fleet is
    made once for a test's vault)."""
    import os
    from gs_vault import signer
    if run is None:
        k = (os.environ["GS_VAULT_DIR"], fleet)
        if k not in _stations:
            _stations[k] = a_station(fleet, "station-of-the-test")
        # a run for a unit must be newer than the one used for it before: a second apart, as a station's are
        t = _times[(*k, unit)] = max(int(time.time()), _times.get((*k, unit), 0) + 1)
        run = a_run(fleet, _stations[k], [unit], time=t)
    key, csr = csr_for(unit, key)
    return key, signer.board_certificate(fleet, unit=unit, csr_pem=csr, **run)


def ssh_key(folder: Path, name: str = "key", kind: str = "ed25519") -> tuple[Path, str]:
    """A person's SSH key made for this test: the private file and the public line."""
    import subprocess
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / name
    bits = {"rsa": ["-b", "3072"], "rsa2048": ["-b", "2048"], "ecdsa": ["-b", "256"]}.get(kind, [])
    subprocess.run(["ssh-keygen", "-q", "-t", {"rsa2048": "rsa"}.get(kind, kind), *bits, "-N", "", "-C", "someone@a-machine",
                    "-f", str(f)], check=True, capture_output=True)
    return f, f.with_suffix(".pub").read_text()


def ssh_sign(keyfile: Path, purpose: str, text: bytes) -> str:
    """What `ssh-keygen -Y sign -n theia-vault-<purpose>` writes for this text."""
    import subprocess
    r = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(keyfile), "-n", f"theia-vault-{purpose}"], input=text,
                       capture_output=True, check=True)
    return r.stdout.decode()


def person_request(keyfile: Path, fleet: str, name: str, *, purpose: str = "person-certificate", key=None,
                   **fields) -> tuple[bytes, str, object]:
    """A person's signed request for their certificate: the text, the SSH signature, the new certificate's key."""
    key, csr = csr_for(name, key)
    body = {"purpose": purpose, "fleet": fleet, "time": int(time.time()), "nonce": secrets.token_urlsafe(18),
            "name": name, "csr_pem": csr, **fields}
    text = json.dumps({k: v for k, v in body.items() if v is not None}).encode()
    return text, ssh_sign(keyfile, purpose, text), key


def old_station(folder: Path, ca_name: str = "perotheia fleet CA", release: bool = True) -> dict:
    """The files of a station from before the vault: a CA and a release key at their old places."""
    import datetime as dt
    from gs_vault import certs
    ca_dir, rel_dir = folder / "fleet-ca", folder / "swp-signing"
    ca_dir.mkdir(parents=True), rel_dir.mkdir(parents=True)
    key = new_key()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, ca_name),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, "perotheia fleet")])
    now = dt.datetime.now(dt.timezone.utc)
    crt = certs.ca_certificate(key, name, now - dt.timedelta(days=30), now + dt.timedelta(days=3000))
    priv = lambda k: k.private_bytes(PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())  # noqa: E731
    (ca_dir / "ca.key").write_bytes(priv(key))
    (ca_dir / "ca.crt").write_bytes(crt.public_bytes(PEM))
    rel = new_key()
    if release:
        (rel_dir / "artifact-signing-key.pem").write_bytes(priv(rel))
        (rel_dir / "artifact-verify-key.pem").write_bytes(
            rel.public_key().public_bytes(PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    return {"ca_dir": ca_dir, "rel_dir": rel_dir if release else None, "ca_key": key, "ca_crt": crt}


def cert_from(ca_key, ca_crt, name: str, role: str, days: int = 30) -> str:
    """A certificate as the signer from before gave it (step 1's form), signed by a station's old CA."""
    import datetime as dt
    key = new_key()
    now = dt.datetime.now(dt.timezone.utc)
    c = (x509.CertificateBuilder()
         .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name),
                                  x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, role)]))
         .issuer_name(ca_crt.subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=days))
         .add_extension(x509.SubjectAlternativeName([x509.UniformResourceIdentifier(f"theia:{role}:{name}")]),
                        critical=False)
         .sign(ca_key, hashes.SHA256()))
    return c.public_bytes(PEM).decode()


# ---- the update tool, and updates whose parts are the manifest's own --------------------------------------

from update_tool import _update_tool  # noqa: E402

UPDATE_TOOL = _update_tool()


@pytest.fixture(autouse=True)
def update_tool(monkeypatch):
    monkeypatch.setenv("GS_MENDER_ARTIFACT", UPDATE_TOOL)
    return UPDATE_TOOL


VERSION = b'{"format":"mender","version":3}'
_PARTS: dict[bytes, tuple[bytes, bytes]] = {}


def header_of(name: str) -> bytes:
    """An update's header.tar.gz whose header-info names it `name`, as the update tool writes it."""
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for n, data in (("header-info", json.dumps({"payloads": [{"type": "theia-swp"}], "artifact_provides": {
                "artifact_name": name}, "artifact_depends": {"device_type": ["t"]}}).encode()),
                        ("headers/0000/type-info", b'{"type":"theia-swp"}')):
            info = tarfile.TarInfo(n)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def an_update(name: str = "app-1.2.3-arm64", header_name: str | None = None) -> tuple[bytes, bytes, bytes]:
    """(manifest, header, version) of an update called `name`, whose header and version are the manifest's own
    lines; the header may say another name. The payload's lines are made up: the signer never sees a payload."""
    import hashlib
    header = header_of(header_name or name)
    lines = [f"{hashlib.sha256(secrets.token_bytes(8)).hexdigest()}  data/0000/{name}.tar.gz",
             f"{hashlib.sha256(secrets.token_bytes(8)).hexdigest()}  data/0000/version.txt",
             f"{hashlib.sha256(header).hexdigest()}  header.tar.gz",
             f"{hashlib.sha256(VERSION).hexdigest()}  version"]
    manifest = ("\n".join(lines) + "\n").encode()
    _PARTS[manifest] = (header, VERSION)
    return manifest, header, VERSION


def parts(manifest: bytes) -> tuple[bytes, bytes]:
    """The header and version an_update made for this manifest (none for a manifest made otherwise)."""
    return _PARTS.get(manifest, (b"", b""))
