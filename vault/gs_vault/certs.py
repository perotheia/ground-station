"""A fleet's certificate authority: making it, and every certificate it signs.

The rules of names and of what a certificate may be used for are here, in the one place that signs. Who may
ask for which certificate is signer.py's; this module signs what it is told and checks the request itself.
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import os
import shutil
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from . import store
from .store import Refused

ROLES = ("rig", "operator", "service", "gs", "station")
PERSON_ROLES = ("operator", "service")     # a person's certificate: a caller's only, one role each
GS_NAME = "fleet-gs"                  # the ground station's own name in its certificate
WEB_NAME = "gs-web"                   # the page's own name in its certificate
FLEET_DNS = "fleet.theia"
UPDATE_SERVER = "docker.mender.io"    # the update server's gateway, by its usual name
ORG = "perotheia fleet"
CA_NAME_BEFORE = "perotheia fleet CA"  # the name of every CA made before fleets had names; a moved-in CA keeps it
# "No end", as X.509 writes it (RFC 5280, 4.1.2.5). A new fleet's CA has it: a board's certificate is for the
# board's life, and a board refuses every certificate once the CA that signed it has ended. A CA from before
# keeps its dates; its end is shown wherever the fleet's state is shown.
NO_END = dt.datetime(9999, 12, 31, 23, 59, 59, tzinfo=dt.timezone.utc)
PEM = serialization.Encoding.PEM

CA_KEY_ID_NOTICE = ("the fleet CA's certificate names no key (it was made before the signer wrote the key "
                    "identifier), and a client that checks strictly, as Python does from 3.13 on, refuses "
                    "the fleet's certificates. Nothing was changed. The fleet owner writes it anew at the "
                    "host, for the same key: vaultctl ca-key-id FLEET")


def well_formed(name: str) -> bool:
    """A name a certificate may carry (store.good_unit_name: the whole text, no dot at the end, no empty label)."""
    return store.good_unit_name(name)


def _page_names() -> set[str]:
    """Every name and address a page's certificate answers by today (what was given to vaultctl web-cert)."""
    names: set[str] = set()
    for f in Path(os.environ.get("GS_WEB_TLS_DIR", "/run/gs-web-tls")).glob("*/web.crt"):
        try:
            san = x509.load_pem_x509_certificate(f.read_bytes()).extensions.get_extension_for_class(
                x509.SubjectAlternativeName).value
            names |= {n.lower() for n in san.get_values_for_type(x509.DNSName)}
            names |= {str(a) for a in san.get_values_for_type(x509.IPAddress)}
        except Exception:  # noqa: BLE001  (not a certificate: nothing to add)
            pass
    return names


def _server_names() -> set[str]:
    """Names of servers of the ground station that are not a fleet CA's to give: this host, and the update
    server (its usual name, the names this station is configured with, and GS_RESERVED_NAMES, comma-separated)."""
    from urllib.parse import urlparse
    names = {"localhost", UPDATE_SERVER}
    for var in ("MENDER_SERVER", "MENDER_SERVER_HOST"):
        v = os.environ.get(var, "").strip()
        if v:
            names.add((urlparse(v).hostname or v) if "://" in v else v)
    names |= {x.strip() for x in os.environ.get("GS_RESERVED_NAMES", "").split(",") if x.strip()}
    return {n.lower() for n in names}


def reserved_name(name: str) -> bool:
    """A name that no unit and no person may carry, whatever the role: the ground station's own, the fleet's
    DNS names, the page's own name and every name and address its certificate answers by, this host, and the
    update server. A certificate with such a name could stand in for one of them towards a tool that checks
    against the fleet CA."""
    n = name.lower().rstrip(".")
    return (n in (GS_NAME, WEB_NAME, FLEET_DNS) or n.endswith("." + FLEET_DNS) or n.endswith(".localhost")
            or n in _server_names() or n in _page_names())


def ca_certificate(key, name: x509.Name, not_before: dt.datetime, not_after: dt.datetime) -> x509.Certificate:
    """A CA's own certificate for `key`. It names its key (subject and authority key identifier): a client
    that checks certificates strictly, as Python does from 3.13 on, refuses a CA without it."""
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


