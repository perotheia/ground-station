"""An update file (a Mender artifact): reading its manifest, checking the file against it, and writing the
signature into it. Python's own library only, and no key: the release tool on a person's machine
(tools/release-sign.py) and the fleet owner's command for the spare key (gs_vault/spare.py) both use this
one file, so both check an update the same way before anything is signed.

    version, manifest, [manifest.sig], header.tar.gz, data/0000.tar.gz, ...     (a plain tar, in this order)

The manifest is a line per part, `<sha256>  <name>`; the update client verifies the signature over it and
then every part against it. So a signature over the manifest stands for exactly this file's parts.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
from pathlib import Path


class NotAnUpdate(ValueError):
    """The file is no unsigned update, or is not what its manifest says."""


def read_update(path: Path) -> tuple[bytes, str]:
    """The manifest of an update file and the update's name. Every part of the file is checked against the
    manifest first: what is signed is the checksum of exactly this file's parts."""
    try:
        return _read_update(path)
    except NotAnUpdate:
        raise
    except (tarfile.TarError, OSError, EOFError, KeyError, AttributeError, TypeError, ValueError) as e:
        raise NotAnUpdate(f"{path} is not an update file that can be read: {type(e).__name__}: {e}") from None


def _read_update(path: Path) -> tuple[bytes, str]:
    try:
        tar = tarfile.open(path, "r:")
    except (tarfile.TarError, OSError) as e:
        raise NotAnUpdate(f"{path} is not an update file (a tar with version, manifest, header.tar.gz, data): {e}")
    with tar:
        names = tar.getnames()
        if "manifest.sig" in names:
            raise NotAnUpdate(f"{path} is signed already (it has manifest.sig); this tool signs an unsigned update")
        if names[:2] != ["version", "manifest"] or "header.tar.gz" not in names:
            raise NotAnUpdate(f"{path} is not an update file: it starts with {names[:3]}, not with version, manifest")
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
                    raise NotAnUpdate(f"{path}: the part {name} is not what the manifest says (the file is damaged or changed)")
                seen.add(name)
        missing = sorted(set(want) - seen)
        if missing:
            raise NotAnUpdate(f"{path}: the manifest names parts that the file does not have: {', '.join(missing[:5])}")
    if not artifact:
        raise NotAnUpdate(f"{path}: the header names no update (artifact_name)")
    return manifest, artifact



def read_header(path: Path) -> bytes:
    """The file's header.tar.gz as it is (read_update has checked it against the manifest)."""
    with tarfile.open(path, "r:") as tar:
        return tar.extractfile("header.tar.gz").read()


def read_version(path: Path) -> bytes:
    """The file's version part as it is (read_update has checked it against the manifest)."""
    with tarfile.open(path, "r:") as tar:
        return tar.extractfile("version").read()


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
