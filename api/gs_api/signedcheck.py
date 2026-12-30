"""A production fleet is sent only updates signed by its own release key (revisor's ruling (a), 26 Dec).

Before the station creates a deployment, for every fleet of the units it is for that is not of kind development
(a fleet of no kind is under production's rules), each artifact of that name must hold with the fleet's release key
or its spare. The station reads only the head of the file from the update server (its first members: version,
manifest, manifest.sig, header.tar.gz, in this order, as an update file begins); the signer checks it with the
fleet's public keys (gs_vault.signer.artifact_signed). The signature covers the manifest, the manifest lists the
checksum of every other part, and the unit checks its payload against it. Closed when in doubt: a head that cannot
be read, parts out of that order or too large, no manifest.sig, or a signature that does not hold: 422, and nothing
is created at the update server. A development fleet is sent what its people choose (the unit still checks).

The answer is kept per fleet, artifact id and manifest checksum: an artifact at the update server does not change.
"""
from __future__ import annotations

import base64
import hashlib
import io
import tarfile

from fastapi import HTTPException

from . import vault_client

HEAD = ("version", "manifest", "manifest.sig", "header.tar.gz")
CAPS = {"version": 4096, "manifest": 65536, "manifest.sig": 4096, "header.tar.gz": 65536}
LIMIT = 262144                      # what is read of a file: its head, never its payload
_KEPT: dict[tuple[str, str, str], dict] = {}


class NotSigned(HTTPException):
    def __init__(self, text: str):
        super().__init__(status_code=422, detail=f"production fleet: {text}")


def head_parts(raw: bytes) -> dict[str, bytes]:
    """The first four members of an update file, exactly in an update's order; raises ValueError otherwise."""
    parts: dict[str, bytes] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r|") as t:
            for want in HEAD:
                m = t.next()
                if m is None:
                    raise ValueError(f"the file ends before its {want}")
                if m.name != want:
                    if want == "manifest.sig" and m.name == "header.tar.gz":
                        raise ValueError("it is not signed (no manifest.sig)")
                    raise ValueError(f"its parts are not an update's: {m.name!r} where {want!r} belongs")
                if not m.isfile() or m.size > CAPS[want]:
                    raise ValueError(f"its {want} is not a file of at most {CAPS[want] // 1024} KiB")
                parts[want] = t.extractfile(m).read()
    except (tarfile.TarError, EOFError, OSError) as e:
        raise ValueError(f"not an update file's head ({type(e).__name__})") from None
    return parts


def kinds() -> dict[str, str]:
    return {f["fleet"]: f.get("kind", "") for f in vault_client.ask("GET", "/v1/fleets").get("fleets", [])}


def ask_the_signer(fleet: str, artifact: str, parts: dict[str, bytes]) -> dict:
    """Does this head hold with the fleet's release key or its spare, and is it the head of the update of this name?"""
    return vault_client.ask("POST", "/v1/artifact-check", {
        "fleet": fleet, "artifact": artifact,
        **{n: base64.b64encode(parts[p]).decode() for n, p in (("version", "version"), ("manifest", "manifest"),
                                                               ("manifest_sig", "manifest.sig"), ("header", "header.tar.gz"))}})


def refuse_unsigned(m, artifact_name: str, fleets: set[str]) -> None:
    """Raises NotSigned unless every artifact named `artifact_name` holds with the release key (or the spare) of
    each fleet in `fleets` that is not of kind development. `m`: the update server's client, unbound."""
    if any(not f for f in fleets):                  # an entry without a fleet: closed when in doubt
        raise NotSigned("a unit of this deployment has no fleet in its register entry: nothing is sent unchecked")
    k = kinds()
    strict = sorted(f for f in fleets if k.get(f, "") != "development")
    if not strict:
        return
    arts = [a for a in m.list_artifacts() if a.get("name") == artifact_name]
    if not arts:
        raise NotSigned(f"no artifact {artifact_name!r} at the update server to check")
    for a in arts:
        try:
            parts = head_parts(m.artifact_head(a["id"], LIMIT))
        except ValueError as e:
            raise NotSigned(f"{artifact_name} ({a['id']}): {e}; fleet {', '.join(strict)} takes only updates "
                            "signed by its release key") from None
        except Exception as e:  # noqa: BLE001
            raise NotSigned(f"{artifact_name} ({a['id']}): the station could not read the file's head ({e}); "
                            "nothing is sent unchecked") from None
        msum = hashlib.sha256(parts["manifest"]).hexdigest()
        for f in strict:
            key = (f, a["id"], msum)
            if key not in _KEPT:
                try:
                    ans = ask_the_signer(f, artifact_name, parts)
                except HTTPException as e:
                    if e.status_code not in (403, 404, 413, 422):
                        raise                            # the signer away: 503, nothing is sent
                    raise NotSigned(f"{artifact_name}: {e.detail}") from None
                if not ans.get("holds"):
                    raise NotSigned(f"{artifact_name} is not signed by the release key of {f!r} or its spare")
                _KEPT[key] = ans
