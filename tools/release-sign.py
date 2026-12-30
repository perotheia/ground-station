#!/usr/bin/env python3
"""tools/release-sign.py — have an update signed with the fleet's release key.

    THEIA_PERSON=<your-name> THEIA_FLEET=<fleet> tools/release-sign.py FILE.mender [--out SIGNED.mender]

The release key is in the ground station's security vault and never leaves it. It signs an update only for a
person the fleet owner listed with the role `release`, who signs the update's checksum with their own SSH key.
This tool does that for one update file, as it is (an application package, a runtime, a ready bundle):

  1. it reads the file's `manifest` (the checksums of all its parts: what the update client verifies), checks
     every part of the file against it, and reads the update's name from its header;
  2. YOU sign a small text with your SSH key (ssh-keygen -Y sign; an agent or a hardware key works): the
     fleet, the update's name, the SHA-256 of that manifest, the time;
  3. the ground station carries the text, your signature, the manifest, the header and the version file to the
     signer, which checks them and has the update tool (mender-artifact) sign the update's manifest;
  4. the tool checks that signature with the fleet's public release key (openssl), lays `manifest.sig` after
     `manifest`, and has the update tool check the WHOLE signed file (`mender-artifact validate`: the
     signature, then every part against the manifest) before anything is written out.

No private key of the fleet reaches this tool, and the file itself does not travel: only its manifest, header and
version do. mender-artifact must be on PATH (or MENDER_ARTIFACT=its path): the update tool the boards trust.

At the page (https://) the request goes to its open place, POST /vault/release-signature: the page is
checked against the fleet's CA and no certificate of yours is asked (a build tool of a development fleet gets
none). At the host's door (http://127.0.0.1) it goes by the API, with the host's key, as tools/gs.py does.

Env: GS_API (default https://localhost:8088); THEIA_GS_CA, the fleet's CA certificate (default: the one
     tools/operator-cert.sh keeps); at the host's door, GS_API_KEY_FILE as tools/gs.py;
     THEIA_PERSON  your name as the fleet owner listed it;      THEIA_FLEET  the fleet (default: remembered
     by tools/operator-cert.sh);      THEIA_SSH_KEY  your SSH key (default ~/.ssh/id_ed25519, id_ecdsa, id_rsa).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gs as door  # noqa: E402  (tools/gs.py: the two doors of the ground station)

PURPOSE = "release-signature"


def die(msg: str) -> None:
    raise SystemExit(f"release-sign: {msg}")


def _update_file():
    """The one file that reads and writes an update (vault/gs_vault/update_file.py), loaded by its place in
    this repository: the signer's package itself is not needed on a person's machine."""
    import importlib.util
    f = Path(__file__).resolve().parents[1] / "vault" / "gs_vault" / "update_file.py"
    if not f.is_file():
        die(f"{f} is missing: this tool runs from the ground station's repository")
    spec = importlib.util.spec_from_file_location("update_file", f)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def ssh_key() -> str:
    key = os.environ.get("THEIA_SSH_KEY", "")
    if not key:
        key = next((str(p) for p in (Path.home() / ".ssh" / n for n in ("id_ed25519", "id_ecdsa", "id_rsa")) if p.is_file()), "")
    if not key or not os.path.isfile(key):
        die("no SSH key found: set THEIA_SSH_KEY to yours (the one the fleet owner listed for you)")
    return key


def fleet_name() -> str:
    d = Path(os.environ.get("THEIA_FLEET_DIR") or Path.home() / ".config" / "theia-fleet")
    fleet = os.environ.get("THEIA_FLEET") or ((d / "fleet").read_text().strip() if (d / "fleet").is_file() else "")
    if not fleet:
        die("which fleet? set THEIA_FLEET=<the fleet's name>")
    return fleet


def ssh_sign(text: str, purpose: str = PURPOSE) -> str:
    r = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", ssh_key(), "-n", f"theia-vault-{purpose}"],
                       input=text.encode(), capture_output=True)
    if r.returncode != 0:
        die("ssh-keygen could not sign with your key (a passphrase, an agent that does not hold it, a hardware "
            "key not touched?)")
    return r.stdout.decode()


def _der_int(n: int) -> bytes:
    b = n.to_bytes((n.bit_length() + 8) // 8 or 1, "big")
    return b"\x02" + bytes([len(b)]) + b


def check_signature(manifest: bytes, answer: dict) -> bytes:
    """The signer's answer, checked with the fleet's public release key by openssl, before anything is
    written. Returns the content of manifest.sig."""
    raw = base64.b64decode(answer["signature"], validate=True)
    if answer.get("algorithm") == "ecdsa-p256-sha256":          # the update tool's form (r and s) as openssl reads it
        if len(raw) != 64:
            die("the signer's answer is not an ECDSA P-256 signature")
        body = _der_int(int.from_bytes(raw[:32], "big")) + _der_int(int.from_bytes(raw[32:], "big"))
        sig = b"\x30" + bytes([len(body)]) + body
    else:
        sig = raw
    with tempfile.TemporaryDirectory(prefix="release-sign-") as d:
        (Path(d) / "pub.pem").write_text(answer["public_key_pem"])
        (Path(d) / "sig").write_bytes(sig)
        (Path(d) / "manifest").write_bytes(manifest)
        r = subprocess.run(["openssl", "dgst", "-sha256", "-verify", f"{d}/pub.pem", "-signature", f"{d}/sig",
                            f"{d}/manifest"], capture_output=True)
    if r.returncode != 0:
        die("the signature that came back does not verify with the fleet's public release key: nothing was written")
    return answer["signature"].encode()


def validate(pub: Path, signed: Path) -> None:
    """The update tool's own check of the whole signed file, as a board makes it: the signature over the manifest,
    then every part against it. A part changed after the approval is caught here, and nothing is written."""
    tool = os.environ.get("MENDER_ARTIFACT", "mender-artifact")
    try:
        r = subprocess.run([tool, "validate", "-k", str(pub), str(signed)], capture_output=True, timeout=3600)
    except FileNotFoundError:
        die(f"the update tool is not here ({tool}): set MENDER_ARTIFACT to mender-artifact's path; nothing was written")
    if r.returncode != 0:
        said = (r.stdout + r.stderr).decode(errors="replace").strip().splitlines()
        die(f"the update tool refuses the signed file ({said[-1] if said else r.returncode}): nothing was written")


def page_tls():
    """The page's side of a call at one of its open places: it is checked against the fleet's CA (a public file:
    THEIA_GS_CA, or the one tools/operator-cert.sh keeps); no certificate of the caller is shown."""
    import ssl
    d = Path(os.environ.get("THEIA_FLEET_DIR") or Path.home() / ".config" / "theia-fleet")
    ca = os.environ.get("THEIA_GS_CA") or str(d / "ca.crt")
    if not os.path.isfile(ca):
        die(f"{ca} is missing: set THEIA_GS_CA to the fleet's CA certificate (a public file the fleet owner gives)")
    ctx = ssl.create_default_context(cafile=ca)
    ctx.verify_flags |= ssl.VERIFY_X509_STRICT
    return ctx


def open_place(base: str, body: dict) -> dict:
    """POST /vault/release-signature at the page: the second open place, which hands the signed request to the
    signer and nothing else. No certificate of the caller is needed, so a build tool, which gets none, signs here
    too. The signer's answer is checked below in any case."""
    import urllib.error
    import urllib.request
    ctx = page_tls()
    req = urllib.request.Request(base.rstrip("/") + "/vault/release-signature", data=json.dumps(body).encode(),
                                 method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=60) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        try:
            detail = json.loads(detail).get("detail", detail)
        except json.JSONDecodeError:
            pass
        die(f"refused ({e.code}): {detail}")
    except urllib.error.URLError as e:
        die(f"cannot reach {base} ({e.reason}), or it is not the fleet's page (checked against the CA file, THEIA_GS_CA)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="release-sign.py", description="Have an update signed with the fleet's release key.")
    ap.add_argument("file", type=Path, help="the unsigned update (.mender)")
    ap.add_argument("--out", type=Path, help="where the signed update goes (default: in place of the file)")
    ap.add_argument("--pubkey-out", type=Path, help="also write the fleet's public release key here (PEM)")
    ap.add_argument("--api", help="the ground station (default $GS_API or https://localhost:8088)")
    a = ap.parse_args(argv)
    person = os.environ.get("THEIA_PERSON", "")
    if not person:
        die("who signs? set THEIA_PERSON=<your name as the fleet owner listed it>")
    fleet = fleet_name()
    update = _update_file()
    try:
        manifest, artifact = update.read_update(a.file)
    except update.NotAnUpdate as e:
        die(str(e))
    digest = hashlib.sha256(manifest).hexdigest()
    text = json.dumps({"purpose": PURPOSE, "fleet": fleet, "time": int(time.time()), "nonce": secrets.token_urlsafe(24),
                       "name": person, "artifact": artifact, "manifest_sha256": digest})
    print(f"release-sign: {artifact} for the fleet {fleet}: manifest sha256 {digest}; signing as {person}", file=sys.stderr)
    body = {"text": text, "signature": ssh_sign(text), "manifest": base64.b64encode(manifest).decode(),
            "header": base64.b64encode(update.read_header(a.file)).decode(),     # the name a board installs
            "version": base64.b64encode(update.read_version(a.file)).decode()}
    base = a.api or os.environ.get("GS_API", "https://localhost:8088")
    if base.lower().startswith("https://"):
        answer = open_place(base, body)                 # the page's open place: no certificate asked
    else:
        answer = door._client(a)._req("POST", "/pki/release-signature", body, fleet=fleet)   # the host's door
    if answer.get("manifest_sha256") != digest or answer.get("fleet") != fleet:
        die("the signer answered for another manifest or fleet: nothing was written")
    sig = check_signature(manifest, answer)
    out = a.out or a.file
    with tempfile.TemporaryDirectory(prefix="release-sign-", dir=str(out.resolve().parent)) as d:
        signed, pub = Path(d) / "signed.mender", Path(d) / "release.pem"
        update.write_signed(a.file, signed, sig)
        pub.write_text(answer["public_key_pem"])
        validate(pub, signed)
        os.replace(signed, out)
    if a.pubkey_out:
        a.pubkey_out.write_text(answer["public_key_pem"])
    print(f"release-sign: signed with the release key of {fleet} ({answer['algorithm']}, key sha256 "
          f"{answer['key_sha256'][:16]}...): {a.out or a.file}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
