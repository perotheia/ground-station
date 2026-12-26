"""The vault's files: fleets, their state, the log, and the memory of requests already used.

    <vault>/<fleet>/ca/ca.key, ca.crt          the fleet's certificate authority
    <vault>/<fleet>/release/release.key, .pub  the fleet's signing key for updates
    <vault>/<fleet>/people                     the people of the fleet (sec/G4)
    <vault>/<fleet>/register/units/<unit>.json one entry per board
    <vault>/<fleet>/log                        one line per signature given or refused, and per deed at the host
    <vault>/<fleet>/seen/                      requests already used, until they are too old to pass anyway
    <vault>/<fleet>/state.json                 what is shown of the fleet (keys in two places, the spare)
    <vault>/.default-fleet                     the fleet a caller means who names none (the first one made);
                                               the dot keeps it out of the fleets' own names
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

FLEET_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$")   # a DNS label: the page serves <fleet>.gs.fleet.theia
UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
AT_THE_HOST = "at the host"      # for whom a deed of vaultctl is logged: who was at the host cannot be known


def good_unit_name(name: str) -> bool:
    """Letters, digits, . _ - ; no dot at the end and no empty label: `name.` is the same DNS name as `name`,
    so a trailing dot would walk past every reserved name. The WHOLE text must be the name: a pattern's `$`
    also matches before a line end, and "fleet-gs" with a line break behind it is not the name fleet-gs."""
    return isinstance(name, str) and bool(UNIT_RE.fullmatch(name)) and not name.endswith(".") and ".." not in name


class Refused(Exception):
    """The signer's no, with its reason. `status` is what a route answers with."""

    def __init__(self, reason: str, status: int = 403):
        super().__init__(reason)
        self.reason, self.status = reason, status


def root() -> Path:
    p = Path(os.environ.get("GS_VAULT_DIR", "/security-vault"))
    if not p.is_dir():
        raise Refused(f"the security vault is not there ({p})", 503)
    return p


def good_fleet_name(fleet: str) -> str:
    if not isinstance(fleet, str) or not FLEET_RE.fullmatch(fleet):
        raise Refused("a fleet's name: small letters, digits and '-', 32 at most, no '-' at an end", 422)
    return fleet


def fleets() -> list[str]:
    return sorted(d.name for d in root().iterdir()
                  if d.is_dir() and FLEET_RE.fullmatch(d.name) and (d / "ca" / "ca.crt").exists())


def fleet_dir(fleet: str) -> Path:
    d = root() / good_fleet_name(fleet)
    if not (d / "ca" / "ca.crt").exists():
        raise Refused(f"no fleet {fleet!r} in the vault", 404)
    return d


def default_fleet() -> str | None:
    f = root() / ".default-fleet"
    name = f.read_text().strip() if f.exists() else ""
    return name if name in fleets() else None


def set_default_fleet_if_none(fleet: str) -> None:
    if default_fleet() is None:
        write_atomic(root() / ".default-fleet", (fleet + "\n").encode())


