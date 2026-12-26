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
  3. the ground station carries the text, your signature and the manifest to the signer, which checks them and
     answers with the release signature over the manifest;
  4. the tool checks that signature with the fleet's public release key and writes the file again with
     `manifest.sig` after `manifest`. Nothing else of the file is changed.

No private key of the fleet reaches this tool, and the file itself does not travel: only its manifest does.

Env: GS_API (default https://localhost:8088) and the door's files, as tools/gs.py;
     THEIA_PERSON  your name as the fleet owner listed it;      THEIA_FLEET  the fleet (default: remembered
     by tools/operator-cert.sh);      THEIA_SSH_KEY  your SSH key (default ~/.ssh/id_ed25519, id_ecdsa, id_rsa).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import secrets
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gs as door  # noqa: E402  (tools/gs.py: the two doors of the ground station)

PURPOSE = "release-signature"


def die(msg: str) -> None:
    raise SystemExit(f"release-sign: {msg}")


def read_update(path: Path) -> tuple[bytes, str]:
    """The manifest of an update file and the update's name. Every part of the file is checked against the
    manifest first: what is signed is the checksum of exactly this file's parts."""
    try:
        tar = tarfile.open(path, "r:")
    except (tarfile.TarError, OSError) as e:
        die(f"{path} is not an update file (a tar with version, manifest, header.tar.gz, data): {e}")
    with tar:
        names = tar.getnames()
        if "manifest.sig" in names:
            die(f"{path} is signed already (it has manifest.sig); this tool signs an unsigned update")
        if names[:2] != ["version", "manifest"] or "header.tar.gz" not in names:
            die(f"{path} is not an update file: it starts with {names[:3]}, not with version, manifest")
        manifest = tar.extractfile("manifest").read()
        want = {}
        for line in manifest.decode("ascii", "replace").splitlines():
            digest, _, name = line.partition("  ")
            want[name] = digest
        artifact = ""
        seen = set()
        for member in tar.getmembers():
            if member.name in ("manifest", "manifest-augment", "header-augment.tar.gz") or not member.isfile():
                continue          # (the augmented parts are outside the signature, by the update format)
            f = tar.extractfile(member)
            if member.name == "header.tar.gz":
                blob = f.read()
                got = {"header.tar.gz": hashlib.sha256(blob).hexdigest()}
                with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as h:
                    info = json.load(h.extractfile("header-info"))
                    artifact = (info.get("artifact_provides") or {}).get("artifact_name") or info.get("artifact_name") or ""
            elif member.name.startswith("data/") and member.name.endswith((".tar.gz", ".tar", ".tar.xz", ".tar.zst")):
                # a payload: the manifest lists the files inside it, as data/NNNN/<file>
                index = member.name.split("/")[1].split(".")[0]
                got = {}
                with tarfile.open(fileobj=f, mode="r|*") as payload:
                    for inner in payload:
                        if inner.isfile():
                            h = hashlib.sha256()
                            src = payload.extractfile(inner)
                            while chunk := src.read(1 << 20):
                                h.update(chunk)
                            got[f"data/{index}/{inner.name}"] = h.hexdigest()
            else:
                h = hashlib.sha256()
                while chunk := f.read(1 << 20):
                    h.update(chunk)
                got = {member.name: h.hexdigest()}
            for name, digest in got.items():
                if want.get(name) != digest:
                    die(f"{path}: the part {name} is not what the manifest says (the file is damaged or changed)")
                seen.add(name)
        missing = sorted(set(want) - seen)
        if missing:
            die(f"{path}: the manifest names parts that the file does not have: {', '.join(missing[:5])}")
    if not artifact:
        die(f"{path}: the header names no update (artifact_name)")
    return manifest, artifact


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


def ssh_sign(text: str) -> str:
    r = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", ssh_key(), "-n", f"theia-vault-{PURPOSE}"],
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


def write_signed(src: Path, out: Path, manifest_sig: bytes) -> None:
    """The same file with manifest.sig after manifest; every other part as it was, in its order."""
    tmp = out.with_name(out.name + ".signing")
    try:
        with tarfile.open(src, "r:") as old, tarfile.open(tmp, "w", format=tarfile.USTAR_FORMAT) as new:
            for member in old.getmembers():
                new.addfile(member, old.extractfile(member) if member.isfile() else None)
                if member.name == "manifest":
                    info = tarfile.TarInfo("manifest.sig")
                    info.size, info.mode, info.mtime = len(manifest_sig), 0o644, member.mtime
                    new.addfile(info, io.BytesIO(manifest_sig))
        os.replace(tmp, out)
    finally:
        if tmp.exists():
            tmp.unlink()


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
    manifest, artifact = read_update(a.file)
    digest = hashlib.sha256(manifest).hexdigest()
    text = json.dumps({"purpose": PURPOSE, "fleet": fleet, "time": int(time.time()), "nonce": secrets.token_urlsafe(24),
                       "name": person, "artifact": artifact, "manifest_sha256": digest})
    print(f"release-sign: {artifact} for the fleet {fleet}: manifest sha256 {digest}; signing as {person}", file=sys.stderr)
    client = door._client(a)
    answer = client._req("POST", "/pki/release-signature",
                         {"text": text, "signature": ssh_sign(text), "manifest": base64.b64encode(manifest).decode()},
                         fleet=fleet)
    if answer.get("manifest_sha256") != digest or answer.get("fleet") != fleet:
        die("the signer answered for another manifest or fleet: nothing was written")
    sig = check_signature(manifest, answer)
    write_signed(a.file, a.out or a.file, sig)
    if a.pubkey_out:
        a.pubkey_out.write_text(answer["public_key_pem"])
    print(f"release-sign: signed with the release key of {fleet} ({answer['algorithm']}, key sha256 "
          f"{answer['key_sha256'][:16]}...): {a.out or a.file}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
