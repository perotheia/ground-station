"""Bound to the fleet (step 2, lines 16 and 17).

A person reaches the API through the page of ONE fleet: the page's block asks the signer whose certificate was
shown and tells the API the fleet and the name (web/fleet-server.conf.in). What that person changes is bound to
that fleet: a unit of another fleet's register is not theirs to deploy to, accept, tag, reject or remove, and
they do not see it in the lists. And for everybody, the host's own tools and the station's own threads
included: the ground station SERVES a board only while its entry in the register says `active`.

The binding is made where a change LEAVES the API, not route by route: the three clients below are the only
ways to the update server, to colony and to the station's store, and each of their changing calls asks here
first. A new route cannot forget it, because it has no other way out. (The depot's assets are one fleet's each:
their client is made for ONE fleet, the one `the_fleet` answers, and reaches no other; assetstore.py.)

    serve       a deployment, accepting a device, a provisioning or orchestrate run: the unit must be active
                (a unit that is in no register yet may be BROUGHT IN: at the host, or by a person of the
                station's first fleet, whose unit it becomes; until work item G4a makes this a station's command)
    note        a tag, a group, a reject, a removal, calling a run off: bound to the caller's fleet; the state
                does not matter (a revoked unit must still be rejected and removed)
    station     what the station keeps once for all fleets (the catalog, distributions, rollout plans, pins,
                an artifact's upload): a person of the station's first fleet, or the host

The register is asked from the signer at every check (`GET /v1/units`), never remembered: a revoke holds from
the next call on. When the signer does not answer, nothing is served (closed when in doubt). Before the move,
when the vault has no fleet, there is no register to ask and no page to come through: the host's calls pass.
"""
from __future__ import annotations

import functools
import hashlib
import json
import threading
from contextvars import ContextVar
from dataclasses import dataclass

from fastapi import HTTPException, Request

from . import stationrun, vault_client


@dataclass(frozen=True)
class Caller:
    fleet: str
    name: str
    role: str = "operator"


# What the page lets in, and where: a person with the role operator everywhere but at the calls that
# provision; a station at those calls and nowhere else. nginx decides it first (web/fleet-server.conf.in);
# it is decided here again, because this is where the call is carried out. The two calls: a board reachable
# from the ground station, provisioned by colony's play (POST /api/rigs); and a unit's certificate for a pack
# that the station prepares itself (POST /api/pki/board-certificate, the security model's P6).
PAGE_ROLES = ("operator", "station", "release", "tool")
# `release` and `tool` come by no certificate but by a signed deed at the depot, which the signer checked for these two calls
# and no other (web/fleet-server.conf.in, /asset-deed/*).
DEED_CALLS = (("POST", "/api/asset-deed/store"), ("POST", "/api/asset-deed/state"))
STATIONS_CALLS = (("POST", "/api/rigs"), ("POST", "/api/pki/board-certificate"), ("POST", "/api/pki/update-key"))


# The person a request came for, by the page. None: the host's door (the fleet owner's tools, colony's play)
# or a thread of the station itself.
CALLER: ContextVar[Caller | None] = ContextVar("gs_caller", default=None)
NOT_YOURS = "not a unit of your fleet"
NOT_SERVED = "in no fleet's register: the ground station does not serve it"
NO_UPDATE_KEY = ("the register holds no update key for it: a station's run enters the unit's key first "
                 "(POST /api/pki/update-key); until then the update server is told nothing of it and accepts nothing")
NOT_ITS_KEY = ("this key is not the unit's update key in the register: nothing is accepted, and a pending key stays "
               "pending for a person to look at (a known unit's key changes only by its renewal at a station)")
STATION = ("this is kept once for the whole station (the catalog, a plan, a pin): a person of the station's first "
           "fleet changes it, or the fleet owner at the host")


class Refused(HTTPException):
    """403, with a reason per unit."""

    def __init__(self, why: dict[str, str] | str):
        self.why = why if isinstance(why, dict) else {}
        text = why if isinstance(why, str) else "; ".join(f"{u}: {w}" for u, w in sorted(why.items()))
        super().__init__(status_code=403, detail=f"bound to the fleet: {text}")


