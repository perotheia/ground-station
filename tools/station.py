#!/usr/bin/env python3
"""station.py — a STATION of the fleet: the one who provisions boards (security model: provisioning is a
station's deed).

A board gets its certificate of the fleet for a run that a station signed for it, and for nothing else: no
key of the ground station and no person's certificate buys one. The station's key is made HERE, on the
station's machine, and never leaves it; the fleet owner signs its certificate at the ground station's host.

Once, at the station:
  station.py request NAME > NAME.csr          the station's key (0600) and its certificate request
  ... at the host:  docker compose exec -T gs-vault vaultctl cert FLEET NAME --role station < NAME.csr > NAME.crt
  station.py take-cert < NAME.crt             keep it, after checking it is for this key and a station's

A run alone, for a tool that provisions through the host's door (`theia provision --run-file FILE`):
  station.py run UNIT [UNIT ...] --worker WHO --out FILE      (written 0600; never printed)

Then, for each board (the board reachable by ssh from the ground station, as for Add device):
  station.py provision UNIT ADDRESS --worker WHO [--user debian] [--role master|zonal] [--runtime VERSION]
             [--vehicle N --number M --link IFACE]      (one of several boards of a vehicle: all three)

`provision` signs a run for that one unit, good for an hour (the unit, the worker's name, a fresh time and
nonce), and sends it to the ground station's page with the station's certificate: the page lets a station
through at this one call only. The ground station asks the signer about the run before anything is done and
passes it to colony's play, which shows it to the signer with the board's own request. The run is the
station's word for that unit for an hour: it is never printed and never put on a command line.

Files: ~/.config/theia-fleet (or $THEIA_FLEET_DIR): station.key, station.crt, and ca.crt (the fleet's CA,
public, given by the fleet owner; or $THEIA_GS_CA). Env: GS (the page, https://<fleet>.gs.fleet.theia:<port>
or the address the page answers by), THEIA_FLEET (the fleet; default: the CA's own). At the host's door
(http://127.0.0.1:<port>) the host's key is added from $GS_API_KEY_FILE as tools/gs.py does: the run is
asked for there too.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PURPOSE = "provision-run"


def say(msg: str) -> None:
    print(f"station: {msg}", file=sys.stderr)


def fleet_dir() -> Path:
    return Path(os.environ.get("THEIA_FLEET_DIR") or Path.home() / ".config" / "theia-fleet")


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def request(name: str) -> str:
    """The station's key (made once, here) and a certificate request for NAME."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    d = fleet_dir()
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    kf = d / "station.key"
    if kf.exists():
        key = serialization.load_pem_private_key(kf.read_bytes(), password=None)
    else:
        key = ec.generate_private_key(ec.SECP256R1())
        _write_private(kf, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                             serialization.NoEncryption()))
    csr = (x509.CertificateSigningRequestBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
           .sign(key, hashes.SHA256()))
    return csr.public_bytes(serialization.Encoding.PEM).decode()


def _station():
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    d = fleet_dir()
    kf, cf = d / "station.key", d / "station.crt"
    if not kf.exists():
        raise SystemExit("station: no station key here; first: station.py request NAME, the fleet owner signs it at "
                         "the host (vaultctl cert FLEET NAME --role station), then station.py take-cert")
    key = serialization.load_pem_private_key(kf.read_bytes(), password=None)
    cert = x509.load_pem_x509_certificate(cf.read_bytes()) if cf.exists() else None
    return key, cert


def _role_and_name(cert) -> tuple[str, str]:
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    ou = cert.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)
    cn = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    try:
        uris = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
            x509.UniformResourceIdentifier)
    except x509.ExtensionNotFound:
        uris = []
    role = next((u.split(":")[1] for u in uris if u.startswith("theia:")), ou[0].value if ou else "")
    return role, (cn[0].value if cn else "")


def take_cert(pem: str) -> str:
    """Keep the station's certificate, if it is for this station's key and has the role station."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    key, _ = _station()
    try:
        cert = x509.load_pem_x509_certificate(pem.encode())
    except ValueError:
        raise SystemExit("station: that is not a PEM certificate; nothing was changed") from None
    same = lambda k: k.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)  # noqa: E731
    if same(cert.public_key()) != same(key.public_key()):
        raise SystemExit("station: this certificate is not for this station's key; nothing was changed")
    role, name = _role_and_name(cert)
    if role != "station":
        raise SystemExit(f"station: this certificate's role is {role!r}, not station; nothing was changed")
    cf = fleet_dir() / "station.crt"
    tmp = cf.with_suffix(".tmp")
    tmp.write_text(pem)
    os.replace(tmp, cf)
    return f"kept the station {name!r}'s certificate, until {cert.not_valid_after_utc.date()}"


def _fleet_of(cert) -> str:
    """The fleet the station's CA is named for ("perotheia fleet CA <fleet>"), unless THEIA_FLEET says."""
    if os.environ.get("THEIA_FLEET"):
        return os.environ["THEIA_FLEET"]
    from cryptography.x509.oid import NameOID
    cn = cert.issuer.get_attributes_for_oid(NameOID.COMMON_NAME)
    words = cn[0].value.split() if cn else []
    if len(words) == 4 and words[:3] == ["perotheia", "fleet", "CA"]:
        return words[3]
    raise SystemExit("station: the fleet's CA is from before fleets had names; say the fleet with THEIA_FLEET")


