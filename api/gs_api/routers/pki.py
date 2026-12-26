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

from .. import fleetbind, stationrun, vault_client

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


class BoardRequest(BaseModel):
    model_config = {"extra": "forbid"}
    device_id: str
    csr_pem: str            # the board's request, made on the board; its key never leaves it
    run: str = ""           # the station's signed run, as it travels (gs_api/stationrun.py)


@router.get("/ca")
def ca(fleet: str = "") -> dict:
    return vault_client.ask("GET", "/v1/ca", fleet=fleet)


class ReleaseRequest(BaseModel):
    model_config = {"extra": "forbid"}
    text: str               # what the person signed, exactly
    signature: str          # their SSH signature over it (ssh-keygen -Y sign)
    manifest: str           # the update's manifest, base64
    header: str             # its header.tar.gz, base64 (the name a board installs is there)
    version: str            # its version file, base64 (with the manifest and the header: what the update tool signs)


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


@router.post("/board-certificate")
def board_certificate(req: BoardRequest, x_gs_door: str = Header(default="")) -> dict:
    """A board's certificate, for a unit named in a STATION's signed run: colony's play sends the board's
    request here with the run it was started with. The API carries it to the signer and adds nothing: not
    the key that opened this door, not the door, not the caller's name. The signer checks the station's
    certificate, its signature, the hour and the units (vault: signer.board_certificate).

    The route /api/pki/sign, which signed for who held the API key, is gone: since step 2 that key obtains
    no signature anywhere. A person's certificate is asked at the page's open place with their listed SSH
    key (tools/operator-cert.sh).

    By the page only for a STATION, with its own certificate: a station that prepares a unit's pack itself (the
    security model's P6; ivxemu.unit) asks here with a run it signed, as colony's play does at the host's door.
    The certificate that opened the door must be the one that signed the run, and of the block's fleet. While
    its hour lasts a run is as good as the station's word, so this place is not opened to whoever holds a
    person's certificate: a person by the page is refused here, whatever run they carry."""
    run, fleet = _stations_run(req.run, x_gs_door, "a board's certificate")
    return vault_client.ask("POST", "/v1/board-certificate", {**run, "device_id": req.device_id, "csr_pem": req.csr_pem},
                            in_fleet=fleet)


def _stations_run(word: str, x_gs_door: str, what: str) -> tuple[dict, str | None]:
    """The run as it travels, unpacked, and the fleet of the page's block (None at the host's door). By the page
    only a STATION with its own certificate: the one that signed the run, of the block's fleet (the signer
    compares the fleet)."""
    run = stationrun.unpack(word)
    c = fleetbind.CALLER.get()
    if x_gs_door or c is not None:
        if c is None or c.role != "station":
            raise HTTPException(status_code=403, detail=f"by the page {what} is asked by a station with its own "
                                "certificate, never with a person's")
        if _subject_cn(run["cert_pem"]) != c.name:
            raise HTTPException(status_code=403, detail="this run was signed by another station than the one "
                                "whose certificate opened the door")
    return run, c.fleet if c else None


class UpdateKeyRequest(BaseModel):
    model_config = {"extra": "forbid"}
    device_id: str
    pubkey_pem: str         # the unit's update key, its public half, as the station read it from the unit
    run: str = ""           # the station's signed run that names the unit (gs_api/stationrun.py)


@router.post("/update-key")
def update_key(req: UpdateKeyRequest, x_gs_door: str = Header(default="")) -> dict:
    """A unit's update key (its key at the update server), entered into its register entry for a station's run
    that names it (vault: signer.update_key): the station read it from the unit, over the shell or at the
    unit's first start. Only with this key is the unit preauthorized or accepted at the update server
    (fleetbind.update_key_is). Entered once: another key for a known unit comes only with its renewal.
    At the host's door (colony's play, the station itself), or by the page for a station with its own
    certificate, as a board's certificate is."""
    run, fleet = _stations_run(req.run, x_gs_door, "a unit's update key")
    return vault_client.ask("POST", "/v1/update-key", {**run, "device_id": req.device_id, "pubkey_pem": req.pubkey_pem},
                            in_fleet=fleet)


def _subject_cn(cert_pem: str) -> str:
    """The common name of a certificate the run carries; "" when it has none (the signer refuses such a run)."""
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    try:
        cns = x509.load_pem_x509_certificate(cert_pem.encode()).subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    except ValueError:
        return ""
    return str(cns[0].value) if len(cns) == 1 else ""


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
