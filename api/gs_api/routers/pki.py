"""The API's part of the fleet PKI: it carries, it does not sign.

Since step 2 the fleet CA lives in the security vault and one program opens it, the signer (gs-vault, the
folder vault/). These routes hand a caller's request on and give the signer's answer back. The API holds no
key of a fleet. What it holds is its OWN client key towards a board's com (role gs), in a folder of its own.
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import os
import secrets
import time
from pathlib import Path

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from .. import vault_client

log = logging.getLogger("uvicorn.error")
router = APIRouter(prefix="/api/pki", tags=["pki"])

GS_NAME = "fleet-gs"                  # the ground station's own name in its certificate
FLEET_DNS = "fleet.theia"
OWN_KEY, OWN_CERT, OWN_CA = "gs-client.key", "gs-client.crt", "ca.crt"
RENEW_BELOW = dt.timedelta(days=15)
OWN_CERT_HELP = ("the ground station has no certificate of its own for the fleet {fleet!r} yet. The fleet owner "
                 "makes the first one at the host:\n  docker compose exec -T gs-api python -m gs_api.hostpki csr "
                 "{fleet} | docker compose exec -T gs-vault vaultctl cert {fleet} fleet-gs --role gs | "
                 "docker compose exec -T gs-api python -m gs_api.hostpki take-cert {fleet}")


class SignRequest(BaseModel):
    model_config = {"extra": "forbid"}
    device_id: str
    csr_pem: str
    role: str = "rig"


@router.get("/ca")
def ca(fleet: str = "") -> dict:
    return vault_client.ask("GET", "/v1/ca", fleet=fleet)


class ReleaseRequest(BaseModel):
    model_config = {"extra": "forbid"}
    text: str               # what the person signed, exactly
    signature: str          # their SSH signature over it (ssh-keygen -Y sign)
    manifest: str           # the update's manifest, base64


@router.post("/release-signature")
def release_signature(req: ReleaseRequest, x_gs_fleet: str = Header(default="")) -> dict:
    """The fleet's release signature for an update (tools/release-sign.py). The API CARRIES this request and
    adds nothing to it: the signer gives the signature only when a person with the role release signed this
    manifest's checksum with their listed SSH key. The API key, the caller's certificate and the door it came
    by obtain nothing here."""
    return vault_client.ask("POST", "/v1/release-signature", req.model_dump(), in_fleet=x_gs_fleet)


@router.get("/release-key")
def release_key(fleet: str = "") -> dict:
    """The public half of a fleet's release key: what a board checks an update with."""
    return vault_client.ask("GET", "/v1/release-key", fleet=fleet)


@router.get("/issued")
def issued(fleet: str = "") -> dict:
    return vault_client.ask("GET", "/v1/issued", fleet=fleet)


@router.get("/fleets")
def fleets() -> dict:
    """The fleets of this station and their state: public things, with what the fleet owner has to do."""
    return vault_client.ask("GET", "/v1/fleets")


@router.post("/sign")
def sign(req: SignRequest, x_gs_door: str = Header(default=""), x_gs_caller: str = Header(default=""),
         x_gs_fleet: str = Header(default="")) -> dict:
    """A board's certificate at the host's door, asked of the signer with the page's marks as they came.

    STEP 1's RULE FOR A BOARD, UNTIL sec/G4a: the signer still takes the API's word here (signer.relay_sign);
    then a board is asked for by a station's signed run, and this route is gone. A PERSON's certificate is not
    given here any more, by no door and for no key: a person proves their listed SSH key at the page's open
    place (tools/operator-cert.sh, POST /vault/person-certificate), and the signer answers them itself."""
    return vault_client.ask("POST", "/v1/relay-sign", {
        "fleet": x_gs_fleet, "device_id": req.device_id, "csr_pem": req.csr_pem, "role": req.role,
        "door": x_gs_door, "caller": x_gs_caller}, with_key=True)


def own_dir(fleet: str) -> Path:
    """The folder of the API's own client key for one fleet. Not in the vault: it is a service's key, not a
    fleet's, and it opens what the role gs opens on that fleet's boards."""
    d = os.environ.get("GS_OWN_DIR", "")
    if not d:
        raise RuntimeError("no folder for the ground station's own client key (GS_OWN_DIR)")
    return Path(d) / fleet


def new_key_and_request() -> tuple[bytes, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, GS_NAME)])).sign(key, hashes.SHA256()))
    return (key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()),
            csr.public_bytes(serialization.Encoding.PEM).decode())


def write_key(path: Path, pem: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(pem)
    os.replace(tmp, path)


def _renew(fleet: str, d: Path) -> None:
    """Ask the signer for the own certificate again, with a request signed by the current one's key
    (purpose `renew`), for a NEW key. The files change only when the signer gave the certificate."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = serialization.load_pem_private_key((d / OWN_KEY).read_bytes(), password=None)
    new_key, csr = new_key_and_request()
    text = json.dumps({"purpose": "renew", "fleet": fleet, "time": int(time.time()),
                       "nonce": secrets.token_urlsafe(24), "csr_pem": csr})
    out = vault_client.ask("POST", "/v1/renew", {
        "fleet": fleet, "text": text, "cert_pem": (d / OWN_CERT).read_text(),
        "signature": base64.b64encode(key.sign(text.encode(), ec.ECDSA(hashes.SHA256()))).decode()})
    write_key(d / OWN_KEY, new_key)
    (d / OWN_CERT).write_text(out["cert_pem"])
    (d / OWN_CA).write_text(out["ca_pem"])


def gs_client_identity(fleet: str = "") -> tuple[bytes, bytes, bytes]:
    """(ca_pem, key_pem, cert_pem) of the ground station's OWN client certificate for a fleet (CN fleet-gs,
    role gs), which gs-api presents to a board's com. The first is made by the fleet owner at the host; with
    under 15 days left it is renewed here, by a request that the current key signs."""
    from cryptography import x509
    got = vault_client.ask("GET", "/v1/ca", fleet=fleet)
    fleet, d = got["fleet"], own_dir(got["fleet"])
    if not ((d / OWN_KEY).exists() and (d / OWN_CERT).exists()):
        raise RuntimeError(OWN_CERT_HELP.format(fleet=fleet))
    cert = x509.load_pem_x509_certificate((d / OWN_CERT).read_bytes())
    if cert.not_valid_after_utc - dt.datetime.now(dt.timezone.utc) < RENEW_BELOW:
        try:
            _renew(fleet, d)
        except HTTPException as e:       # refused or the signer is down: go on with the one we have, and say so
            log.warning("the ground station's own certificate for fleet %s was not renewed: %s", fleet, e.detail)
    return got["ca_pem"].encode(), (d / OWN_KEY).read_bytes(), (d / OWN_CERT).read_bytes()