# A route that wraps every error of a client into its own answer (502 "create deployment: ...") would hide
# that the call was REFUSED. So a refusal is also noted for the request, and the application answers 403 with
# its words when the route ended in another error (app.py). An answer that is no error is left as it is.
NOTED: ContextVar[dict | None] = ContextVar("gs_refusal", default=None)


def _noted(e: "Refused") -> "Refused":
    note = NOTED.get()
    if note is not None:
        note.setdefault("refused", e.detail)
    return e


async def who(request: Request) -> None:
    """Runs before every route (app.py): who this call is for. The page's block names the fleet and the
    person after the signer checked the certificate; these headers are set by nginx on every call it passes
    and a caller's own are overwritten there."""
    if request.headers.get("x-gs-door", "") == "page":
        fleet = request.headers.get("x-gs-fleet", "")
        if not fleet:
            raise Refused("the page did not say for which fleet this call is")
        role = request.headers.get("x-gs-role", "")
        if role not in PAGE_ROLES:
            raise Refused("the page did not say with which role this call comes (operator, or a station)")
        if role == "station" and (request.method, request.url.path.rstrip("/")) not in STATIONS_CALLS:
            raise Refused("a station's certificate opens the calls that provision a board (POST /api/rigs; for a "
                          "pack it prepares POST /api/pki/board-certificate and POST /api/pki/update-key); everything "
                          "else of the page is for a person's")
        if (role in ("release", "tool")) != ((request.method, request.url.path.rstrip("/")) in DEED_CALLS):
            raise Refused("a signed deed at the depot opens its own two calls, and they are opened by nothing else")
        CALLER.set(Caller(fleet, request.headers.get("x-gs-caller", ""), role))
    else:
        CALLER.set(None)
    RUN.set(None)
    NOTED.set(getattr(request.state, "fleet_refusal", None))


def register() -> dict | None:
    """The register of every fleet, from the signer, now. None: the vault has no fleet (before the move)."""
    r = vault_client.ask("GET", "/v1/units")
    if not r.get("fleets"):
        return None
    return {"default": r.get("default"), "fleets": r["fleets"], "units": {u["unit"]: u for u in r["units"]}}


# The station's run that this request showed and the signer took (station_run below): the unit it is for.
RUN: ContextVar[dict | None] = ContextVar("gs_run", default=None)
NOT_A_STATION = ("provisioning is a station's deed: a person's certificate does not provision a board. At the "
                 "station: tools/station.py provision <unit> <address> (the page shows the command)")


def station_run(run: str, unit: str) -> dict:
    """Is this call a station's, for this unit? The signer says (it checks the station's certificate, its
    signature, the hour, the units, and whether the unit may get a certificate now); nothing is given yet.
    By the page the call must also have come with THAT station's certificate, into its own fleet's block.
    Refuses with the signer's words; otherwise the run counts for this unit for the rest of the request."""
    c = CALLER.get()
    if c is not None and c.role != "station":
        raise _noted(Refused(NOT_A_STATION))
    info = vault_client.ask("POST", "/v1/provision-run", {**stationrun.unpack(run), "device_id": unit},
                            in_fleet=c.fleet if c else None)
    if c is not None and (c.name != info["station"] or c.fleet != info["fleet"]):
        raise _noted(Refused("this run was signed by another station than the one whose certificate opened the door"))
    RUN.set({"unit": unit, "fleet": info["fleet"], "station": info["station"]})
    return info


def _run_is_for(unit: str, c: Caller | None) -> bool:
    r = RUN.get()
    return bool(r) and r["unit"] == unit and (c is None or c.fleet == r["fleet"])


