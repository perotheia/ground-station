"""What the signer gives at the host only (security model, rules A3 and A9).

The route /api/pki/sign is the network: it signs for a unit and for a person. The ground station's own
certificates are made here, by whoever stands at the host and may run a command inside gs-api's container:

    docker compose exec gs-api python -m gs_api.hostpki web-cert --name <the door's DNS name> --ip <its address>
    docker compose exec -T gs-api python -m gs_api.hostpki sign --role station --id <name> < request.pem

web-cert   the TLS certificate of the people's door (gs-web). The key is made here and written beside the
           certificate into <GS_PKI_DIR>/web/ (web.key 0600, web.crt, ca.crt), which compose mounts read-only
           into gs-web. It is a server's certificate only: it opens nothing as a caller, on a board or here.
           Run it again to renew (90 days); then `docker compose restart gs-web`.
sign       a certificate of a host-only role (gs, station) for a request whose key was made elsewhere.
           The request is read from standard input; the certificate is written to standard output.
ca-key-id  for a fleet CA made before the signer wrote the key identifier (gs-api says so at its start):
           write the CA's certificate anew for the SAME key, name and dates, now naming its key. The former
           file is kept beside it (ca.crt.before-key-id). Nothing that was signed changes; boards go on with
           their copy; a client that checks strictly needs the new file. Afterwards make the page's
           certificate again (web-cert) and restart gs-web, so that the page hands out the new CA file.

    docker compose exec gs-api python -m gs_api.hostpki ca-key-id

Nothing here listens, and nothing here is reachable through a port.
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import sys
from pathlib import Path

from .routers import pki

WEB_NAME = pki.WEB_NAME      # the door's own name in its certificate
WEB_FILES = ("web.key", "web.crt", "ca.crt")


def web_dir() -> Path:
    d = os.environ.get("GS_PKI_DIR", "")
    if not d:
        raise SystemExit("hostpki: GS_PKI_DIR is not set (the fleet CA's directory)")
    return Path(d) / "web"


def make_web_cert(names: list[str], ips: list[str], out: Path | None = None) -> Path:
    """Make the people's door a key and its certificate; returns the directory they were written to."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    for n in names:
        if not pki.well_formed(n):
            raise SystemExit(f"hostpki: {n!r} is not a DNS name (letters, digits, . _ -, no dot at the end)")
    for a in ips:
        try:
            ipaddress.ip_address(a)
        except ValueError:
            raise SystemExit(f"hostpki: {a!r} is not an address")
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, WEB_NAME)]))
           .sign(key, hashes.SHA256()))
    r = pki.issue(pki.SignRequest(device_id=WEB_NAME, role="gs",
                                  csr_pem=csr.public_bytes(serialization.Encoding.PEM).decode()),
                  extra_dns=tuple(names), extra_ips=tuple(ips), server_only=True)
    d = out or web_dir()
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(d / "web.key", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    (d / "web.crt").write_text(r["cert_pem"])
    (d / "ca.crt").write_text(r["ca_pem"])
    return d


def sign_host_role(role: str, device_id: str, csr_pem: str) -> str:
    if role not in pki.HOST_ROLES:
        raise SystemExit(f"hostpki: sign is for the host's roles {pki.HOST_ROLES}; a unit or a person asks the route")
    if pki.reserved_name(device_id) and not (role == "gs" and device_id.lower() == pki.GS_NAME):
        raise SystemExit(f"hostpki: {device_id!r} is a reserved name (the page's, this host's, the update server's "
                         "or the fleet's): no certificate carries it but the one it belongs to")
    try:
        return pki.issue(pki.SignRequest(device_id=device_id, role=role, csr_pem=csr_pem))["cert_pem"]
    except Exception as e:  # noqa: BLE001  (an HTTPException of the signer's own checks)
        raise SystemExit(f"hostpki: {getattr(e, 'detail', e)}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m gs_api.hostpki", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("web-cert", help="the people's door's TLS key and certificate")
    w.add_argument("--name", action="append", default=[], help="a DNS name the door answers by (repeatable)")
    w.add_argument("--ip", action="append", default=[], help="an address the door answers on (repeatable)")
    s = sub.add_parser("sign", help="a certificate of a host-only role for a request on standard input")
    s.add_argument("--role", required=True, choices=pki.HOST_ROLES)
    s.add_argument("--id", required=True, help="the certificate's name")
    sub.add_parser("ca-key-id", help="write a fleet CA's certificate from before anew, naming its key")
    a = ap.parse_args(argv)
    if a.cmd == "ca-key-id":
        try:
            new, former = pki.rewrite_ca_certificate()
        except ValueError as e:
            raise SystemExit(f"hostpki: {e}")
        print(f"wrote {new} for the same key, name and dates; the former certificate is kept as {former}. "
              "Now: web-cert again, restart gs-web; people and tools take the new CA file (GET /api/pki/ca).",
              file=sys.stderr)
        return 0
    if a.cmd == "web-cert":
        d = make_web_cert(a.name, a.ip)
        print(f"wrote {', '.join(WEB_FILES)} to {d} (names: {', '.join([WEB_NAME, 'gs.' + pki.FLEET_DNS] + a.name + a.ip)})",
              file=sys.stderr)
        return 0
    sys.stdout.write(sign_host_role(a.role, a.id, sys.stdin.read()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
