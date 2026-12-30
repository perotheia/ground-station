"""An asset's signed file, looked at before it is stored: whose it is, what it says, and that it is whole.

It is an update file (a Mender artifact) as signedcheck.py reads one for a deployment. Here the WHOLE file is at hand, so
beside its head every part is held against the manifest that the signature covers: a damaged upload is refused here, not
in every car. And nothing is in it but what the signature covers. For every fleet, a development fleet too.
"""
from __future__ import annotations

import hashlib
import io
import json
import tarfile
from typing import BinaryIO

from fastapi import HTTPException

from . import signedcheck
from .assetform import Kind, Signed, Wrong

PARTS = [*signedcheck.HEAD, "data/0000.tar.gz"]
SMALL = 65536


def _header(raw: bytes) -> tuple[str, str, dict]:
    """(the name it gives itself, its update type, its meta-data)."""
    said = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r|gz") as t:
        for m in t:
            if m.isfile() and m.size <= SMALL and m.name in ("header-info", "headers/0000/type-info", "headers/0000/meta-data"):
                said[m.name] = json.loads(t.extractfile(m).read() or b"null")
    info = said["header-info"]
    if len(info["payloads"]) != 1:
        raise Wrong("it has more than one payload")
    return info["artifact_provides"]["artifact_name"], said["headers/0000/type-info"]["type"], said.get("headers/0000/meta-data") or {}


def look(f: BinaryIO, fleet: str, kind: Kind, artifact: str) -> tuple[Signed, str]:
    """What the signed file says, and its manifest's checksum. Raises Wrong, or what the signer answered (503: away)."""
    f.seek(0)
    try:
        parts = signedcheck.head_parts(f.read(signedcheck.LIMIT))
        name, type_, meta = _header(parts["header.tar.gz"])
    except Wrong:
        raise
    except (ValueError, KeyError, TypeError, tarfile.TarError, EOFError, OSError) as e:
        why = str(e) if type(e) is ValueError else f"its header cannot be read ({type(e).__name__})"
        raise Wrong(f"the signed file is not one the depot takes: {why}") from None
    if name != artifact or type_ != kind.type:
        raise Wrong(f"the signed file is {name!r} of the type {type_!r}; such an asset's is {artifact!r} of the type {kind.type!r}")
    try:
        said = signedcheck.ask_the_signer(fleet, artifact, parts)
    except HTTPException as e:
        if e.status_code not in (403, 404, 413, 422):
            raise
        raise Wrong(f"{artifact}: {e.detail}") from None
    if not said.get("holds"):
        raise Wrong(f"{artifact} is not signed by the release key of {fleet!r} or its spare")
    try:
        small = _whole(f, parts, kind.wants)
    except (KeyError, tarfile.TarError, EOFError, OSError, ValueError) as e:
        raise Wrong(f"{artifact}: {e if isinstance(e, Wrong) else 'it cannot be read to its end'}") from None
    return Signed(name, type_, meta, small), hashlib.sha256(parts["manifest"]).hexdigest()


def _whole(f: BinaryIO, parts: dict[str, bytes], wants: str) -> dict[str, bytes]:
    """Every part held against the manifest; the payload's file `wants`, when it is small. (The version and the
    header the signer has held against it.)"""
    want = dict(reversed(line.split("  ", 1)) for line in parts["manifest"].decode("ascii").splitlines())
    seen, small = {"version", "header.tar.gz"}, {}
    f.seek(0)
    with tarfile.open(fileobj=f, mode="r:") as t:
        members = t.getmembers()
        if [m.name for m in members] != PARTS or not all(m.isfile() for m in members):
            raise Wrong("it has other parts than an update of one payload")
        with tarfile.open(fileobj=t.extractfile(members[-1]), mode="r|gz") as payload:
            for m in payload:
                if not m.isfile():
                    raise Wrong(f"its payload has {m.name!r}, which is no file")
                src, sha, kept = payload.extractfile(m), hashlib.sha256(), b""
                while piece := src.read(1 << 20):
                    sha.update(piece)
                    if m.name == wants and m.size <= SMALL:
                        kept += piece
                if want.get(f"data/0000/{m.name}") != sha.hexdigest():
                    raise Wrong(f"its {m.name} is not what its manifest says: the file is damaged or changed")
                seen.add(f"data/0000/{m.name}")
                if m.name == wants:
                    small[wants] = kept
    if seen != set(want):
        raise Wrong("its manifest names parts that it does not have")
    return small
