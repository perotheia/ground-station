"""The fleet PKI signer (hardening C2/C3, design/pki-design): ONE fleet CA on the ground station; every rig
generates its own key and sends a CSR through colony's ssh path; this signs it. No private key but the CA's
ever exists here, and the CA key never leaves GS_PKI_DIR (a 0700 host directory mounted into gs-api only).

  POST /api/pki/sign   {device_id, csr_pem, role: "rig"|"operator"}  -> {cert_pem, ca_pem, not_after, serial}
  GET  /api/pki/ca                                             -> {ca_pem}
  GET  /api/pki/issued                                         -> the issue log (serial, device, role, dates)

The certificate: CN = device_id, O = "perotheia fleet", OU = role, SAN = URI theia:<role>:<device_id> + DNS
device_id, EKU clientAuth + serverAuth, 90 days (GS_PKI_DAYS). Every route is behind the API key (app gate).

The signer gives each caller its own kind (security model, rule A3). The route, which is the network, signs for
`rig` and `operator` only. The roles `gs` and `station` are the ground station's own services' and the stations':
they are made at the host, by issue() from inside this process (gs_client_identity) and never by a request. A
reserved name is refused with any role: `fleet-gs`, by which a board knows the ground station, and every name
under the fleet's own DNS name, by which a client checks a server of a role.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

router = APIRouter(prefix="/api/pki", tags=["pki"])

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
NETWORK_ROLES = ("rig", "operator")   # what a request may ask. operator: a person's client certificate, 30 days
HOST_ROLES = ("gs", "station")        # made at the host only (issue()), never by the route
_ROLES = NETWORK_ROLES + HOST_ROLES
GS_NAME = "fleet-gs"                  # the ground station's own name in its certificate
WEB_NAME = "gs-web"                   # the page's own name in its certificate (hostpki web-cert)
FLEET_DNS = "fleet.theia"
UPDATE_SERVER = "docker.mender.io"    # the update server's gateway, by its usual name


def well_formed(name: str) -> bool:
    """Letters, digits, . _ - ; no dot at the end and no empty label: `name.` is the same DNS name as `name`,
    so a trailing dot would walk past every reserved name."""
    return bool(_ID_RE.fullmatch(name)) and not name.endswith(".") and ".." not in name


def _page_names() -> set[str]:
    """Every name and address the page's certificate answers by today (what was given to hostpki web-cert)."""
    try:
        from cryptography import x509
        crt = x509.load_pem_x509_certificate((Path(os.environ.get("GS_PKI_DIR", "")) / "web" / "web.crt").read_bytes())
        san = crt.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        return ({n.lower() for n in san.get_values_for_type(x509.DNSName)}
                | {str(a) for a in san.get_values_for_type(x509.IPAddress)})
    except Exception:  # noqa: BLE001  (no page certificate yet, or GS_PKI_DIR unset: nothing to add)
        return set()


def _server_names() -> set[str]:
    """Names of servers of the ground station that are not the fleet CA's to give: this host, and the update
    server (its usual name, the names this station is configured with, and GS_RESERVED_NAMES, comma-separated)."""
    from urllib.parse import urlparse
    names = {"localhost", UPDATE_SERVER}
    for var in ("MENDER_SERVER", "MENDER_SERVER_HOST"):
        v = os.environ.get(var, "").strip()
        if v:
            names.add((urlparse(v).hostname or v) if "://" in v else v)
    names |= {x.strip() for x in os.environ.get("GS_RESERVED_NAMES", "").split(",") if x.strip()}
    return {n.lower() for n in names}


def reserved_name(device_id: str) -> bool:
    """A name that no unit and no person may carry, whatever the role: the ground station's own, the fleet's
    DNS names, the page's own name and every name and address its certificate answers by, this host, and the
    update server. A certificate with such a name could stand in for one of them towards a tool that checks
    against the fleet CA."""
    n = device_id.lower().rstrip(".")
    return (n in (GS_NAME, WEB_NAME, FLEET_DNS) or n.endswith("." + FLEET_DNS) or n.endswith(".localhost")
            or n in _server_names() or n in _page_names())


