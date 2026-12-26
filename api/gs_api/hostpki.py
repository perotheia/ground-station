"""What the API's side does at the host for the fleet PKI. It signs nothing: the signer is gs-vault, and the
fleet owner's deeds there are `vaultctl` (vault/gs_vault/vaultctl.py).

    csr FLEET        make the ground station's OWN client key for a fleet (once; it stays in <GS_OWN_DIR>/FLEET,
                     0600) and print the certificate request for it.
    take-cert FLEET  read the certificate the signer made for that request from standard input and keep it.
                     The first certificate, in one line at the host:

        docker compose exec -T gs-api python -m gs_api.hostpki csr FLEET \\
          | docker compose exec -T gs-vault vaultctl cert FLEET fleet-gs --role gs \\
          | docker compose exec -T gs-api python -m gs_api.hostpki take-cert FLEET

                     Afterwards gs-api renews it itself, by a request that the current key signs.
    units            print the boards this station knows (the update server's accepted devices) as the list
                     that `vaultctl move-in --units` reads. A board that is not in a fleet's register is not
                     served, so the fleet owner reads this list before the move.

Nothing here listens, and nothing here is reachable through a port.
"""
from __future__ import annotations

import argparse
import json
import sys

from .routers import pki


def csr(fleet: str) -> str:
    """The request for the own key of this fleet; the key is made when there is none yet."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.x509.oid import NameOID
    kf = pki.own_dir(fleet) / pki.OWN_KEY
    if not kf.exists():
        pki.write_key(kf, pki.new_key_and_request()[0])
    key = serialization.load_pem_private_key(kf.read_bytes(), password=None)
    return (x509.CertificateSigningRequestBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, pki.GS_NAME)]))
            .sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode())


def take_cert(fleet: str, cert_pem: str) -> str:
    """Keep the certificate, when it is this key's and names the ground station."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.x509.oid import NameOID
    d = pki.own_dir(fleet)
    try:
        cert = x509.load_pem_x509_certificate(cert_pem.encode())
    except Exception:  # noqa: BLE001
        raise SystemExit("hostpki: no certificate came on standard input (did the signer refuse? its words are "
                         "above); nothing was changed") from None
    if not (d / pki.OWN_KEY).exists():
        raise SystemExit(f"hostpki: no own key for the fleet {fleet!r}: run 'csr {fleet}' first")
    key = serialization.load_pem_private_key((d / pki.OWN_KEY).read_bytes(), password=None)
    fmt = (serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    if cert.public_key().public_bytes(*fmt) != key.public_key().public_bytes(*fmt):
        raise SystemExit("hostpki: this certificate is not for the ground station's own key; nothing was changed")
    cns = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if not cns or cns[0].value != pki.GS_NAME:
        raise SystemExit(f"hostpki: this certificate does not name {pki.GS_NAME}; nothing was changed")
    (d / pki.OWN_CERT).write_text(cert_pem)
    return f"kept the ground station's own certificate for the fleet {fleet!r}, until {cert.not_valid_after_utc.date()}"


def units() -> tuple[dict, list[str]]:
    """The update server's accepted devices by the name their certificate carries, and those without one."""
    from .clients import mender_client
    from .settings import settings
    rows, unnamed = [], []
    for a in mender_client(settings()).auth_devices():
        if a.get("status") != "accepted":
            continue
        idd = a.get("identity_data") or {}
        if idd.get("device_id"):
            rows.append({"unit": idd["device_id"], "update_server_id": a.get("id")})
        else:
            unnamed.append(str(idd.get("mac") or a.get("id")))
    return {"units": sorted(rows, key=lambda r: r["unit"])}, sorted(unnamed)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m gs_api.hostpki", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("csr", help="the request for the ground station's own client key of a fleet").add_argument("fleet")
    sub.add_parser("take-cert", help="keep the certificate for that key (standard input)").add_argument("fleet")
    sub.add_parser("units", help="the boards this station knows, as the list for vaultctl move-in --units")
    a = ap.parse_args(argv)
    if a.cmd == "csr":
        sys.stdout.write(csr(a.fleet))
    elif a.cmd == "take-cert":
        print(take_cert(a.fleet, sys.stdin.read()))
    else:
        listed, unnamed = units()
        print(json.dumps(listed, indent=1))
        for u in unnamed:
            print(f"hostpki: the accepted device {u} has no device_id: it has no board certificate by name and "
                  "is not on the list", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
