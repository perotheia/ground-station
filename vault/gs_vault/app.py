"""The signer's routes, on the ground station's own network only (no published port).

No key and no token opens anything here. A route that gives a signature takes a request that proves itself
(signer.py); the others read public things: a fleet's CA certificate, its state, the certificates it gave.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import json
import logging
import re
from urllib.parse import unquote

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from . import certs, register, signer, store
from .store import Refused

log = logging.getLogger("uvicorn.error")


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    """At every start the signer says what the fleet owner has to do (keys in two places, a CA from before)."""
    try:
        for s in signer.fleets_state():
            for n in s["notices"]:
                log.warning("fleet %s: %s", s["fleet"], n)
    except Refused as e:
        log.warning("%s", e.reason)
    yield


app = FastAPI(title="gs-vault", docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)


@app.exception_handler(Refused)
async def _refused(_request: Request, e: Refused) -> JSONResponse:
    return JSONResponse(status_code=e.status, content={"detail": e.reason})


def _fleet(fleet: str) -> str:
    """The fleet a caller names; who names none means the station's first one."""
    if fleet:
        return fleet
    f = store.default_fleet()
    if f is None:
        raise Refused("no fleet is in the vault yet: the fleet owner makes one at the host "
                      "(vaultctl fleet-new, or move-in for a station from before)", 503)
    return f


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True, "fleets": len(store.fleets())}


@app.get("/v1/fleets")
def fleets() -> dict:
    return {"fleets": signer.fleets_state()}


@app.get("/v1/ca")
def ca(fleet: str = "") -> dict:
    f = _fleet(fleet)
    return {"fleet": f, "ca_pem": certs.public_ca(f).public_bytes(certs.PEM).decode()}


@app.get("/v1/units")
def units(fleet: str = "") -> dict:
    """The register: the units of one fleet, or of every fleet when none is named. Public things only (a
    key's checksum, never a key). The API asks here before every call for a board."""
    rows = register.units(store.good_fleet_name(fleet) if fleet else None)
    if fleet:
        store.fleet_dir(fleet)
    return {"units": rows, "count": len(rows), "fleets": store.fleets(), "default": store.default_fleet()}


@app.get("/v1/issued")
def issued(fleet: str = "") -> dict:
    rows = signer.issued(_fleet(fleet))
    return {"issued": rows, "count": len(rows)}


@app.get("/v1/check")
def check(roles: str = "", x_gs_fleet: str = Header(default=""), x_client_cert: str = Header(default="")) -> Response:
    """For the page, before every call it lets through (nginx auth_request): the caller's certificate, as nginx
    escapes it, the fleet of the server block, and the roles this place of the page is for. The answer's
    headers carry what the certificate proves. The answer is 204 or 403; 503 only when there is no vault or no
    fleet to ask, which the page shows as "the signer does not answer"."""
    try:
        if not x_client_cert:
            raise Refused("no certificate")
        who = signer.check(_fleet(x_gs_fleet), unquote(x_client_cert), tuple(r for r in roles.split(",") if r))
    except Refused as e:
        return JSONResponse(status_code=503 if e.status == 503 else 403, content={"detail": e.reason})
    return Response(status_code=204, headers={"X-GS-Fleet": who["fleet"], "X-GS-Caller": who["name"],
                                              "X-GS-Role": who["role"], "X-GS-Serial": who["serial"]})


class Signed(BaseModel):
    model_config = {"extra": "forbid"}
    fleet: str = ""
    text: str               # the signed text, exactly as it was signed
    signature: str          # base64
    cert_pem: str           # the certificate whose key signed it


@app.post("/v1/unit-followed")
def unit_followed(req: Signed) -> dict:
    """What the API did at the update server about a revoked unit; proved by the API's own certificate."""
    return signer.unit_followed(_fleet(req.fleet), req.text.encode(), req.signature, req.cert_pem)


@app.post("/v1/renew")
def renew(req: Signed) -> dict:
    return signer.renew(_fleet(req.fleet), req.text.encode("utf-8"), req.signature, req.cert_pem)


class PersonRequest(BaseModel):
    text: str = Field(max_length=signer.MAX_TEXT)            # the signed text, exactly as it was signed
    signature: str = Field(max_length=8192)                  # what ssh-keygen -Y sign wrote


@app.post("/v1/person-certificate")
def person_certificate(req: PersonRequest, x_gs_fleet: str = Header(default="")) -> dict:
    """The one thing the page's open place does. The fleet is the page block's (or the station's first); the
    signed text must be for that fleet. Nothing else of the request is believed: the listed key proves it."""
    return signer.person_certificate(_fleet(x_gs_fleet), req.text.encode(), req.signature)


class ReleaseRequest(PersonRequest):
    manifest: str = Field(max_length=90000)                  # the update's manifest, base64
    header: str = Field(max_length=90000)                    # its header.tar.gz, base64 (the name a board installs)
    version: str = Field(max_length=8192)                    # its version file, base64 (the skeleton's first part)


