"""Before anything is sent: does this artifact fit this machine? The station does not know what is inside each kind of update; the
one who makes that kind does. GS_CHECKS is a folder with one program per update type (`theia-x` for Mender's module `theia-x`):

    stdin   {"artifact": what Mender's server says of it, "device": {attribute: value, from Mender's inventory}}
    exit    0: it fits; anything else: it does not, or it could not be checked: nothing is sent, and stdout says why

Every deployment goes through mender_client(), so every way of the station to start one asks. A type without a program is not asked for.

GS_RECORDS is a file: the ids of the deployments that this station made, so that one made past it, straight at Mender's server, is seen.
"""
from __future__ import annotations

import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

LIMIT_S = 300


class Refused(Exception):
    """{device id: why}"""

    def __init__(self, why: dict[str, str]):
        self.why = why
        super().__init__("does not fit: " + "; ".join(f"{d}: {w}" for d, w in why.items()))


def program(kind: str | None) -> Path | None:
    folder = os.environ.get("GS_CHECKS", "")
    p = Path(folder) / kind if folder and kind and "/" not in kind and not kind.startswith(".") else None
    return p if p and p.is_file() else None


def attributes(device: dict) -> dict:
    """Mender's list of attributes as one dict; the machine's own words (inventory) before all others."""
    out: dict = {}
    for a in sorted(device.get("attributes") or [], key=lambda a: a.get("scope") == "inventory"):
        out[a["name"]] = a.get("value")
    return out


def _ask(p: Path, artifact: dict, device: dict) -> str | None:
    try:
        r = subprocess.run([str(p)], input=json.dumps({"artifact": artifact, "device": attributes(device)}), capture_output=True, text=True, timeout=LIMIT_S)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"could not be checked: {type(e).__name__}"
    return None if r.returncode == 0 else r.stdout.strip()[:2000] or f"could not be checked: the check ended with {r.returncode}"


def refusals(m, artifact_name: str, ids: list[str]) -> dict[str, str]:
    """{device id: why} of those that this artifact does not fit; {} when it fits all, or its type has no check."""
    if not os.environ.get("GS_CHECKS"):
        return {}
    todo = []
    for a in m.list_artifacts() or []:
        if a.get("name") == artifact_name:
            for u in a.get("updates") or []:
                if p := program((u.get("type_info") or {}).get("type")):
                    todo.append((p, a))
    if not todo:
        return {}
    known = {d.get("id"): d for d in m.devices()}

    def one(i: str) -> str | None:
        if i not in known:
            return "not in Mender's inventory"
        kinds = attributes(known[i]).get("device_type")
        kinds = {str(k) for k in (kinds if isinstance(kinds, list) else [kinds])}
        mine = [(p, a) for p, a in todo if kinds & set(a.get("device_types_compatible") or [])]
        if not mine:
            return f"it is a {', '.join(sorted(kinds))}, and {artifact_name} is for another"
        return next((w for p, a in mine if (w := _ask(p, a, known[i]))), None)
    with ThreadPoolExecutor(4) as pool:
        return {i: w for i, w in zip(ids, pool.map(one, ids)) if w}


def _records() -> Path | None:
    f = os.environ.get("GS_RECORDS", "")
    return Path(f) if f else None


def record(dep_id: str) -> None:
    if f := _records():
        with f.open("a") as out:
            out.write(f"{dep_id}\n")


def recorded() -> set[str] | None:
    """The ids of the deployments that this station made; None: it does not write them down."""
    f = _records()
    if not f:
        return None
    return set(f.read_text().split()) if f.exists() else set()


def guarded(cls):
    """The Mender client whose deployments are checked first and written down after."""
    class Guarded(cls):
        def create_deployment(self, name, artifact_name, devices, *a, **k):
            if why := refusals(self, artifact_name, list(devices)):
                raise Refused(why)
            dep_id = super().create_deployment(name, artifact_name, devices, *a, **k)
            record(dep_id)
            return dep_id
    return Guarded