def check(units, *, serve: bool, new_ok: bool = False) -> None:
    """Refuses (403) unless every unit named may be touched by this caller in this way. `new_ok`: a unit that
    is in no register yet passes at the host's door, and by the page for the station whose run names it."""
    reg = register()
    if reg is None:
        return
    c, bad = CALLER.get(), {}
    for u in units:
        e = reg["units"].get(u) if u else None
        name = u or "(a device without a name)"
        if e is None:
            if u and new_ok and (c is None or _run_is_for(u, c)):
                continue                               # (a device without a name is never a unit)
            if c is not None:
                bad[name] = NOT_YOURS
            elif serve:
                bad[name] = NOT_SERVED
        elif c is not None and e.get("fleet") != c.fleet:
            bad[name] = NOT_YOURS                      # (the same words as for no unit at all: it tells nothing)
        elif serve and e.get("state") != "active":
            bad[name] = "revoked: the ground station serves it nothing"
    if bad:
        raise _noted(Refused(bad))


def update_key_is(unit: str | None, pubkey_pem: str | None) -> None:
    """Refuses (403) unless this public key is the unit's update key that a station's run entered into the
    register. The update server is told of a unit (preauthorize) and accepts one only with that key: whoever
    learns a unit's id and offers their own key gets nothing (revisor's ruling (b), the nuc test of 26 Dec)."""
    reg = register()
    if reg is None:
        return                                         # (a vault without fleets: see check(), before the move)
    name = unit or "(a device without a name)"
    want = ((reg["units"].get(unit) or {}).get("public_keys") or {}).get("update") if unit else None
    if not want:
        raise _noted(Refused({name: NO_UPDATE_KEY}))
    from .runlog import key_der
    der = key_der(pubkey_pem)
    if der is None or hashlib.sha256(der).hexdigest() != want:
        raise _noted(Refused({name: NOT_ITS_KEY}))


def station() -> None:
    """For what the station keeps once for all fleets."""
    c = CALLER.get()
    if c is None:
        return
    reg = register()
    if reg is not None and c.fleet != reg["default"]:
        raise _noted(Refused(STATION))


def the_fleet(named: str = "") -> str:
    """The ONE fleet whose own things this call is for (the depot's assets, assetstore.py). By the page it is the
    person's, whatever they name; at the host's door the one the caller names, or the station's first."""
    c, reg = CALLER.get(), register()
    fleet = c.fleet if c is not None else named or (reg or {}).get("default") or ""
    if reg is None or not fleet:
        raise HTTPException(status_code=503, detail="no fleet is in the vault yet: a depot is a fleet's")
    if fleet not in reg["fleets"]:
        raise HTTPException(status_code=404, detail=f"this station has no fleet {fleet!r}")
    return fleet


def mine(units) -> set[str]:
    """Of these units, the ones this caller sees: all for the host; for a person, their fleet's."""
    c = CALLER.get()
    if c is None:
        return set(units)
    reg = register()
    if reg is None:
        return set()
    return {u for u in units if u and (reg["units"].get(u) or {}).get("fleet") == c.fleet}


# ── the update server (fleet/fleet.py's Mender client) ─────────────────────────────────────────────────────

_inside = threading.local()


def _bound(fn):
    """A changing method that asked: its own requests to the server pass."""
    @functools.wraps(fn)
    def wrapper(self, *a, **k):
        depth = getattr(_inside, "n", 0)
        _inside.n = depth + 1
        try:
            return fn(self, *a, **k)
        finally:
            _inside.n = depth
    return wrapper


# What a person may read of the update server without a unit of theirs being named: the station's catalog
# (artifacts) and the list of deployments. Named, and nothing else: a read added later is shut for a person
# until it is bound below or written here (theia's review of sec/G8).
STATION_READS = ("list_artifacts",)
NOT_BOUND_READS = ("the list of deployments (GET .../deployments?...): each row names no device",)


def _ids_of_rows(rows) -> list[str]:
    return [str(r.get("id")) for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict) and r.get("id")]


def _target_ids(dep: dict) -> list[str]:
    """The device ids a deployment was created for (its filter's `id $in` term), as the routes read them."""
    for t in ((dep.get("filter") or {}).get("terms") or []) if isinstance(dep, dict) else []:
        if t.get("attribute") == "id" and isinstance(t.get("value"), list):
            return [str(v) for v in t["value"]]
    return []