def ca_common_name(cert: x509.Certificate) -> str:
    cns = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    return cns[0].value if cns else ""


def ca_names_in_the_vault(but: str = "") -> set[str]:
    return {ca_common_name(public_ca(f)) for f in store.fleets() if f != but}


def new_ca_files(fleet: str) -> tuple[bytes, bytes]:
    """Key and certificate of a new fleet's CA (ECDSA P-256), as PEM. Its name is the fleet's own, so that a
    certificate's issuer says which fleet signed it."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"{CA_NAME_BEFORE} {fleet}"),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, ORG)])
    now = store.now()
    cert = ca_certificate(key, name, now - dt.timedelta(minutes=5), NO_END)
    return (key.private_bytes(PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
            cert.public_bytes(PEM))


def new_release_key_files() -> tuple[bytes, bytes]:
    """A new fleet's signing key for updates (ECDSA P-256, what the update client verifies), as PEM."""
    key = ec.generate_private_key(ec.SECP256R1())
    return (key.private_bytes(PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
            key.public_key().public_bytes(PEM, serialization.PublicFormat.SubjectPublicKeyInfo))


def public_ca(fleet: str) -> x509.Certificate:
    return x509.load_pem_x509_certificate((store.fleet_dir(fleet) / "ca" / "ca.crt").read_bytes())


def _private_ca(fleet: str):
    d = store.fleet_dir(fleet) / "ca"
    return serialization.load_pem_private_key((d / "ca.key").read_bytes(), password=None), public_ca(fleet)


def same_public_key(a, b) -> bool:
    fmt = (PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    return a.public_bytes(*fmt) == b.public_bytes(*fmt)


def key_checksum(public_key) -> str:
    """SHA-256 of a public key (its SubjectPublicKeyInfo, DER), as the register names a key."""
    import hashlib
    return hashlib.sha256(public_key.public_bytes(serialization.Encoding.DER,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()


def signed_by(cert: x509.Certificate, ca: x509.Certificate) -> bool:
    """Whether `ca` signed `cert`: the issuer's name and the signature itself."""
    try:
        cert.verify_directly_issued_by(ca)
        return True
    except (ValueError, TypeError, InvalidSignature):
        return False


def role_of(cert: x509.Certificate) -> tuple[str, str]:
    """(role, name) as the signer wrote them: the one `theia:<role>:<name>` URI of the certificate."""
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return "", ""
    for uri in san.get_values_for_type(x509.UniformResourceIdentifier):
        parts = uri.split(":")
        if len(parts) == 3 and parts[0] == "theia":
            return parts[1], parts[2]
    return "", ""


def serial_hex(cert: x509.Certificate) -> str:
    return format(cert.serial_number, "x")


def verify_signature(public_key, signature: bytes, text: bytes) -> bool:
    """A signature over `text` with SHA-256, by an EC key (DER) or an RSA key (PKCS#1 v1.5)."""
    try:
        if isinstance(public_key, ec.EllipticCurvePublicKey):
            public_key.verify(signature, text, ec.ECDSA(hashes.SHA256()))
        elif isinstance(public_key, rsa.RSAPublicKey):
            public_key.verify(signature, text, padding.PKCS1v15(), hashes.SHA256())
        else:
            return False
        return True
    except InvalidSignature:
        return False


def load_request(csr_pem: str, name: str) -> x509.CertificateSigningRequest:
    """A certificate request for `name`, checked: well formed, signed with its own key (proof of the private
    key), the name it asks for, and a key that is strong enough."""
    if not well_formed(name):
        raise Refused("name: letters, digits, . _ - (max 63), no dot at the end and no empty label", 422)
    try:
        csr = x509.load_pem_x509_csr(csr_pem.encode())
    except Exception:  # noqa: BLE001
        raise Refused("csr_pem: not a PEM certificate request", 422) from None
    if not csr.is_signature_valid:
        raise Refused("csr: signature invalid (no proof of the private key)", 422)
    cns = csr.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if len(cns) != 1 or cns[0].value != name:
        raise Refused("csr: CN must equal the name asked for", 422)
    pub = csr.public_key()
    if isinstance(pub, ec.EllipticCurvePublicKey):
        if _key_parameters_tag(csr.tbs_certrequest_bytes) != 0x06:
            # The curve written out in numbers: the library reads that without a word and takes it for the
            # curve the numbers look like. A fleet's key says its curve by its name, or it is not signed.
            raise Refused("csr: the key must say its curve by its name (an object identifier), not in numbers", 422)
        if pub.curve.key_size < 256:
            raise Refused("csr: EC key below 256 bits", 422)
    elif isinstance(pub, rsa.RSAPublicKey):
        if pub.key_size < 3072:
            raise Refused("csr: RSA key below 3072 bits", 422)
    else:
        raise Refused("csr: EC P-256+ or RSA 3072+ keys only", 422)
    return csr


def load_public_key(pem: str, what: str = "pubkey_pem"):
    """A unit's public key (a PEM SubjectPublicKeyInfo, as the unit's update key is), checked as a request's
    key is: EC on a curve said by its name, 256 bits and more, or RSA of 3072 bits and more."""
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    try:
        pub = load_pem_public_key(pem.encode())
        der = pem_body_der(pem)
    except Exception:  # noqa: BLE001
        raise Refused(f"{what}: not a PEM public key", 422) from None
    if isinstance(pub, ec.EllipticCurvePublicKey):
        # The library writes a key's curve by its name: a key whose own bytes differ said it in numbers.
        if der != pub.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo):
            raise Refused(f"{what}: the key must say its curve by its name (an object identifier), not in numbers", 422)
        if pub.curve.key_size < 256:
            raise Refused(f"{what}: EC key below 256 bits", 422)
    elif isinstance(pub, rsa.RSAPublicKey):
        if pub.key_size < 3072:
            raise Refused(f"{what}: RSA key below 3072 bits", 422)
    else:
        raise Refused(f"{what}: EC P-256+ or RSA 3072+ keys only", 422)
    return pub


def pem_body_der(pem: str) -> bytes:
    """The DER inside one PEM block, as written (nothing re-encoded)."""
    import base64
    lines = [ln.strip() for ln in pem.strip().splitlines() if ln.strip()]
    if len(lines) < 3 or not lines[0].startswith("-----BEGIN ") or not lines[-1].startswith("-----END "):
        raise ValueError("not one PEM block")
    return base64.b64decode("".join(lines[1:-1]), validate=True)


def _der(b: bytes, i: int) -> tuple[int, int, int]:
    """One DER element at `i`: its tag, where its content starts, where it ends."""
    tag, n, j = b[i], b[i + 1], i + 2
    if n & 0x80:
        k = n & 0x7F
        n, j = int.from_bytes(b[j:j + k], "big"), j + k
    if j + n > len(b):
        raise IndexError
    return tag, j, j + n


def _key_parameters_tag(request_info: bytes) -> int | None:
    """The DER tag of the parameters of the key in a certificate request (CertificationRequestInfo):
    0x06 for a curve named by its object identifier, 0x30 for one written out, None when there are none."""
    try:
        _, s, _ = _der(request_info, 0)            # CertificationRequestInfo
        _, _, e = _der(request_info, s)            # version
        _, _, e = _der(request_info, e)            # subject
        _, s, _ = _der(request_info, e)            # subjectPublicKeyInfo
        _, s, alg_end = _der(request_info, s)      # its algorithm
        _, _, e = _der(request_info, s)            # the algorithm's object identifier
        return None if e >= alg_end else _der(request_info, e)[0]
    except IndexError:
        return None


def issue(fleet: str, name: str, role: str, csr_pem: str, *, days: int | None, extra_dns: tuple[str, ...] = (),
          extra_ips: tuple[str, ...] = (), server_only: bool = False) -> dict:
    """Sign one request with the fleet's CA. The subject is the signer's own (never copied from the request):
    the name, the organisation, and the role. A door's certificate is a server's only; a person's is a
    caller's only (a person serves nothing, so their certificate cannot stand in for a server), and so is a
    station's (it calls the page to provision, and serves nothing); a board is both (com serves, and calls). `days=None`: no end (the date X.509 has for it, RFC 5280 4.1.2.5): a
    board's certificate lasts the board's life, and what puts a board out is the register."""
    if role not in ROLES:
        raise Refused(f"role must be one of {ROLES}", 422)
    csr = load_request(csr_pem, name)
    pub = csr.public_key()
    ca_key, ca_cert = _private_ca(fleet)
    now = store.now()
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name),
                         x509.NameAttribute(NameOID.ORGANIZATION_NAME, ORG),
                         x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, role)])
    usage = ([ExtendedKeyUsageOID.SERVER_AUTH] if server_only
             else [ExtendedKeyUsageOID.CLIENT_AUTH] if role in PERSON_ROLES + ("station",)
             else [ExtendedKeyUsageOID.CLIENT_AUTH, ExtendedKeyUsageOID.SERVER_AUTH])
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(ca_cert.subject).public_key(pub)
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(NO_END if days is None else now + dt.timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False)
            .add_extension(x509.KeyUsage(digital_signature=True, key_encipherment=False, key_cert_sign=False,
                                         crl_sign=False, content_commitment=False, data_encipherment=False,
                                         key_agreement=True, encipher_only=False, decipher_only=False),
                           critical=True)
            .add_extension(x509.ExtendedKeyUsage(usage), critical=False)
            .add_extension(x509.SubjectAlternativeName([
                # exactly one theia: URI; com on a board reads the role from the first one it finds
                x509.UniformResourceIdentifier(f"theia:{role}:{name}"),
                x509.DNSName(name),
                # the fleet-wide role name: a client that reaches a board by ADDRESS verifies the chain to the
                # fleet CA and this name ("a rig of this fleet"); which rig = the CN / URI.
                x509.DNSName(f"{role}.{FLEET_DNS}"),
                *[x509.DNSName(n) for n in extra_dns],
                *[x509.IPAddress(ipaddress.ip_address(a)) for a in extra_ips]]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                           critical=False)
            .sign(ca_key, hashes.SHA256()))
    return {"cert_pem": cert.public_bytes(PEM).decode(), "ca_pem": ca_cert.public_bytes(PEM).decode(),
            "serial": serial_hex(cert), "device_id": name, "role": role, "fleet": fleet,
            "key_sha256": key_checksum(pub),
            "not_before": cert.not_valid_before_utc.isoformat(), "not_after": cert.not_valid_after_utc.isoformat()}