def _dir() -> Path:
    d = os.environ.get("GS_PKI_DIR", "")
    if not d:
        raise HTTPException(status_code=503, detail="fleet PKI not configured (GS_PKI_DIR)")
    p = Path(d)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _ca_certificate(key, name, not_before, not_after):
    """The fleet CA's own certificate for `key`. It names its key (subject and authority key identifier):
    a client that checks certificates strictly, as Python does from 3.13 on, refuses a CA without it."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    pub = key.public_key()
    return (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(pub)
            .serial_number(x509.random_serial_number()).not_valid_before(not_before).not_valid_after(not_after)
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                         content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False,
                                         encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(pub), critical=False)
            .sign(key, hashes.SHA256()))


CA_KEY_ID_NOTICE = ("the fleet CA's certificate names no key (it was made before the signer wrote the key "
                    "identifier): a client that checks strictly, as Python does from 3.13 on, refuses the fleet's "
                    "certificates. The fleet owner writes it anew at the host, for the same key, name and dates: "
                    "docker compose exec gs-api python -m gs_api.hostpki ca-key-id")


def ca_names_its_key() -> bool | None:
    """Does the fleet CA's certificate carry its key identifier? None when there is no CA yet (nothing is made)."""
    from cryptography import x509
    d = os.environ.get("GS_PKI_DIR", "")
    cf = Path(d) / "ca.crt" if d else None
    if cf is None or not cf.exists():
        return None
    try:
        x509.load_pem_x509_certificate(cf.read_bytes()).extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
        return True
    except x509.ExtensionNotFound:
        return False


def say_ca_state() -> None:
    """At the signer's start: say it when the CA's certificate is one from before. Nothing is changed here;
    nothing of the CA changes but by the fleet owner at the host (security model, rule A9)."""
    import logging
    if ca_names_its_key() is False:
        logging.getLogger("uvicorn.error").warning("fleet PKI: %s", CA_KEY_ID_NOTICE)