def run_word(units: list[str], worker: str) -> str:
    """The station's signed run for these units, as it travels: text.signature.certificate (base64 for URLs)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key, cert = _station()
    if cert is None:
        raise SystemExit("station: no station certificate here (station.py take-cert)")
    text = json.dumps({"purpose": PURPOSE, "fleet": _fleet_of(cert), "time": int(time.time()),
                       "nonce": secrets.token_urlsafe(18), "units": units, "worker": worker}).encode()

    def u(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).decode().rstrip("=")
    return ".".join((u(text), u(key.sign(text, ec.ECDSA(hashes.SHA256()))),
                     u(cert.public_bytes(serialization.Encoding.DER))))


def _door(base: str):
    """The page: TLS checked against the fleet's CA, the station's certificate shown. The host's door: the key."""
    if not base.lower().startswith("https://"):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import gs as gs_tool                                       # the host's key: only to the host's loopback
        return None, gs_tool.key_for(base, gs_tool.host_key())
    d = fleet_dir()
    ca = os.environ.get("THEIA_GS_CA") or str(d / "ca.crt")
    if not os.path.isfile(ca):
        raise SystemExit(f"station: {ca} is missing: the fleet's CA certificate, a public file the fleet owner gives")
    ctx = ssl.create_default_context(cafile=ca)
    ctx.verify_flags |= ssl.VERIFY_X509_STRICT
    ctx.load_cert_chain(str(d / "station.crt"), str(d / "station.key"))
    return ctx, ""


def provision(unit: str, address: str, worker: str, user: str, role: str, runtime: str | None,
              place: dict | None = None) -> dict:
    base = os.environ.get("GS", "").rstrip("/")
    if not base:
        raise SystemExit("station: set GS to the ground station's page (https://...)")
    ctx, key = _door(base)
    body = {"name": unit, "address": address, "user": user, "role": role, "run": run_word([unit], worker)}
    if runtime:
        body["runtime_version"] = runtime
    if place:
        body.update(place)
    req = urllib.request.Request(f"{base}/api/rigs", data=json.dumps(body).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("X-GS-Key", key)
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=60) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read() or b"{}").get("detail")
        except ValueError:
            detail = None
        raise SystemExit(f"station: the ground station refused ({e.code}): {detail or e.reason}") from None
    except urllib.error.URLError as e:
        raise SystemExit(f"station: the ground station at {base} did not answer: {e.reason}") from None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="station.py", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("request", help="the station's key (once) and a certificate request for NAME").add_argument("name")
    sub.add_parser("take-cert", help="keep the station's certificate (standard input)")
    w = sub.add_parser("run", help="a run this station signs for these units, written to a file (0600)")
    w.add_argument("units", nargs="+")
    w.add_argument("--worker", required=True, help="who stands at the station, for the register")
    w.add_argument("--out", required=True, type=Path, help="the file to write the run to; it must not exist yet")
    p = sub.add_parser("provision", help="provision a board with a run this station signs for it")
    p.add_argument("unit")
    p.add_argument("address")
    p.add_argument("--worker", required=True, help="who stands at the station, for the register")
    p.add_argument("--user", default="debian")
    p.add_argument("--role", default="master", choices=("master", "zonal"))
    p.add_argument("--runtime", default=None)
    p.add_argument("--vehicle", type=int, help="one of several boards of a vehicle: its number, 1 to 9999")
    p.add_argument("--number", type=int, help="the board's number in the vehicle: 0 is the master")
    p.add_argument("--link", help="the network interface that leads to the vehicle's other boards")
    a = ap.parse_args(argv)
    if a.cmd == "request":
        sys.stdout.write(request(a.name))
    elif a.cmd == "take-cert":
        print(take_cert(sys.stdin.read()))
    elif a.cmd == "run":
        try:
            _write_private(a.out, run_word(a.units, a.worker).encode())
        except FileExistsError:
            raise SystemExit(f"station: {a.out} exists; a run is written to a new file only") from None
        print(f"a run for {', '.join(a.units)} written to {a.out}: good for an hour, a secret until then")
    else:
        given = [x is not None for x in (getattr(a, "vehicle", None), getattr(a, "number", None), getattr(a, "link", None))]
        if any(given) and not all(given):
            ap.error("one of several boards of a vehicle: --vehicle, --number and --link, all three")
        place = ({"tipc_netid": a.vehicle, "machine_instance": a.number, "tipc_bearer": a.link} if all(given) else None)
        role = a.role if place is None else ("master" if a.number == 0 else "zonal")
        out = provision(a.unit, a.address, a.worker, a.user, role, a.runtime, place)
        print(f"provisioning {out.get('rig', a.unit)}: run {out.get('run_id', '?')} started (VPN: {out.get('vpn', '?')}); "
              "a person follows it on the page")
    return 0


if __name__ == "__main__":
    sys.exit(main())