def ca_names_its_key(fleet: str) -> bool:
    try:
        public_ca(fleet).extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
        return True
    except x509.ExtensionNotFound:
        return False


def rewrite_ca_certificate(fleet: str) -> tuple[Path, Path]:
    """The fleet owner's deed: write the CA's certificate anew for the SAME key, name and dates, so that it
    names its key. Only for a CA that signed itself and whose certificate is the key file's own; otherwise
    nothing is changed and the reason is said. The former file is kept beside it."""
    d = store.fleet_dir(fleet) / "ca"
    key, cert = _private_ca(fleet)
    if cert.issuer != cert.subject or not signed_by(cert, cert):
        raise ValueError("not self-signed: this CA's certificate was signed by another authority, which alone "
                         "can write it anew; nothing was changed")
    if not same_public_key(cert.public_key(), key.public_key()):
        raise ValueError("ca.crt is not the certificate of ca.key (another key's certificate lies beside "
                         "the key); nothing was changed")
    new = ca_certificate(key, cert.subject, cert.not_valid_before_utc, cert.not_valid_after_utc)
    former = d / "ca.crt.before-key-id"
    if not former.exists():
        shutil.copy2(d / "ca.crt", former)
    store.write_atomic(d / "ca.crt", new.public_bytes(PEM), mode=0o600)
    return d / "ca.crt", former