def write_private(path: Path, data: bytes) -> None:
    """A new file that only the vault's user reads. Never over a file that exists."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    sync_dir(path.parent)


def sync_dir(d: Path) -> None:
    """A new name in a folder is on the disk only when the folder itself is written."""
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_tree(d: Path) -> None:
    """Every file and folder under `d`, and `d`'s own entry in its parent: on the disk."""
    for p in sorted(d.rglob("*")):
        if p.is_dir():
            sync_dir(p)
        elif p.is_file():
            fd = os.open(p, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    sync_dir(d)
    sync_dir(d.parent)


def write_atomic(path: Path, data: bytes, mode: int = 0o600) -> None:
    tmp = path.with_name(path.name + ".new")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    sync_dir(path.parent)


def state(fleet: str) -> dict:
    f = fleet_dir(fleet) / "state.json"
    return json.loads(f.read_text()) if f.exists() else {}


def set_state(fleet: str, **changes) -> dict:
    s = {**state(fleet), **changes}
    write_atomic(fleet_dir(fleet) / "state.json", (json.dumps(s, indent=1, sort_keys=True) + "\n").encode())
    return s


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


UNKNOWN = "unknown"            # for whom a refusal is logged when the caller proved nothing
UNKNOWN_LINES_A_MINUTE = 30    # so many refusals for such callers are written in a minute, each kind once
_quiet: dict[str, dict] = {}
_quiet_lock = threading.Lock()


def _append(fleet: str, row: dict) -> None:
    fd = os.open(fleet_dir(fleet) / "log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def _held_back(fleet: str, what: str, reason: str, is_unknown_refusal: bool) -> bool:
    """A stranger can make the signer refuse as often as the page lets them ask, from as many addresses as
    they have. So that this cannot fill the fleet's log: of the refusals for callers who proved NOTHING, each
    kind (what was asked, the reason) is written once a minute and at most UNKNOWN_LINES_A_MINUTE lines in
    all; the others are counted, and the count is one line when the minute is over. Nothing that was given,
    and no refusal for a caller who proved who they are, is ever held back."""
    minute, place = int(now().timestamp() // 60), str(fleet_dir(fleet))       # (by its place: a vault, a fleet)
    with _quiet_lock:
        q = _quiet.get(place)
        if q is not None and q["minute"] != minute:
            if q["more"]:
                _append(fleet, {"time": now().isoformat(timespec="seconds"), "for": UNKNOWN, "result": "refused",
                                "what": "more refusals for callers who proved nothing, not written one by one",
                                "more": q["more"], "in_the_minute_from": dt.datetime.fromtimestamp(
                                    q["minute"] * 60, dt.timezone.utc).isoformat(timespec="seconds")})
            q = None
            _quiet.pop(place, None)
        if not is_unknown_refusal:
            return False
        if q is None:
            q = _quiet[place] = {"minute": minute, "seen": set(), "more": 0}
        if (what, reason) in q["seen"] or len(q["seen"]) >= UNKNOWN_LINES_A_MINUTE:
            q["more"] += 1
            return True
        q["seen"].add((what, reason))
        return False


def log(fleet: str, what: str, for_whom: str, given: bool, reason: str = "", **more) -> dict:
    """One line of the fleet's log: what was asked, for whom, when, and whether it was given; a refusal with
    its reason. Appended, never rewritten."""
    row = {"time": now().isoformat(timespec="seconds"), "what": what, "for": for_whom,
           "result": "given" if given else "refused", **({"reason": reason} if reason else {}), **more}
    if not _held_back(fleet, what, reason, not given and for_whom == UNKNOWN):
        _append(fleet, row)
    return row


def log_lines(fleet: str, last: int = 500) -> list[dict]:
    f = fleet_dir(fleet) / "log"
    rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()] if f.exists() else []
    return rows[-last:]


def once(fleet: str, nonce: str, keep_s: int) -> None:
    """A request passes once: its nonce is kept, on disk so that a restart does not forget, for as long as
    its time would still be taken."""
    d = fleet_dir(fleet) / "seen"
    d.mkdir(mode=0o700, exist_ok=True)
    t = time.time()
    for old in d.iterdir():
        try:
            if float(old.read_text() or 0) < t:
                old.unlink()
        except (OSError, ValueError):
            pass
    try:
        write_private(d / hashlib.sha256(nonce.encode()).hexdigest(), str(t + keep_s).encode())
    except FileExistsError:
        raise Refused("this request was used already: a signed request passes once") from None


def unit_file(fleet: str, unit: str) -> Path:
    if not good_unit_name(unit):
        raise Refused("a unit's name: letters, digits, . _ - (max 63), no dot at the end, no empty label", 422)
    d = fleet_dir(fleet) / "register" / "units"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d / (unit + ".json")


def unit(fleet: str, name: str) -> dict | None:
    f = unit_file(fleet, name)
    return json.loads(f.read_text()) if f.exists() else None


def units(fleet: str) -> list[dict]:
    d = fleet_dir(fleet) / "register" / "units"
    return [json.loads(f.read_text()) for f in sorted(d.glob("*.json"))] if d.is_dir() else []


def write_unit(fleet: str, entry: dict) -> None:
    write_atomic(unit_file(fleet, entry["unit"]), (json.dumps(entry, indent=1, sort_keys=True) + "\n").encode())