def rewrite_ca_certificate() -> tuple[Path, Path]:
    """THE HOST'S DEED (hostpki ca-key-id): write the CA's certificate anew for the SAME key, name and dates,
    now naming its key. The former file is kept beside it. Nothing that was signed changes: every certificate
    of the fleet verifies with either file, and a copy of the former file on a board or with a person keeps
    working where it works today; a strict client needs the new file. Returns (new file, former file)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    if ca_names_its_key() is not False:
        raise ValueError("the fleet CA's certificate names its key already, or there is no CA yet: nothing to do")
    d = _dir()
    kf, cf, former = d / "ca.key", d / "ca.crt", d / "ca.crt.before-key-id"
    key = serialization.load_pem_private_key(kf.read_bytes(), password=None)
    old = x509.load_pem_x509_certificate(cf.read_bytes())
    # Only a root that is this station's own is written anew. A CA that another authority signed would become
    # self-signed, and a certificate that is not ca.key's would be replaced by one for another key: in both
    # cases every copy on a board would stop matching. Refuse, change nothing, and say which it is.
    self_signed = old.issuer == old.subject
    if self_signed:
        try:
            old.verify_directly_issued_by(old)
        except Exception:  # noqa: BLE001  (a wrong signature, or a key type it cannot check)
            self_signed = False
    if not self_signed:
        raise ValueError("the CA's certificate is not self-signed (another authority issued it, or its own "
                         "signature does not verify): it is that authority's to write anew; nothing was changed")
    same_key = (old.public_key().public_bytes(serialization.Encoding.DER,
                                              serialization.PublicFormat.SubjectPublicKeyInfo)
                == key.public_key().public_bytes(serialization.Encoding.DER,
                                                 serialization.PublicFormat.SubjectPublicKeyInfo))
    if not same_key:
        raise ValueError("ca.crt is not the certificate of ca.key (the two files do not belong together): "
                         "nothing was changed")
    if not former.exists():
        former.write_bytes(cf.read_bytes())
    cert = _ca_certificate(key, old.subject, old.not_valid_before_utc, old.not_valid_after_utc)
    tmp = d / "ca.crt.new"
    tmp.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    os.replace(tmp, cf)
    return cf, former


def _load_ca():
    """Load the fleet CA; create it on first use (ECDSA P-256, 10 years). A CA that exists is loaded as it
    is: its certificate is never changed here (see rewrite_ca_certificate, a deed at the host)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    d = _dir()
    kf, cf = d / "ca.key", d / "ca.crt"
    if not kf.exists():
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "perotheia fleet CA"),
                          x509.NameAttribute(NameOID.ORGANIZATION_NAME, "perotheia fleet")])
        now = dt.datetime.now(dt.timezone.utc)
        cert = _ca_certificate(key, name, now - dt.timedelta(minutes=5), now + dt.timedelta(days=3650))
        fd = os.open(kf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
        cf.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key = serialization.load_pem_private_key(kf.read_bytes(), password=None)
    cert = x509.load_pem_x509_certificate(cf.read_bytes())
    return key, cert


class SignRequest(BaseModel):
    model_config = {"extra": "forbid"}
    device_id: str
    csr_pem: str
    role: str = "rig"


@router.get("/ca")
def ca() -> dict:
    from cryptography.hazmat.primitives import serialization
    _, cert = _load_ca()
    return {"ca_pem": cert.public_bytes(serialization.Encoding.PEM).decode()}


@router.get("/issued")
def issued() -> dict:
    f = _dir() / "issued.jsonl"
    rows = [json.loads(x) for x in f.read_text().splitlines() if x.strip()] if f.exists() else []
    return {"issued": rows[-500:], "count": len(rows)}


@router.post("/sign")
def sign(req: SignRequest, x_gs_door: str = Header(default=""), x_gs_caller: str = Header(default="")) -> dict:
    """The network's door to the signer: a unit's or a person's certificate, never the ground station's own.

    A call that came by the page carries the page's mark (X-GS-Door) and the name of the certificate the caller
    showed there (X-GS-Caller); gs-web sets both itself and replaces whatever the caller sent. By the page a
    person gets only their OWN certificate again. A new person's certificate and every board's are made at the
    host's door, by the fleet owner at the host (security model, rules A3 and A9)."""
    if x_gs_door:        # any mark at all is the page's: what is not plainly the host's door gets the narrow rule
        if req.role != "operator" or not x_gs_caller or req.device_id != x_gs_caller:
            raise HTTPException(status_code=403, detail=(
                "through the page a person gets only their own certificate again (role operator, the name of "
                "the certificate shown); a new person's and every board's certificate are made at the ground "
                "station's host"))
    if req.role in HOST_ROLES:
        raise HTTPException(status_code=403, detail=f"the role {req.role!r} is made at the host only, "
                                                    "not by a request")
    if req.role not in NETWORK_ROLES:
        raise HTTPException(status_code=422, detail=f"role must be one of {NETWORK_ROLES}")
    if reserved_name(req.device_id):
        raise HTTPException(status_code=403, detail="device_id: a reserved name of the fleet, made at the "
                                                    "host only")
    return issue(req)


def issue(req: SignRequest, *, extra_dns: tuple[str, ...] = (), extra_ips: tuple[str, ...] = (),
          server_only: bool = False) -> dict:
    """Sign one request. Called by the route for the network's roles, and from inside this process for the
    host's (gs_client_identity, hostpki). It checks the request itself; who may ask for which role is the
    caller's. The keyword arguments are for the host only (the route has no field for them): further names
    and addresses a door of the ground station answers by, and a certificate that can only be a server's, so
    that a door's key is never a caller's key anywhere."""
    import ipaddress
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    if not well_formed(req.device_id):
        raise HTTPException(status_code=422, detail="device_id: letters, digits, . _ - (max 63), no dot at "
                                                    "the end and no empty label")
    if req.role not in _ROLES:
        raise HTTPException(status_code=422, detail=f"role must be one of {_ROLES}")
    try:
        csr = x509.load_pem_x509_csr(req.csr_pem.encode())
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=422, detail="csr_pem: not a PEM certificate request")
    if not csr.is_signature_valid:
        raise HTTPException(status_code=422, detail="csr: signature invalid (no proof of the private key)")
    cns = csr.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if len(cns) != 1 or cns[0].value != req.device_id:
        raise HTTPException(status_code=422, detail="csr: CN must equal device_id")
    pub = csr.public_key()
    if isinstance(pub, ec.EllipticCurvePublicKey):
        if pub.curve.key_size < 256:
            raise HTTPException(status_code=422, detail="csr: EC key below 256 bits")
    elif isinstance(pub, rsa.RSAPublicKey):
        if pub.key_size < 3072:
            raise HTTPException(status_code=422, detail="csr: RSA key below 3072 bits")
    else:
        raise HTTPException(status_code=422, detail="csr: EC P-256+ or RSA 3072+ keys only")
    ca_key, ca_cert = _load_ca()
    now = dt.datetime.now(dt.timezone.utc)
    days = int(os.environ.get("GS_PKI_DAYS", "90"))
    if req.role == "operator":
        days = min(days, int(os.environ.get("GS_PKI_OPERATOR_DAYS", "30")))
    # the subject is OURS (never copied from the CSR): CN, O, OU = role
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, req.device_id),
                         x509.NameAttribute(NameOID.ORGANIZATION_NAME, "perotheia fleet"),
                         x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, req.role)])
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(ca_cert.subject).public_key(pub)
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False)   # which key this is
            .add_extension(x509.KeyUsage(digital_signature=True, key_encipherment=False, key_cert_sign=False,
                                         crl_sign=False, content_commitment=False, data_encipherment=False,
                                         key_agreement=True, encipher_only=False, decipher_only=False),
                           critical=True)
            # a door's certificate is a server's only; a person's is a caller's only (a person serves nothing,
            # so their certificate cannot stand in for a server); a board is both (com serves, and calls)
            .add_extension(x509.ExtendedKeyUsage(
                [ExtendedKeyUsageOID.SERVER_AUTH] if server_only
                else [ExtendedKeyUsageOID.CLIENT_AUTH] if req.role == "operator"
                else [ExtendedKeyUsageOID.CLIENT_AUTH, ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectAlternativeName([
                x509.UniformResourceIdentifier(f"theia:{req.role}:{req.device_id}"),
                x509.DNSName(req.device_id),
                # the fleet-wide role name: a client that reaches a rig by ADDRESS verifies the chain to the
                # fleet CA and this name ("a rig of this fleet"); which rig = the CN / URI.
                x509.DNSName(f"{req.role}.{FLEET_DNS}"),
                *[x509.DNSName(n) for n in extra_dns],
                *[x509.IPAddress(ipaddress.ip_address(a)) for a in extra_ips]]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                           critical=False)
            .sign(ca_key, hashes.SHA256()))
    row = {"serial": format(cert.serial_number, "x"), "device_id": req.device_id, "role": req.role,
           "not_before": cert.not_valid_before_utc.isoformat(), "not_after": cert.not_valid_after_utc.isoformat()}
    with open(_dir() / "issued.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    return {"cert_pem": cert.public_bytes(serialization.Encoding.PEM).decode(),
            "ca_pem": ca_cert.public_bytes(serialization.Encoding.PEM).decode(), **row}


def gs_client_identity() -> tuple[bytes, bytes, bytes]:
    """(ca_pem, key_pem, cert_pem) of the ground station's OWN client certificate (CN fleet-gs, role gs),
    created on first use and renewed when it has under 15 days left. gs-api presents it to a rig's com."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    d = _dir()
    kf, cf = d / "gs-client.key", d / "gs-client.crt"
    fresh = False
    if kf.exists() and cf.exists():
        c = x509.load_pem_x509_certificate(cf.read_bytes())
        fresh = c.not_valid_after_utc - dt.datetime.now(dt.timezone.utc) > dt.timedelta(days=15)
    if not fresh:
        key = ec.generate_private_key(ec.SECP256R1())
        csr = (x509.CertificateSigningRequestBuilder()
               .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, GS_NAME)]))
               .sign(key, hashes.SHA256()))
        r = issue(SignRequest(device_id=GS_NAME, role="gs",
                             csr_pem=csr.public_bytes(serialization.Encoding.PEM).decode()))
        fd = os.open(kf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
        cf.write_text(r["cert_pem"])
    _, ca_cert = _load_ca()
    return (ca_cert.public_bytes(serialization.Encoding.PEM), kf.read_bytes(), cf.read_bytes())
