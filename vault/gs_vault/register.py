"""The register of a fleet's units, and the list of struck certificates (security model I3; step 2, line 16).

    <vault>/<fleet>/register/units/<unit>.json    unit, fleet, its public keys, vehicle, lifecycle, state
    <vault>/<fleet>/register/struck               serials of certificates the fleet owner struck

Only the signer writes it: when it gives a board's certificate, and by the fleet owner's commands at the host
(`vaultctl unit-revoke`, `unit-restore`, `strike`). Everybody else reads it through the signer. The ground
station serves a board only while its entry says `active`: the API asks before every call for a board, and
the signer itself gives a revoked unit nothing and lets its certificate in nowhere.

A unit is of ONE fleet: a name that is in one fleet's register is not entered into another's.
"""
from __future__ import annotations

import re

from . import store
from .store import AT_THE_HOST, Refused

STATES = ("active", "revoked")


def units(fleet: str | None = None) -> list[dict]:
    """The entries of one fleet, or of every fleet of the vault. Public things only."""
    return [u for f in ([fleet] if fleet else store.fleets()) for u in store.units(f)]


def fleet_of(unit: str) -> str | None:
    """The fleet whose register has this unit, whatever its state."""
    return next((f for f in store.fleets() if store.good_unit_name(unit) and store.unit(f, unit) is not None), None)


def active(fleet: str, unit: str) -> None:
    """Refuses unless the unit is in this fleet's register and active."""
    entry = store.unit(fleet, unit)
    if entry is None:
        raise Refused(f"{unit!r} is not a unit in the register of the fleet {fleet!r}")
    if entry.get("state") != "active":
        raise Refused(f"the unit {unit!r} is revoked")


def enter(fleet: str, unit: str, lifecycle: str, *, key_sha256: str, serial: str, not_after: str,
          run: dict | None = None, renewal: bool = False) -> dict:
    """A board got a certificate of this fleet: its entry is made, or its key and certificate are written
    anew. A revoked unit and a unit of another fleet get nothing; the caller asks `may_enter` first.
    The unit's UPDATE key (its key at the update server, `public_keys.update`) stays, but for a RENEWAL: a
    renewed unit's update key is entered again by a station's run (`enter_update_key`). That is the one way
    a known unit's update key changes (P12); the update server is never the place where it changes."""
    old = store.unit(fleet, unit) or {}
    keys = {"certificate": key_sha256}
    if not renewal and (old.get("public_keys") or {}).get("update"):
        keys["update"] = old["public_keys"]["update"]
    entry = {"unit": unit, "fleet": fleet, "public_keys": keys,
             "certificate_serial": serial, "certificate_not_after": not_after,
             "vehicle": old.get("vehicle"), "lifecycle": lifecycle, "state": "active",
             "since": old.get("since") or store.now().isoformat(timespec="seconds")}
    if run or old.get("run"):
        entry["run"] = run or old["run"]       # the station's run that gave this certificate: station, worker, use
    if "update" in keys and old.get("update_key_run"):
        entry["update_key_run"] = old["update_key_run"]
    store.write_unit(fleet, entry)
    return entry


def enter_update_key(fleet: str, unit: str, key_sha256: str, run: dict) -> tuple[dict, bool]:
    """The unit's update key, as a station's run brought it: entered once. The same key again changes
    nothing; another key for a unit that has one is refused (a renewal drops it first). (entry, entered now)"""
    active(fleet, unit)
    entry = store.unit(fleet, unit)
    had = (entry.get("public_keys") or {}).get("update")
    if had == key_sha256:
        return entry, False
    if had:
        raise Refused(f"the unit {unit!r} has an update key already, another one: a known unit's update key changes "
                      "only by its renewal at a station (a new board certificate for a new run), never by the update "
                      "server", 409)
    entry = {**entry, "public_keys": {**(entry.get("public_keys") or {}), "update": key_sha256}, "update_key_run": run}
    store.write_unit(fleet, entry)
    return entry, True


def may_enter(fleet: str, unit: str) -> None:
    other = fleet_of(unit)
    if other is not None and other != fleet:
        raise Refused("this name is a unit of another fleet; a unit is of one fleet")
    entry = store.unit(fleet, unit)
    if entry is not None and entry.get("state") != "active":
        raise Refused(f"the unit {unit!r} is revoked: it gets no certificate until the fleet owner restores it "
                      f"(vaultctl unit-restore {fleet} {unit})")


def _set_state(fleet: str, unit: str, state: str, what: str, why: str) -> dict:
    try:
        entry = store.unit(fleet, unit)
        if entry is None:
            raise Refused(f"{unit!r} is not a unit in the register of the fleet {fleet!r}", 404)
        if entry.get("state") == state:
            raise Refused(f"the unit {unit!r} is {state} already", 409)
    except Refused as e:
        store.log(fleet, what, AT_THE_HOST, False, e.reason, unit=unit)
        raise
    entry = {**entry, "state": state, "state_since": store.now().isoformat(timespec="seconds"), "state_why": why[:200]}
    entry.pop("update_server", None)                # what the update server did belongs to the state before
    store.write_unit(fleet, entry)
    store.log(fleet, what, AT_THE_HOST, True, unit=unit, **({"why": why[:200]} if why else {}))
    return entry


def revoke(fleet: str, unit: str, why: str = "") -> dict:
    """The fleet owner's deed: from now on the ground station serves this board nothing, the signer gives it
    nothing and lets its certificate in nowhere, and the API has it rejected at the update server."""
    return _set_state(fleet, unit, "revoked", "a unit is revoked", why)


def restore(fleet: str, unit: str, why: str = "") -> dict:
    """The fleet owner's deed: the unit is active again. At the update server it stays rejected until a
    person accepts it there again: the register does not do that by itself."""
    return _set_state(fleet, unit, "active", "a unit is restored", why)


def strike(fleet: str, serial: str, why: str = "", by: str = AT_THE_HOST) -> int:
    """The fleet owner's deed: a certificate is struck by its serial number. From the next call on, the page
    and the signer refuse it. The number is read as `struck` reads it; a line is only ever added."""
    what = "a certificate is struck"
    word = serial.strip().replace(":", "").lower().removeprefix("0x")
    try:
        if not re.fullmatch(r"[0-9a-f]{1,40}", word) or int(word, 16) == 0:
            raise Refused("a certificate's serial number: hexadecimal, as `vaultctl log` and openssl show it", 422)
    except Refused as e:
        store.log(fleet, what, by, False, e.reason)
        raise
    number = int(word, 16)
    f = store.fleet_dir(fleet) / "register" / "struck"
    words = " ".join(why.split())[:200]
    line = f"{number:x}  {store.now().isoformat(timespec='seconds')}  {words}".rstrip() + "\n"
    old = f.read_text() if f.exists() else ""
    store.write_atomic(f, (old + ("" if not old or old.endswith("\n") else "\n") + line).encode())
    store.log(fleet, what, by, True, serial=f"{number:x}", **({"why": words} if words else {}))
    return number
