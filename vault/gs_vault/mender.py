"""The update tool's own signing (mender-artifact) and OpenSSL's check: the one place the vault calls them.

The release signature over an update is made by `mender-artifact sign`, never by code of ours. What it signs is
the update's manifest; the tool reads no payload (measured: steps/step4-finding.md), so the signer gives it a
SKELETON of the update: version, manifest and header.tar.gz, always these three, in this order, under these
names, never names a caller gives. The manifest.sig it writes there is byte for byte the whole file's.

`mender-artifact validate` refuses any skeleton (the payload is missing, whatever the key), so the signer's own
check of what it gives is `openssl dgst -sha256 -verify` with the fleet's public release key over the manifest.
A whole file is checked by `validate` where it is: release-sign.py and spare-sign, before anything is written.

The key is a file for now (the owner's decision for the station); the call is built here and only here, so that
a key held by PKCS#11 later (--key-pkcs11) changes this module alone.
"""
from __future__ import annotations

import base64
import binascii
import io
import os
import subprocess
import tarfile
import tempfile
from pathlib import Path

from .store import Refused

SKELETON = ("version", "manifest", "header.tar.gz")      # the order of an update file, without its payload
TIMEOUT_S = 120


def tool() -> str:
    """mender-artifact: the one copied into the vault's image from the pinned update tool, or GS_MENDER_ARTIFACT."""
    return os.environ.get("GS_MENDER_ARTIFACT", "mender-artifact")


def _run(args: list[str], what: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, timeout=TIMEOUT_S, env={"PATH": os.environ.get("PATH", ""),
                                                                               "OPENSSL_CONF": "/dev/null"})
    except FileNotFoundError:
        raise Refused(f"{what} is not here ({args[0]}): nothing is signed", 503) from None
    except subprocess.TimeoutExpired:
        raise Refused(f"{what} did not finish in {TIMEOUT_S} s: nothing is signed", 503) from None


def version() -> str:
    """The update tool's version line, as `mender-artifact --version` says it."""
    return _run([tool(), "--version"], "the update tool").stdout.decode(errors="replace").strip()


def _skeleton(parts: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as t:
        for name in SKELETON:
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(parts[name]), 0o644, 0
            t.addfile(info, io.BytesIO(parts[name]))
    return out.getvalue()


def sign_manifest(key_file: Path, version_file: bytes, manifest: bytes, header: bytes) -> bytes:
    """manifest.sig, as `mender-artifact sign` writes it (base64 text), for an update of these three parts. The
    temporary folder is the signer's own and is gone afterwards, whatever happened."""
    with tempfile.TemporaryDirectory(prefix="gs-vault-sign-") as d:
        skel, signed = Path(d) / "skeleton.mender", Path(d) / "signed.mender"
        skel.write_bytes(_skeleton({"version": version_file, "manifest": manifest, "header.tar.gz": header}))
        r = _run([tool(), "sign", "-k", str(key_file), str(skel), "-o", str(signed)], "the update tool")
        if r.returncode != 0 or not signed.is_file():
            raise Refused("the update tool did not sign: " + r.stderr.decode(errors="replace").strip()[-300:], 500)
        with tarfile.open(signed, "r:") as t:
            names = t.getnames()
            if names != ["version", "manifest", "manifest.sig", "header.tar.gz"]:
                raise Refused(f"the update tool wrote {names}, not the skeleton with manifest.sig: nothing is given", 500)
            if t.extractfile("manifest").read() != manifest:
                raise Refused("the update tool changed the manifest: nothing is given", 500)
            return t.extractfile("manifest.sig").read()


def _der_int(n: int) -> bytes:
    b = n.to_bytes((n.bit_length() + 8) // 8 or 1, "big")
    return b"\x02" + bytes([len(b)]) + b


def _openssl_form(raw: bytes, ecdsa: bool) -> bytes:
    """What openssl reads: RSA's signature as it is; ECDSA's r||s (the update tool's form) laid into DER."""
    if not ecdsa:
        return raw
    if len(raw) != 64:
        raise Refused("the signature is not an ECDSA P-256 signature (r and s, 64 bytes)", 500)
    body = _der_int(int.from_bytes(raw[:32], "big")) + _der_int(int.from_bytes(raw[32:], "big"))
    return b"\x30" + bytes([len(body)]) + body


def holds(public_pem: bytes, manifest: bytes, manifest_sig: bytes, ecdsa: bool) -> bool:
    """openssl's word: manifest.sig is the signature over this manifest of the key whose public half this is."""
    try:
        raw = base64.b64decode(manifest_sig.strip(), validate=True)
    except (binascii.Error, ValueError):
        return False
    try:
        sig = _openssl_form(raw, ecdsa)
    except Refused:
        return False
    with tempfile.TemporaryDirectory(prefix="gs-vault-check-") as d:
        (Path(d) / "pub.pem").write_bytes(public_pem)
        (Path(d) / "sig").write_bytes(sig)
        (Path(d) / "manifest").write_bytes(manifest)
        r = _run(["openssl", "dgst", "-sha256", "-verify", f"{d}/pub.pem", "-signature", f"{d}/sig", f"{d}/manifest"],
                 "openssl")
    return r.returncode == 0 and b"Verified OK" in r.stdout


def sign_file(key_file: Path, src: Path, out: Path) -> None:
    """A whole update file signed by the update tool (spare-sign, at the host)."""
    r = _run([tool(), "sign", "-k", str(key_file), str(src), "-o", str(out)], "the update tool")
    if r.returncode != 0 or not out.is_file():
        out.unlink(missing_ok=True)
        raise Refused("the update tool did not sign: " + r.stderr.decode(errors="replace").strip()[-300:], 500)


def validate(public_file: Path, update: Path) -> tuple[bool, str]:
    """The update tool's own check of a whole file: the signature over the manifest, then every part against it."""
    r = _run([tool(), "validate", "-k", str(public_file), str(update)], "the update tool")
    said = (r.stdout + r.stderr).decode(errors="replace").strip().splitlines()
    return r.returncode == 0, (said[-1] if said else "")