def bound_mender(cls):
    """The update server's client, bound: every changing call asks `check` for the units it names, the lists
    show a person their fleet's devices only, a read that names a device or a deployment asks for a unit of
    theirs, and a request that comes from no bound method is not sent: a change for nobody, a read for no
    person (so a method added later is shut until it is bound here)."""
    class Bound(cls):
        def _units(self, ids) -> list[str | None]:
            known = {a.get("id"): (a.get("identity_data") or {}).get("device_id") for a in super().auth_devices()}
            return [known.get(i) for i in ids]

        def _req(self, method, path, *a, **k):
            if getattr(_inside, "n", 0):
                return super()._req(method, path, *a, **k)
            if method.upper() not in ("GET", "HEAD"):
                raise _noted(Refused("a change at the update server that is not bound to a fleet is not sent"))
            if CALLER.get() is None:
                return super()._req(method, path, *a, **k)
            # a person, by a route that reads the server straight: only what is named here
            bare = path.split("?")[0].rstrip("/")
            art, dep = getattr(self, "art", "\0"), getattr(self, "dep", "\0")
            if bare == art or bare.startswith(art + "/") or bare == dep:
                return super()._req(method, path, *a, **k)          # the catalog; the list of deployments
            if bare.startswith(dep + "/") and bare.endswith("/devices") or bare.endswith("/devices/list"):
                dep_id = bare[len(dep) + 1:].split("/")[0]
                st, data, hdrs = super()._req(method, path, *a, **k)
                if st != 200:
                    return st, data, hdrs
                rows = self._mine_of(dep_id, json.loads(data or b"[]"))
                return st, json.dumps(rows).encode(), hdrs
            raise _noted(Refused("a read of the update server that is not bound to a fleet is not sent for a person"))

        def _mine_of(self, dep_id, rows) -> list:
            """A deployment's rows that are this person's; refused when the deployment has none of theirs."""
            ids = _ids_of_rows(rows)
            unit = dict(zip(ids, self._units(ids)))
            seen = mine(unit.values())
            if ids and not seen:
                raise _noted(Refused({f"deployment {dep_id}": NOT_YOURS}))
            return [r for r in rows if unit.get(str(r.get("id"))) in seen]

        def _dep_is_mine(self, dep_id) -> None:
            """A deployment is a person's to read when a device of it (or one it was made for) is a unit of
            theirs. None known yet: refused (closed when in doubt)."""
            if CALLER.get() is None:
                return
            ids = _ids_of_rows(super().deployment_devices(dep_id)) or _target_ids(super().deployment_status(dep_id))
            if not mine(u for u in self._units(ids) if u):
                raise _noted(Refused({f"deployment {dep_id}": NOT_YOURS}))

        # reads that name a deployment or a device
        @_bound
        def deployment_devices(self, dep_id, *a, **k):
            rows = super().deployment_devices(dep_id, *a, **k)
            return rows if CALLER.get() is None else self._mine_of(dep_id, rows)

        @_bound
        def deployment_status(self, dep_id, *a, **k):
            self._dep_is_mine(dep_id)
            return super().deployment_status(dep_id, *a, **k)

        @_bound
        def deployment_statistics(self, dep_id, *a, **k):
            self._dep_is_mine(dep_id)
            return super().deployment_statistics(dep_id, *a, **k)

        @_bound
        def deployment_device_log(self, dep_id, device_id, *a, **k):
            if CALLER.get() is not None:
                check(self._units([device_id]), serve=False)
            return super().deployment_device_log(dep_id, device_id, *a, **k)

        @_bound
        def find_by_identity(self, ident, *a, **k):
            d = super().find_by_identity(ident, *a, **k)
            if d is None or CALLER.get() is None:
                return d
            return d if mine([(d.get("identity_data") or {}).get("device_id")]) else None

        @_bound
        def find_by_mac(self, mac, *a, **k):
            return self.find_by_identity(mac)

        @_bound
        def device_ids_in_group(self, group, *a, **k):
            return [d.get("id") for d in self.devices(group)]

        @_bound
        def list_groups(self, *a, **k):
            groups = super().list_groups(*a, **k)
            if CALLER.get() is None:
                return groups
            theirs = {a.get("value") for d in self.devices() for a in (d.get("attributes") or [])
                      if isinstance(a, dict) and a.get("name") == "group"}
            return [g for g in groups if g in theirs]

        @_bound
        def list_artifacts(self, *a, **k):              # the station's catalog: everybody's to read
            return super().list_artifacts(*a, **k)

        @_bound
        def artifact_head(self, *a, **k):               # an update file's first parts, for the signature's check
            return super().artifact_head(*a, **k)

        # what a person sees
        @_bound
        def auth_devices(self):
            rows = super().auth_devices()
            if CALLER.get() is None:
                return rows
            seen = mine((r.get("identity_data") or {}).get("device_id") for r in rows)
            return [r for r in rows if (r.get("identity_data") or {}).get("device_id") in seen]

        @_bound
        def devices(self, *a, **k):
            rows = super().devices(*a, **k)
            if CALLER.get() is None:
                return rows
            ids = [r.get("id") for r in rows]
            unit = dict(zip(ids, self._units(ids)))
            seen = mine(unit.values())
            return [r for r in rows if unit.get(r.get("id")) in seen]

        # serve
        @_bound
        def create_deployment(self, name, artifact_name, devices, *a, **k):
            units = self._units(list(devices))
            check(units, serve=True)
            reg = register()
            if reg is not None:                          # (a vault without fleets: see check(), before the move)
                from .signedcheck import refuse_unsigned
                refuse_unsigned(self, artifact_name, {(reg["units"].get(u) or {}).get("fleet") for u in units if u})
            return super().create_deployment(name, artifact_name, devices, *a, **k)

        def _key_of_set(self, device_id, auth_set_id) -> str | None:
            """The public key of one auth set, as the update server holds it."""
            for d in super().auth_devices():
                if d.get("id") == device_id:
                    for s in d.get("auth_sets") or []:
                        if s.get("id") == auth_set_id:
                            return s.get("pubkey")
            return None

        @_bound
        def accept_device(self, device_id, auth_set_id, *a, **k):
            [unit] = self._units([device_id])
            check([unit], serve=True)
            update_key_is(unit, self._key_of_set(device_id, auth_set_id))
            return super().accept_device(device_id, auth_set_id, *a, **k)

        @_bound
        def set_auth_status(self, device_id, auth_set_id, status, *a, **k):
            [unit] = self._units([device_id])
            check([unit], serve=status != "rejected")
            if status != "rejected":                   # to accept (or preauthorize) a set is to take its key
                update_key_is(unit, self._key_of_set(device_id, auth_set_id))
            return super().set_auth_status(device_id, auth_set_id, status, *a, **k)

        @_bound
        def preauthorize(self, identity_data, pubkey=None, *a, **k):
            # The register first, then the update server: a unit is told to Mender only once it is in a
            # register and active (its board certificate entered it), and only with the update key that a
            # station's run entered for it: the caller's key passes only when it is that one.
            unit = (identity_data or {}).get("device_id")
            check([unit], serve=True)
            update_key_is(unit, pubkey)
            return super().preauthorize(identity_data, pubkey, *a, **k)

        # note
        @_bound
        def abort_deployment(self, dep_id, *a, **k):
            check(self._units([d.get("id") for d in super().deployment_devices(dep_id)]), serve=False)
            return super().abort_deployment(dep_id, *a, **k)

        # the station's
        @_bound
        def upload_artifact(self, *a, **k):
            station()
            return super().upload_artifact(*a, **k)

    def note(name, reads=False):
        @_bound
        def method(self, device_id, *a, **k):
            if not reads or CALLER.get() is not None:
                check(self._units([device_id]), serve=False)
            return getattr(super(Bound, self), name)(device_id, *a, **k)
        method.__name__ = name
        return method
    for name in ("set_tags", "assign_group", "remove_from_group", "decommission_device", "delete_auth_set", "purge_device"):
        if hasattr(cls, name):
            setattr(Bound, name, note(name))
    for name in ("get_tags", "device_deployment_history"):        # reads that name one device
        if hasattr(cls, name):
            setattr(Bound, name, note(name, reads=True))
    Bound.__name__ = f"Bound{cls.__name__}"
    return Bound