@app.post("/v1/release-signature")
def release_signature(req: ReleaseRequest, x_gs_fleet: str = Header(default="")) -> dict:
    """The fleet's release signature over an update's manifest, for a person with the role release who signed
    this manifest's checksum with their listed key. Whoever carries the request here adds nothing to it."""
    try:
        manifest = base64.b64decode(req.manifest, validate=True)
    except (binascii.Error, ValueError):
        raise Refused("manifest: not base64", 422) from None
    try:
        header = base64.b64decode(req.header, validate=True)
        version = base64.b64decode(req.version, validate=True)
    except (binascii.Error, ValueError):
        raise Refused("header, version: not base64", 422) from None
    return signer.release_signature(_fleet(x_gs_fleet), req.text.encode(), req.signature, manifest, header, version)


MAX_DEED = 8192                                              # it is ONE header of the request, and so long at most


@app.post("/v1/asset-deed")
def asset_deed(x_gs_fleet: str = Header(default=""), x_gs_deed: str = Header(default="")) -> Response:
    """For the page, before it lets a deed at the depot through (nginx auth_request, so before one byte of the upload is
    read): who signed it, if they may do it (signer.asset_deed). The deed is a header: base64 of {"text", "signature"}, as in
    the other requests of a listed key. Answers as /v1/check does, and says why not in a header that the page shows."""
    try:
        try:
            said = json.loads(base64.b64decode(x_gs_deed, validate=True)) if 0 < len(x_gs_deed) <= MAX_DEED else None
        except (binascii.Error, ValueError):
            said = None
        if not isinstance(said, dict) or not isinstance(said.get("text"), str) or not isinstance(said.get("signature"), str):
            raise Refused("X-GS-Deed: base64 of {text, signature}", 422)
        who = signer.asset_deed(_fleet(x_gs_fleet), said["text"].encode(), said["signature"])
    except Refused as e:
        return JSONResponse(status_code=503 if e.status == 503 else 403, content={"detail": e.reason},
                            headers={"X-GS-Why": re.sub(r"[^ !#-\[\]-~]", "'", e.reason)[:300]})     # it is put into JSON as it is
    return Response(status_code=204, headers={"X-GS-Fleet": who["fleet"], "X-GS-Caller": who["name"], "X-GS-Role": who["role"]})


class ArtifactCheckRequest(BaseModel):
    fleet: str = Field(max_length=64)
    artifact: str = Field(max_length=256)                    # the name the update server lists
    version: str = Field(max_length=8192)                    # the file's first parts, base64, as they are in it
    manifest: str = Field(max_length=90000)
    manifest_sig: str = Field(default="", max_length=8192)   # "": the file carries no signature
    header: str = Field(max_length=90000)


@app.post("/v1/artifact-check")
def artifact_check(req: ArtifactCheckRequest) -> dict:
    """Does this update file's head hold with the fleet's release key or its spare? The station asks before it
    creates a deployment for a fleet that is not of kind development. Public keys only; nothing is signed."""
    try:
        parts = [base64.b64decode(x, validate=True) for x in (req.version, req.manifest, req.manifest_sig, req.header)]
    except (binascii.Error, ValueError):
        raise Refused("version, manifest, manifest_sig, header: base64", 422) from None
    return signer.artifact_signed(_fleet(req.fleet), req.artifact, *parts)


@app.get("/v1/release-key")
def release_key(fleet: str = "") -> dict:
    return signer.release_public_key(_fleet(fleet))


class Run(BaseModel):
    model_config = {"extra": "forbid"}
    text: str = Field(max_length=signer.MAX_TEXT)            # the station's run, exactly as it was signed
    signature: str = Field(max_length=1024)                  # base64, by the station's certificate's key
    cert_pem: str = Field(max_length=8192)                   # the station's certificate
    device_id: str = Field(default="", max_length=64)        # the unit
    csr_pem: str = Field(default="", max_length=8192)        # the board's request, made on the board
    pubkey_pem: str = Field(default="", max_length=8192)     # the unit's update key (its public half)


def _run_fleet(req: Run, named: str) -> str:
    """The fleet of a run is the one its text names. By the page the block names its own fleet as well, and
    a run for another fleet is refused (signed_text compares)."""
    return _fleet(named) if named else signer.run_fleet(req.text.encode())


@app.post("/v1/update-key")
def update_key(req: Run, x_gs_fleet: str = Header(default="")) -> dict:
    """A unit's update key for a station's run that names it (signer.update_key): entered once into the
    register, as a checksum. Its board certificate made the entry first."""
    return signer.update_key(_run_fleet(req, x_gs_fleet), req.text.encode(), req.signature, req.cert_pem,
                             req.device_id, req.pubkey_pem)


@app.post("/v1/provision-run")
def provision_run(req: Run, x_gs_fleet: str = Header(default="")) -> dict:
    """Is this a station's run, and would it give the named unit a certificate now? It gives nothing."""
    return signer.run_check(_run_fleet(req, x_gs_fleet), req.text.encode(), req.signature, req.cert_pem, req.device_id)


@app.post("/v1/board-certificate")
def board_certificate(req: Run, x_gs_fleet: str = Header(default="")) -> dict:
    """A board's certificate for a unit named in a station's run (signer.board_certificate). No key and no
    door buys one: the run proves itself, whoever carries it here."""
    return signer.board_certificate(_run_fleet(req, x_gs_fleet), req.text.encode(), req.signature, req.cert_pem,
                                    req.device_id, req.csr_pem)