# ── colony's controller ────────────────────────────────────────────────────────────────────────────────────

def bound_colony(cls):
    """colony's client, bound: a rig there is a unit here, by its name."""
    class Bound(cls):
        def _req(self, method, path, *a, **k):
            if method.upper() not in ("GET", "HEAD") and not getattr(_inside, "n", 0):
                station()            # a call that names no unit (an address to look at, a key to read): the first fleet's
            return super()._req(method, path, *a, **k)

        def rigs(self, *a, **k):
            rows = super().rigs(*a, **k)
            seen = mine(r.get("name") for r in rows if isinstance(r, dict))
            return rows if CALLER.get() is None else [r for r in rows if isinstance(r, dict) and r.get("name") in seen]

        def deployments(self, *a, **k):
            rows = super().deployments(*a, **k)
            seen = mine(r.get("rig") for r in rows if isinstance(r, dict))
            return rows if CALLER.get() is None else [r for r in rows if isinstance(r, dict) and r.get("rig") in seen]

        def _rig_of(self, did: str) -> str | None:
            return next((r.get("rig") for r in super().deployments() if isinstance(r, dict) and r.get("id") == did), None)

        def deployment(self, did, *a, **k):
            if CALLER.get() is not None:
                check([self._rig_of(did)], serve=False)
            return super().deployment(did, *a, **k)

        def log(self, did, *a, **k):
            if CALLER.get() is not None:
                check([self._rig_of(did)], serve=False)
            return super().log(did, *a, **k)

        @_bound
        def create(self, rig, kind="orchestrate", *a, **k):
            if kind == "provision":
                # for everybody, the host's door and the station's own threads included: no play that gives
                # a board its certificate starts without a station's run for that unit, asked of the signer now
                station_run((k.get("secrets") or {}).get("provision_run", ""), rig)
            else:
                check([rig], serve=kind == "orchestrate")
            return super().create(rig, kind, *a, **k)

        @_bound
        def abort(self, did, *a, **k):
            check([self._rig_of(did)], serve=False)
            return super().abort(did, *a, **k)

        @_bound
        def prune(self, rig=None, *a, **k):
            if rig:
                check([rig], serve=False)
            else:
                station()
            return super().prune(rig, *a, **k)
    Bound.__name__ = f"Bound{cls.__name__}"
    return Bound


# ── the station's store ────────────────────────────────────────────────────────────────────────────────────

STORE_WRITES = ("save_distribution", "delete_distribution", "save_rollout", "delete_rollout", "set_pin", "delete_app",
                "set_runtime_pin", "delete_runtime")
STORE_UNIT_WRITES = ("put_verify_key", "delete_verify_key")       # a board's own key for updates: by the unit's name


def bound_store(cls):
    """The store's planes: what is kept once for the station is the first fleet's to change."""
    class Bound(cls):
        pass

    def of_the_station(name):
        def method(self, *a, **k):
            station()
            return getattr(super(Bound, self), name)(*a, **k)
        return method

    def of_a_unit(name):
        def method(self, device, *a, **k):
            check([device], serve=False)
            return getattr(super(Bound, self), name)(device, *a, **k)
        return method
    for name in STORE_WRITES:
        if hasattr(cls, name):
            setattr(Bound, name, of_the_station(name))
    for name in STORE_UNIT_WRITES:
        if hasattr(cls, name):
            setattr(Bound, name, of_a_unit(name))
    Bound.__name__ = f"Bound{cls.__name__}"
    return Bound
