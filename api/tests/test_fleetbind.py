"""Bound to the fleet (step 2, lines 16 and 17): a person of one fleet changes nothing of another's, sees
its own units only, and nobody is served a unit that is not active in a register.

The binding is at the three clients through which a change leaves the API. So the first tests take each
changing call of each client, for each kind of caller and each kind of unit, and look at what LEFT (the
stand-ins write down every changing request). The last tests go through the real application with the headers
the page's block sends."""
from __future__ import annotations

import contextlib
import copy
import inspect
import json
import re

import pytest

from conftest import KEY, make_artifact
from vaulthelp import REPO, a_vault

MAIN, SECOND = "main", "second"                       # main is the station's first fleet
UNITS = {"car-a1": MAIN, "car-a2": MAIN, "car-gone": MAIN, "car-b1": SECOND}      # car-gone is revoked
STRAY = "car-stray"                                   # at the update server, in no register


def _id(unit: str) -> str:
    return f"id-{unit}"


@pytest.fixture
def register(tmp_path, monkeypatch):
    # development fleets: what is tried here is the binding; a production fleet's signature rule: test_signed.py
    a_vault(tmp_path, monkeypatch, fleets=(MAIN, SECOND), kind="development")
    from gs_vault import register as reg
    for unit, fleet in UNITS.items():
        reg.enter(fleet, unit, "enrolled", key_sha256="0" * 64, serial="1", not_after="2027-01-01T00:00:00+00:00")
        reg.enter_update_key(fleet, unit, _key_sum(unit), {"station": "station-of-the-test"})   # as a station's run does
    reg.revoke(MAIN, "car-gone")
    return reg


_KEYS: dict[str, str] = {}


def update_pem(unit: str) -> str:
    """Each unit's update key (its public half, as the update server holds it), the same through a test run."""
    if unit not in _KEYS:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        _KEYS[unit] = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return _KEYS[unit]


def _key_sum(unit: str) -> str:
    import hashlib
    from gs_api.runlog import key_der
    return hashlib.sha256(key_der(update_pem(unit))).hexdigest()


@contextlib.contextmanager
def person(fleet: str | None, name: str = "a-person", role: str = "operator"):
    """The caller of what happens inside: a person by the page of a fleet (or, with the role station, a
    station by its one call); None: the host, or the station itself. No run was shown yet."""
    from gs_api import fleetbind
    token = fleetbind.CALLER.set(fleetbind.Caller(fleet, name, role) if fleet else None)
    run = fleetbind.RUN.set(None)
    try:
        yield
    finally:
        fleetbind.CALLER.reset(token)
        fleetbind.RUN.reset(run)


CALLERS = {"a person of main": MAIN, "a person of second": SECOND, "the host": None}


class Server:
    """The update server's client as fleet/fleet.py has it, in miniature: every change is a request, and so
    is every read (`read` writes down which reads went out)."""
    dep, art = "/deployments", "/artifacts"

    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        names = [*UNITS, STRAY]
        self.auth = [{"id": _id(u), "identity_data": {"device_id": u}, "status": "accepted",
                      "auth_sets": [{"id": f"set-{u}", "status": "accepted", "identity_data": {"device_id": u},
                                     "pubkey": update_pem(u)}]} for u in names]
        self.auth.append({"id": "id-mac-only", "identity_data": {"mac": "02:00:00:00:00:01"}, "status": "accepted", "auth_sets": []})
        self.deps = {f"dep-{u}": [_id(u)] for u in names}

    def _req(self, method, path, **_k):
        if method != "GET":
            self.sent.append((method, path))
            return 200, b"[]", {}
        self.read.append(path)
        if path.startswith("/deployments/") and path.endswith("/devices"):
            return 200, json.dumps([{"id": i, "status": "success"} for i in self.deps.get(path.split("/")[2], [])]).encode(), {}
        return 200, b"[]", {}

    read: list = []

    # reads, as the real client has them: each one a request
    def deployment_status(self, dep_id):
        self._req("GET", f"/deployments/{dep_id}")
        return {"id": dep_id, "filter": {"terms": [{"attribute": "id", "value": self.deps.get(dep_id, [])}]}}

    def deployment_statistics(self, dep_id):
        self._req("GET", f"/deployments/{dep_id}/statistics")
        return {"success": len(self.deps.get(dep_id, []))}

    def deployment_device_log(self, dep_id, device_id):
        self._req("GET", f"/deployments/{dep_id}/devices/{device_id}/log")
        return f"the log of {device_id}"

    def device_deployment_history(self, device_id):
        self._req("GET", f"/deployments/devices/{device_id}/history")
        return [{"id": "dep"}]

    def get_tags(self, device_id):
        self._req("GET", f"/inventory/{device_id}/tags")
        return {"name": device_id}

    def find_by_identity(self, ident):           # (a client may search its own way, not through auth_devices)
        return next((copy.deepcopy(d) for d in self.auth if (d.get("identity_data") or {}).get("device_id") == ident), None)

    def find_by_mac(self, mac):
        return self.find_by_identity(mac)

    def device_ids_in_group(self, group):
        return [d["id"] for d in self.devices(group)]

    def list_groups(self):
        return ["group-a", "group-b"]

    def list_artifacts(self):
        self._req("GET", "/artifacts")
        return [{"name": "an-update"}]

    def auth_devices(self):
        return copy.deepcopy(self.auth)

    def devices(self, group=None):
        rows = [{"id": a["id"], "attributes": [{"name": "group", "value": self.group_of(a["id"]), "scope": "system"}]}
                for a in self.auth]
        return [r for r in rows if group is None or r["attributes"][0]["value"] == group]

    @staticmethod
    def group_of(device_id):
        return "group-b" if device_id == _id("car-b1") else "group-a"

    def deployment_devices(self, dep_id):
        return [{"id": i} for i in self.deps.get(dep_id, [])]

    def create_deployment(self, name, artifact_name, devices):
        return self._req("POST", f"/deployments?{','.join(devices)}")

    def abort_deployment(self, dep_id):
        return self._req("PUT", f"/deployments/{dep_id}/status")

    def accept_device(self, device_id, auth_set_id):
        return self._req("PUT", f"/devauth/{device_id}/auth/{auth_set_id}/status")

    def set_auth_status(self, device_id, auth_set_id, status):
        for d in self.auth:
            for a in d["auth_sets"]:
                if d["id"] == device_id and a["id"] == auth_set_id:
                    a["status"] = status
        return self._req("PUT", f"/devauth/{device_id}/auth/{auth_set_id}/status={status}")

    def preauthorize(self, identity_data, pubkey):
        return self._req("POST", f"/devauth?{identity_data.get('device_id')}")

    def decommission_device(self, device_id):
        return self._req("DELETE", f"/devauth/{device_id}")

    def delete_auth_set(self, device_id, auth_set_id):
        return self._req("DELETE", f"/devauth/{device_id}/auth/{auth_set_id}")

    def purge_device(self, device_id):
        return self.delete_auth_set(device_id, "x"), self.decommission_device(device_id)

    def assign_group(self, device_id, group):
        return self._req("PUT", f"/inventory/{device_id}/group")

    def remove_from_group(self, device_id, group):
        return self._req("DELETE", f"/inventory/{device_id}/group/{group}")

    def set_tags(self, device_id, tags, *, replace=False):
        return self._req("PUT" if replace else "PATCH", f"/inventory/{device_id}/tags")

    def upload_artifact(self, mender_file, description=""):
        return self._req("POST", "/artifacts")

    def added_later(self, device_id):                         # a method nobody bound
        return self._req("DELETE", f"/something-new/{device_id}")


@pytest.fixture
def server(register):
    from gs_api import fleetbind
    return fleetbind.bound_mender(Server)()


SERVE = {"create_deployment": lambda m, i: m.create_deployment("n", "artifact", [i]),
         "create_deployment with one of mine beside it": lambda m, i: m.create_deployment("n", "artifact", [_id("car-b1"), i, _id("car-a1")]),
         "accept_device": lambda m, i: m.accept_device(i, "set-" + i.removeprefix("id-")),
         "set_auth_status accepted": lambda m, i: m.set_auth_status(i, "set-" + i.removeprefix("id-"), "accepted")}
NOTE = {"abort_deployment": lambda m, i: m.abort_deployment("dep-" + i.removeprefix("id-")),
        "set_auth_status rejected": lambda m, i: m.set_auth_status(i, "s", "rejected"),
        "decommission_device": lambda m, i: m.decommission_device(i),
        "delete_auth_set": lambda m, i: m.delete_auth_set(i, "s"),
        "purge_device": lambda m, i: m.purge_device(i),
        "assign_group": lambda m, i: m.assign_group(i, "g"),
        "remove_from_group": lambda m, i: m.remove_from_group(i, "g"),
        "set_tags": lambda m, i: m.set_tags(i, {"name": "x"}),
        "set_tags replace": lambda m, i: m.set_tags(i, {"name": "x"}, replace=True)}


def _allowed(kind: str, caller_fleet: str | None, unit: str, call: str = "") -> bool:
    fleet = UNITS.get(unit)                                   # None: in no register
    if "one of mine beside it" in call:                       # car-a1 and car-b1 ride along: never one fleet's
        return caller_fleet is None and fleet is not None and unit != "car-gone"
    if caller_fleet is not None and fleet != caller_fleet:
        return False                                          # a person: their fleet's units only
    if kind == "serve":
        return fleet is not None and unit != "car-gone"       # everybody: active in a register
    return True                                               # a note: the host also on what is in no register


@pytest.mark.parametrize("who", CALLERS)
def test_every_changing_call_at_the_update_server_is_bound(server, who):
    from gs_api import fleetbind
    for kind, calls in (("serve", SERVE), ("note", NOTE)):
        for call, do in calls.items():
            for unit in [*UNITS, STRAY]:
                server.sent.clear()
                with person(CALLERS[who]):
                    try:
                        do(server, _id(unit))
                        went = True
                    except fleetbind.Refused as e:
                        went = False
                        assert e.status_code == 403
                want = _allowed(kind, CALLERS[who], unit, call)
                assert went == want, f"{who}: {call} on {unit}: {'sent' if went else 'refused'}"
                assert bool(server.sent) == want, f"{who}: {call} on {unit}: left the API: {server.sent}"


def test_the_update_server_is_told_a_unit_only_once_it_is_in_a_register(server):
    """Since sec/G4a a board comes into a fleet by a station's run, which enters it into the register. The update
    server is told of a unit (preauthorize) only after that: a unit in no register is refused for everybody, the
    host's door included (until the nuc test of 26 December the host could preauthorize any device id). A
    person by the page tells it of no unit of another fleet."""
    from gs_api import fleetbind
    for who, fleet in CALLERS.items():
        for unit, want in [("car-new", False),                               # in no register yet: nobody
                           ("car-a1", fleet in (None, MAIN)),                # there already, active: its own fleet, the host
                           ("car-b1", fleet in (None, SECOND)),
                           ("car-gone", False),                              # revoked: nobody
                           (None, False)]:                                   # a device without a name
            server.sent.clear()
            with person(fleet):
                try:
                    server.preauthorize({"device_id": unit} if unit else {"mac": "02:00:00:00:00:09"},
                                        update_pem(unit or "car-new"))
                    went = True
                except fleetbind.Refused:
                    went = False
            assert went == want and bool(server.sent) == want, f"{who}: preauthorize {unit}"


def test_a_person_sees_their_fleets_devices_only(server):
    def seen(rows):
        return sorted(r["id"].removeprefix("id-") for r in rows)
    with person(MAIN):
        assert seen(server.auth_devices()) == seen(server.devices()) == ["car-a1", "car-a2", "car-gone"]
    with person(SECOND):
        assert seen(server.auth_devices()) == seen(server.devices()) == ["car-b1"]
    with person("no-such-fleet"):
        assert server.auth_devices() == [] and server.devices() == []
    with person(None):
        assert seen(server.auth_devices()) == seen(server.devices()) == ["car-a1", "car-a2", "car-b1", "car-gone", "car-stray", "mac-only"]


def test_a_change_that_no_bound_method_sends_is_not_sent(server):
    """A method added to the client later is shut until it is bound: for everybody."""
    from gs_api import fleetbind
    for fleet in CALLERS.values():
        with person(fleet), pytest.raises(fleetbind.Refused, match="not bound to a fleet"):
            server.added_later(_id("car-a1"))
        with person(fleet), pytest.raises(fleetbind.Refused):
            server._req("POST", "/deployments")
    assert server.sent == []
    with person(SECOND):
        assert server._req("GET", "/deployments?per_page=100")[0] == 200     # the list of deployments: named, not bound
        assert server._req("GET", "/artifacts/an-update")[0] == 200          # the catalog: the station's


@pytest.mark.parametrize("who", CALLERS)
def test_every_read_that_names_a_device_or_a_deployment_is_bound(server, who):
    """theia's review of sec/G8: a person reads of a device or a deployment only what is a unit of their fleet,
    whatever its state; the host reads all. For a person nothing of another fleet's goes out at all, but for
    what tells whose a device is (the lists)."""
    from gs_api import fleetbind
    fleet = CALLERS[who]
    reads = {"get_tags": lambda m, u: m.get_tags(_id(u)),
             "device_deployment_history": lambda m, u: m.device_deployment_history(_id(u)),
             "deployment_device_log": lambda m, u: m.deployment_device_log(f"dep-{u}", _id(u)),
             "deployment_status": lambda m, u: m.deployment_status(f"dep-{u}"),
             "deployment_statistics": lambda m, u: m.deployment_statistics(f"dep-{u}"),
             "deployment_devices": lambda m, u: m.deployment_devices(f"dep-{u}"),
             "a route reading a deployment's devices straight": lambda m, u: m._req("GET", f"/deployments/dep-{u}/devices")}
    for read, do in reads.items():
        for unit in [*UNITS, STRAY]:
            theirs = fleet is None or UNITS.get(unit) == fleet
            server.read.clear()
            with person(fleet):
                try:
                    got = do(server, unit)
                    went = True
                except fleetbind.Refused as e:
                    went = False
                    assert e.status_code == 403
            assert went == theirs, f"{who}: {read} of {unit}"
            assert not [p for p in server.read if f"id-{unit}/" in p or p.endswith(f"id-{unit}") or f"/dep-{unit}/devices/" in p
                        or p.endswith("/log") or p.endswith("/tags") or p.endswith("/history")] or theirs, (who, read, unit, server.read)
            if went and read in ("deployment_devices",):
                assert [r["id"] for r in got] == [_id(unit)]
    # a deployment of the host's for two fleets: a person sees their own row of it, not the other's
    server.deps["dep-both"] = [_id("car-a1"), _id("car-b1")]
    with person(fleet):
        rows = server.deployment_devices("dep-both")
        raw = json.loads(server._req("GET", "/deployments/dep-both/devices")[1])
    want = {None: ["car-a1", "car-b1"], MAIN: ["car-a1"], SECOND: ["car-b1"]}[fleet]
    assert [r["id"].removeprefix("id-") for r in rows] == [r["id"].removeprefix("id-") for r in raw] == want
    # found by name, groups: nothing that is not theirs
    with person(fleet):
        for unit in [*UNITS, STRAY]:
            found = server.find_by_identity(unit)
            assert (found is not None) == (fleet is None or UNITS.get(unit) == fleet), (who, unit)
            assert (server.find_by_mac(unit) is not None) == (found is not None)
        groups = server.list_groups()
        in_a = server.device_ids_in_group("group-a")
    assert groups == {None: ["group-a", "group-b"], MAIN: ["group-a"], SECOND: ["group-b"]}[fleet]
    assert sorted(i.removeprefix("id-") for i in in_a) == sorted(
        u for u in [*UNITS, STRAY, "mac-only"] if u != "car-b1" and (fleet is None or UNITS.get(u) == fleet))
    # what a person reads that names no unit: the catalog
    with person(fleet):
        assert server.list_artifacts() == [{"name": "an-update"}]


def test_a_read_that_no_bound_method_sends_is_not_sent_for_a_person(server):
    from gs_api import fleetbind
    for path in ("/inventory/id-car-a1/tags", "/deployments/devices/id-car-a1/history", "/devauth/id-car-a1",
                 "/deployments/dep-car-a1", "/deployments/dep-car-a1/statistics", "/deployments/dep-car-a1/devices/id-car-a1/log",
                 "/something-new"):
        for fleet in (MAIN, SECOND):
            server.read.clear()
            with person(fleet), pytest.raises(fleetbind.Refused, match="read of the update server"):
                server._req("GET", path)
            assert server.read == []
        with person(None):
            assert server._req("GET", path)[0] == 200                  # the host reads what it reads


def test_every_reading_method_of_the_real_client_is_bound_or_the_stations():
    """Counted from the tree: each public method of fleet/fleet.py's Mender is bound (a change, a read that
    names a device or a deployment, a list that is filtered) or is the station's own read. A read added later
    fails here, and in the field its request is refused for a person until it is named."""
    from gs_api import clients, fleetbind
    bound = fleetbind.bound_mender(clients.Mender)
    public = [n for n, _ in inspect.getmembers(clients.Mender, inspect.isfunction) if not n.startswith("_")]
    assert len(public) >= 20, public
    loose = [n for n in public if n not in vars(bound)]
    assert not loose, f"methods of the update server's client that are not bound: {loose}"
    assert set(fleetbind.STATION_READS) <= set(public)


def test_every_changing_method_of_the_real_client_is_bound():
    """Counted from the tree: each method of fleet/fleet.py's Mender that sends something else than a GET
    has a bound method of its name. A new one fails here before it is shut in the field."""
    from gs_api import clients, fleetbind
    bound = fleetbind.bound_mender(clients.Mender)
    changing = []
    for name, fn in inspect.getmembers(clients.Mender, inspect.isfunction):
        if name != "_req" and re.search(r'_req\(\s*"(POST|PUT|PATCH|DELETE)"', inspect.getsource(fn)):
            changing.append(name)
    assert len(changing) >= 10, changing
    not_bound = [n for n in changing if n not in vars(bound)]
    assert not not_bound, f"changing methods of the update server's client that are not bound: {not_bound}"
    made = clients.mender_client(type("S", (), {"mender_server": "https://x", "mender_token": "t", "mender_insecure": False,
                                                 "mender_flavor": "oss"})())
    assert type(made).__name__ == "BoundGuarded" and all(n in vars(type(made)) for n in changing)


def test_the_station_upload_is_the_first_fleets(server):
    from gs_api import fleetbind
    for who, fleet in CALLERS.items():
        server.sent.clear()
        with person(fleet):
            if fleet == SECOND:
                with pytest.raises(fleetbind.Refused, match="kept once for the whole station"):
                    server.upload_artifact("f")
            else:
                server.upload_artifact("f")
        assert bool(server.sent) == (fleet != SECOND), who


# ── colony's controller ────────────────────────────────────────────────────────────────────────────────────

class Controller:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        self.runs = [{"id": f"run-{u}", "rig": u, "kind": "orchestrate"} for u in [*UNITS, STRAY]]

    def _req(self, method, path, body=None, timeout=10.0):
        if method != "GET":
            self.sent.append((method, path))
        return 200, b"{}"

    def rigs(self):
        return [{"name": u} for u in [*UNITS, STRAY]]

    def deployments(self):
        return copy.deepcopy(self.runs)

    def deployment(self, did):
        return next(r for r in self.runs if r["id"] == did)

    def log(self, did):
        return f"the log of {did}"

    def create(self, rig, kind="orchestrate", schedule=None, name=None, host=None, extra=None, secrets=None):
        return self._req("POST", f"/deployments?{kind}:{rig}")

    def abort(self, did):
        return self._req("POST", f"/deployments/{did}/abort")

    def prune(self, rig=None, finished_only=True):
        return self._req("DELETE", f"/deployments?{rig}")


@pytest.fixture
def controller(register):
    from gs_api import fleetbind
    return fleetbind.bound_colony(Controller)()


@pytest.mark.parametrize("who", CALLERS)
def test_every_run_at_colony_is_bound(controller, who):
    from gs_api import fleetbind
    fleet = CALLERS[who]
    calls = {"orchestrate": ("serve", lambda c, u: c.create(u, "orchestrate")),
             "cleanup": ("note", lambda c, u: c.create(u, "cleanup")),
             "abort": ("note", lambda c, u: c.abort(f"run-{u}")),
             "prune": ("note", lambda c, u: c.prune(u))}
    for call, (kind, do) in calls.items():
        for unit in [*UNITS, STRAY]:
            controller.sent.clear()
            with person(fleet):
                try:
                    do(controller, unit)
                    went = True
                except fleetbind.Refused:
                    went = False
            want = _allowed(kind, fleet, unit)
            assert went == want and bool(controller.sent) == want, f"{who}: {call} on {unit}"
    # A PROVISION gives a board its certificate, so it is a station's deed: without a station's run nothing
    # starts, for a person and at the host alike; a word that is no run starts nothing either.
    from fastapi import HTTPException
    from conftest import A_RUN
    from vaulthelp import a_station, run_word
    for unit in ("car-new", "car-a1", "car-b1"):
        for secrets in (None, {}, {"vpn_authkey": "k"}, {"provision_run": ""}, {"provision_run": A_RUN},
                        {"provision_run": "not-a-run"}):
            controller.sent.clear()
            with person(fleet), pytest.raises(HTTPException) as e:
                controller.create(unit, "provision", secrets=secrets)
            assert e.value.status_code in (403, 422) and controller.sent == [], f"{who}: provision {unit} with {secrets}"
    # with a station's run for the unit, asked of the signer: at the host it starts for a new unit and for an
    # active one of the run's fleet; never for a revoked one, another fleet's, or a unit the run does not name.
    # A person's certificate starts none even with a good run in hand.
    for run_fleet in (MAIN, SECOND):
        for unit, good in [("car-new", True), ("car-a1", run_fleet == MAIN), ("car-b1", run_fleet == SECOND), ("car-gone", False)]:
            controller.sent.clear()
            with person(fleet):
                try:
                    controller.create(unit, "provision", secrets={"provision_run": run_word([unit], run_fleet)})
                    went = True
                except HTTPException:
                    went = False
            want = good and fleet is None
            assert went == want and bool(controller.sent) == want, f"{who}: provision {unit} by a run of {run_fleet}"
        controller.sent.clear()
        with person(fleet), pytest.raises(HTTPException):
            controller.create("car-new", "provision", secrets={"provision_run": run_word(["car-other"], run_fleet)})
        assert controller.sent == []
    # by the page: the station whose certificate opened the door, with its own run, in its own fleet's block
    for run_fleet in (MAIN, SECOND):
        a_station(run_fleet, f"station-{run_fleet}")
        mine = run_word(["car-new"], run_fleet, station=a_station(run_fleet, f"station-{run_fleet}"))
        for caller_fleet, name, want in ((run_fleet, f"station-{run_fleet}", True), (run_fleet, "another-station", False),
                                         (MAIN if run_fleet == SECOND else SECOND, f"station-{run_fleet}", False)):
            controller.sent.clear()
            with person(caller_fleet, name, role="station"):
                try:
                    controller.create("car-new", "provision", secrets={"provision_run": mine})
                    went = True
                except HTTPException:
                    went = False
            assert went == want and bool(controller.sent) == want, f"a station {name} of {caller_fleet}, a run of {run_fleet}"
    # what names no unit (every rig's finished runs; an address to look at; a key): the first fleet's, or the host's
    for do in (lambda c: c.prune(None), lambda c: c._req("POST", "/set-identity", {"host": "h"})):
        controller.sent.clear()
        with person(fleet):
            try:
                do(controller)
                went = True
            except fleetbind.Refused:
                went = False
        assert went == (fleet != SECOND) and bool(controller.sent) == (fleet != SECOND), who
    # and what a person sees and reads
    with person(fleet):
        mine = sorted(u for u in UNITS if fleet in (None, UNITS[u])) + ([STRAY] if fleet is None else [])
        assert sorted(r["name"] for r in controller.rigs()) == sorted(mine)
        assert sorted(r["rig"] for r in controller.deployments()) == sorted(mine)
        for unit in [*UNITS, STRAY]:
            try:
                controller.log(f"run-{unit}"), controller.deployment(f"run-{unit}")
                read = True
            except fleetbind.Refused:
                read = False
            assert read == (unit in mine), f"{who} reads the run of {unit}"


# ── the station's store ────────────────────────────────────────────────────────────────────────────────────

def test_what_the_station_keeps_once_is_the_first_fleets_and_a_boards_own_key_is_its_fleets(register):
    from gs_api import clients, fleetbind
    done: list[str] = []

    class Store:
        pass
    for name in (*fleetbind.STORE_WRITES, *fleetbind.STORE_UNIT_WRITES, "runtime_catalog"):
        setattr(Store, name, lambda self, *a, _n=name, **k: done.append(_n))
    store = fleetbind.bound_store(Store)()
    for who, fleet in CALLERS.items():
        for name in fleetbind.STORE_WRITES:
            done.clear()
            with person(fleet):
                try:
                    getattr(store, name)("x", "y", "z")
                except fleetbind.Refused:
                    pass
            assert bool(done) == (fleet != SECOND), f"{who}: {name}"
        for name in fleetbind.STORE_UNIT_WRITES:
            for unit in [*UNITS, STRAY]:
                done.clear()
                with person(fleet):
                    try:
                        getattr(store, name)(unit, "PEM")
                    except fleetbind.Refused:
                        pass
                assert bool(done) == _allowed("note", fleet, unit), f"{who}: {name} {unit}"
        with person(fleet):
            store.runtime_catalog()                                   # reads of the catalog are not bound
    # counted from the tree: every method of the real store client that writes or deletes is one of these
    writing = [n for n, fn in inspect.getmembers(clients.PlaneClient, inspect.isfunction)
               if re.search(r"\.(put_object|delete_object|delete_objects|upload_file|copy_object)\(", inspect.getsource(fn))]
    known = {*fleetbind.STORE_WRITES, *fleetbind.STORE_UNIT_WRITES, "make_buckets"}       # (buckets: at the API's start)
    assert writing and not [n for n in writing if n not in known and not n.startswith("_")], writing
    assert type(clients.plane_client).__name__ == "function"
    text = "".join(f.read_text() for f in (REPO / "api" / "gs_api").rglob("*.py") if f.name != "clients.py")
    assert "PlaneClient(" not in text and not re.search(r"(?<![_a-z])Colony\(", text.replace("bound_colony(Colony)(", ""))


# ── with the signer away, and before the move ──────────────────────────────────────────────────────────────

def test_when_the_signer_does_not_answer_nothing_is_served(server, monkeypatch):
    from fastapi import HTTPException
    from gs_api import vault_client

    def away(method, path, body=None, headers=None):
        raise HTTPException(status_code=503, detail=vault_client.DOWN)
    monkeypatch.setattr(vault_client, "transport", away)
    for fleet in CALLERS.values():
        with person(fleet), pytest.raises(HTTPException) as e:
            server.create_deployment("n", "a", [_id("car-a1")])
        assert e.value.status_code == 503
        with person(fleet), pytest.raises(HTTPException):
            server.set_tags(_id("car-a1"), {})
    assert server.sent == []


def test_before_the_move_there_is_no_register_and_the_hosts_calls_pass(monkeypatch):
    """A station that was updated and not yet moved: the vault has no fleet (conftest's default here)."""
    from gs_api import fleetbind
    m = fleetbind.bound_mender(Server)()
    with person(None):
        m.create_deployment("n", "a", [_id("car-a1")])
        m.set_tags(_id(STRAY), {})
        assert len(m.auth_devices()) == 6
    assert len(m.sent) == 2
    with person(MAIN):                      # (no page can be reached before the move; if one were: nothing is seen)
        assert m.auth_devices() == []


# ── through the application, with the headers the page's block sends ───────────────────────────────────────

def _page(fleet: str, name: str = "ada") -> dict:
    return {**KEY, "X-GS-Door": "page", "X-GS-Fleet": fleet, "X-GS-Caller": name, "X-GS-Role": "operator"}


@pytest.fixture
def station(register, wire, mender, colony):
    """The application on the recorded stand-ins, bound as in the field; a board of each fleet at the
    update server, with the release that fits them."""
    from gs_api import fleetbind
    from test_app_rollouts import _second_rig
    mender.__class__ = fleetbind.bound_mender(type(mender))
    colony.__class__ = fleetbind.bound_colony(type(colony))
    with person(None):
        ids = {u: _second_rig(mender, colony, u) for u in UNITS}
        ids[STRAY] = _second_rig(mender, colony, STRAY)
    mender.artifacts.append(make_artifact("wc-0.1.0-trixie-arm64"))
    return wire(), ids


def _roll(c, headers, devices):
    return c.post("/api/deployments/app", json={"artifact_name": "wc-0.1.0-trixie-arm64", "devices": devices}, headers=headers)


def test_through_the_page_a_person_deploys_to_their_fleet_only(station, mender):
    c, ids = station
    r = _roll(c, _page(SECOND, "bea"), [ids["car-a1"]])                # main's board, asked by a person of second
    assert r.status_code in (403, 404, 422) and mender.created_deployments == [], r.text
    r = _roll(c, _page(SECOND, "bea"), [ids["car-b1"], ids["car-a1"]])
    assert r.status_code in (403, 404, 422) and mender.created_deployments == [], r.text
    r = _roll(c, _page(SECOND, "bea"), [ids["car-b1"]])
    assert r.status_code == 201 and mender.created_deployments[-1]["devices"] == [ids["car-b1"]], r.text
    r = _roll(c, _page(MAIN), [ids["car-a1"], ids["car-a2"]])
    assert r.status_code == 201 and sorted(mender.created_deployments[-1]["devices"]) == sorted([ids["car-a1"], ids["car-a2"]])
    assert len(mender.created_deployments) == 2
    # nobody is served a revoked unit or one that is in no register: not the page, not the host
    for headers in (_page(MAIN), KEY):
        for unit in ("car-gone", STRAY):
            r = _roll(c, headers, [ids[unit]])
            assert r.status_code in (403, 404, 422), (unit, r.text)
    r = _roll(c, KEY, [ids["car-gone"]])
    assert r.status_code == 403 and "revoked" in r.json()["detail"]
    assert len(mender.created_deployments) == 2
    r = _roll(c, KEY, [ids["car-a1"], ids["car-b1"]])                  # the host: both fleets at once
    assert r.status_code == 201 and len(mender.created_deployments) == 3


def test_through_the_page_a_person_sees_their_fleets_boards_only(station):
    c, ids = station

    def names(headers) -> set[str]:
        r = c.get("/api/devices?status=any", headers=headers)
        assert r.status_code == 200, r.text
        return {(d.get("attributes") or {}).get("device_id") for d in r.json()["devices"]}
    assert names(_page(SECOND, "bea")) == {"car-b1"}
    assert names(_page(MAIN)) == {"car-a1", "car-a2", "car-gone"}
    assert {"car-a1", "car-b1", STRAY} <= names(KEY)
    # the ONE list of the page (the update server's devices joined with colony's rigs), and the runs
    for headers, mine in ((_page(SECOND, "bea"), {"car-b1"}), (_page(MAIN), {"car-a1", "car-a2", "car-gone"})):
        rows = c.get("/api/fleet", headers=headers).json()
        assert {r["name"] for r in rows} == mine, rows
        runs = c.get("/api/runs", headers=headers).json()
        assert not {r.get("rig") for r in (runs.get("runs") if isinstance(runs, dict) else runs)} - mine
    assert {"car-a1", "car-b1", STRAY} <= {r["name"] for r in c.get("/api/fleet", headers=KEY).json()}
    assert c.get("/api/vehicles", headers=_page(SECOND, "bea")).status_code == 200


def test_through_the_page_a_tag_and_a_removal_are_bound_too(station, mender):
    c, ids = station
    before = len(mender.tag_writes)
    r = c.post(f"/api/devices/{ids['car-a1']}/ip", json={"ip": "192.0.2.7"}, headers=_page(SECOND, "bea"))
    assert r.status_code >= 400 and len(mender.tag_writes) == before, r.text
    r = c.post(f"/api/devices/{ids['car-b1']}/ip", json={"ip": "192.0.2.7"}, headers=_page(SECOND, "bea"))
    assert r.status_code == 200 and len(mender.tag_writes) == before + 1, r.text
    r = c.post(f"/api/devices/{ids['car-a1']}/pin", json={"pinned": True}, headers=_page(SECOND, "bea"))
    assert r.status_code >= 400 and len(mender.tag_writes) == before + 1, r.text


def test_through_the_page_a_run_at_colony_is_bound(station, colony):
    c, ids = station
    runs = len(colony.deployments.__wrapped__(colony)) if hasattr(colony.deployments, "__wrapped__") else None
    with person(None):
        runs = len(colony.deployments())
    body = {"runtime_version": "0.3.0-trixie-arm64"}
    r = c.post("/api/rigs/car-a1/deploy", json=body, headers=_page(SECOND, "bea"))
    assert r.status_code >= 400, r.text
    r = c.post("/api/rigs/car-gone/deploy", json=body, headers=KEY)
    assert r.status_code >= 400, r.text
    with person(None):
        assert len(colony.deployments()) == runs


def test_a_call_by_the_page_that_names_no_fleet_is_refused(station):
    c, _ = station
    r = c.get("/api/devices", headers={**KEY, "X-GS-Door": "page", "X-GS-Caller": "ada", "X-GS-Role": "operator"})
    assert r.status_code == 403 and "did not say for which fleet" in r.json()["detail"]
    assert c.get("/api/devices", headers=_page("no-such-fleet")).json()["devices"] == []
    # nor one that names no role, or a role the page lets in nowhere
    for role in (None, "", "rig", "gs", "service", "Operator"):
        headers = {k: v for k, v in _page(MAIN).items() if k != "X-GS-Role"} | ({} if role is None else {"X-GS-Role": role})
        r = c.get("/api/devices", headers=headers)
        assert r.status_code == 403 and "with which role" in r.json()["detail"], (role, r.text)
    # who came by a signed deed at the depot is let in there and nowhere else, and nobody else is let in there
    for role in ("release", "tool"):
        for method, path in (("GET", "/api/devices"), ("GET", "/api/assets"), ("POST", "/api/assets"),
                             ("POST", "/api/assets/plugin/lamp/1.0.0/x86_64/state"), ("DELETE", "/api/assets/plugin/lamp/1.0.0/x86_64")):
            r = c.request(method, path, headers=_page(MAIN) | {"X-GS-Role": role})
            assert r.status_code == 403 and "opens its own two calls" in r.json()["detail"], (role, path, r.text)
    for role in ("operator", "station"):
        r = c.post("/api/asset-deed/state", headers=_page(MAIN) | {"X-GS-Role": role})
        assert r.status_code == 403, (role, r.text)


def test_a_stations_certificate_opens_the_calls_that_provision_and_nothing_else(station, colony):
    """By the page: a station is let in at POST /api/rigs and nowhere else; a person is let in everywhere
    else and not there. nginx decides it first (test_web_door.py); the API decides it again."""
    from vaulthelp import a_station, run_word
    c, ids = station
    as_station = {**_page(SECOND, "station-01"), "X-GS-Role": "station"}
    for method, path in (("GET", "/api/devices"), ("GET", "/api/fleet"), ("GET", "/api/runs"), ("GET", "/api/pki/ca"),
                         ("POST", "/api/deployments/app"), ("POST", "/api/deployments/base"), ("POST", "/api/rigs/car-b1/deploy"),
                         ("GET", "/api/pki/board-certificate"), ("POST", "/api/pki/release-signature")):
        r = c.request(method, path, headers=as_station, json={} if method != "GET" else None)
        assert r.status_code in (403, 405), (method, path, r.text)
        if r.status_code == 403:
            assert "opens the calls that provision" in r.json()["detail"], (method, path, r.text)
    body = {"name": "car-b2", "address": "192.0.2.52", "user": "root", "role": "master"}
    with person(None):
        before = len(colony.created)
    # a person, with a station's good run in hand: refused, here and by the other route that provisions
    run = run_word(["car-b2"], SECOND, station=a_station(SECOND))
    r = c.post("/api/rigs", json={**body, "run": run}, headers=_page(SECOND, "bea"))
    assert r.status_code == 403 and "a station's deed" in r.json()["detail"], r.text
    r = c.post("/api/deployments/base", json={"rig": "car-b2", "kind": "provision", "ip": "192.0.2.52", "run": run}, headers=_page(SECOND, "bea"))
    assert r.status_code == 403 and "a station's deed" in r.json()["detail"], r.text
    # the station: without a run, with another station's, with a run for another unit, in another fleet's block
    for bad, headers in (("", as_station), ("not-a-run", as_station), (run_word(["car-b3"], SECOND), as_station),
                         (run_word(["car-b2"], SECOND, station=a_station(SECOND, "station-02")), as_station),
                         (run, {**as_station, "X-GS-Fleet": MAIN}), (run_word(["car-b2"], MAIN), as_station)):
        r = c.post("/api/rigs", json={**body, "run": bad}, headers=headers)
        assert r.status_code in (403, 422), (bad[:10], r.text)
    assert len(colony.created) == before
    # and with its own run: the play starts, with the run as its secret
    r = c.post("/api/rigs", json={**body, "run": run}, headers=as_station)
    assert r.status_code == 202 and r.json()["kind"] == "provision", r.text
    made = colony.created[-1]
    assert (made["rig"], made["kind"], made["provision_run"]) == ("car-b2", "provision", run)
    assert run not in json.dumps(made["extra"]) and run not in r.text


# ── a revoked unit at the update server ────────────────────────────────────────────────────────────────────

def test_a_revoked_unit_is_rejected_at_the_update_server_and_the_owner_is_told(register, server, caplog):
    """The API's thread reads the register and has every revoked unit rejected at the update server; then it
    says so to the signer, proved by its own certificate for the fleet, and the owner's command prints it."""
    from gs_api import hostpki, revoked
    from gs_vault import store, vaultctl
    from vaulthelp import host_cert
    hostpki.take_cert(MAIN, host_cert("gs", "fleet-gs", hostpki.csr(MAIN)))       # the API's own certificate for main
    revoked._said.clear()
    server.auth[0]["auth_sets"].append({"id": "set-2", "status": "pending", "identity_data": {"device_id": "car-a1"}})
    gone = next(a for a in server.auth if a["id"] == _id("car-gone"))
    gone["auth_sets"].append({"id": "set-pending", "status": "pending", "identity_data": {"device_id": "car-gone"}})
    assert vaultctl._the_update_servers_word(MAIN, "car-gone", 0).startswith("the update server: no word from the API")
    did = revoked.once(server)                                                    # a thread of the station: no caller
    assert did == [(MAIN, "car-gone", "rejected")]
    assert sorted(server.sent) == [("PUT", f"/devauth/{_id('car-gone')}/auth/set-car-gone/status=rejected"),
                                   ("PUT", f"/devauth/{_id('car-gone')}/auth/set-pending/status=rejected")]
    assert {a["status"] for a in gone["auth_sets"]} == {"rejected"}
    assert [a["status"] for a in server.auth[0]["auth_sets"]] == ["accepted", "pending"]      # an active unit: untouched
    assert store.unit(MAIN, "car-gone")["update_server"]["says"] == "rejected"
    assert "REJECTED there" in vaultctl._the_update_servers_word(MAIN, "car-gone", 0)
    # again: nothing more is sent, and the signer is not told twice
    server.sent.clear()
    told = store.unit(MAIN, "car-gone")["update_server"]["time"]
    assert revoked.once(server) == [(MAIN, "car-gone", "rejected")] and server.sent == []
    assert store.unit(MAIN, "car-gone")["update_server"]["time"] == told
    # a unit of a fleet for which the API has no certificate of its own: rejected all the same, the owner not told
    register.revoke(SECOND, "car-b1")
    assert (SECOND, "car-b1", "rejected") in revoked.once(server)
    assert ("PUT", f"/devauth/{_id('car-b1')}/auth/set-car-b1/status=rejected") in server.sent
    assert "update_server" not in store.unit(SECOND, "car-b1")
    assert "the signer was not told about the revoked unit car-b1" in caplog.text
    # a unit the update server does not know, and an update server that fails
    register.enter(MAIN, "car-never-seen", "enrolled", key_sha256="0" * 64, serial="2", not_after="2027-01-01T00:00:00+00:00")
    register.revoke(MAIN, "car-never-seen")
    revoked.once(server)
    assert "not known there" in vaultctl._the_update_servers_word(MAIN, "car-never-seen", 0)
    register.revoke(MAIN, "car-a2")

    def broken(*a, **k):
        raise RuntimeError("set_auth_status [500]: the update server is unwell")
    real = type(server).set_auth_status
    type(server).set_auth_status = broken
    try:
        assert (MAIN, "car-a2", "failed") in revoked.once(server)
    finally:
        type(server).set_auth_status = real
    word = vaultctl._the_update_servers_word(MAIN, "car-a2", 0)
    assert "could NOT have it rejected" in word and "the update server is unwell" in word
    assert (MAIN, "car-a2", "rejected") in revoked.once(server)                   # the next round, the server well again
    assert "REJECTED there" in vaultctl._the_update_servers_word(MAIN, "car-a2", 0)
    # restored: active in the register, still rejected at the update server (a person accepts it again);
    # revoked once more: followed anew
    register.restore(MAIN, "car-a2")
    assert (MAIN, "car-a2") not in {(f, u) for f, u, _ in revoked.once(server)}
    assert next(a for a in server.auth if a["id"] == _id("car-a2"))["auth_sets"][0]["status"] == "rejected"
    with person(MAIN):
        server.set_auth_status(_id("car-a2"), "set-car-a2", "accepted")           # by a person of its fleet
    register.revoke(MAIN, "car-a2")
    assert (MAIN, "car-a2", "rejected") in revoked.once(server)
    assert next(a for a in server.auth if a["id"] == _id("car-a2"))["auth_sets"][0]["status"] == "rejected"


def test_the_api_starts_the_thread_that_follows_revoked_units():
    text = (REPO / "api" / "gs_api" / "app.py").read_text()
    assert "revoked.follow" in text and 'name="revoked-units"' in text


def test_through_the_page_another_fleets_deployment_is_not_read(station, mender):
    """The route theia named: GET /api/deployments/{dep}/devices and .../{device}/log of another fleet's
    deployment, by a person of fleet B's page. Also when the host has read it before (the route's cache)."""
    c, ids = station
    r = c.post("/api/deployments/app", json={"artifact_name": "wc-0.1.0-trixie-arm64", "devices": [ids["car-a1"]]}, headers=KEY)
    assert r.status_code == 201, r.text
    dep = r.json()["id"]
    with person(None):
        mender.report(dep, ids["car-a1"], "failure", log="theia-swp: COMMIT FAILED")
    assert c.get(f"/api/deployments/{dep}/devices", headers=KEY).json()["devices"][0]["id"] == ids["car-a1"]
    assert c.get(f"/api/deployments/{dep}/outcome", headers=KEY).status_code == 200     # the host's read of an ended one: cached
    for path in (f"/api/deployments/{dep}/devices", f"/api/deployments/{dep}/devices/{ids['car-a1']}/log", f"/api/deployments/{dep}",
                 f"/api/deployments/{dep}/outcome"):
        r = c.get(path, headers=_page(SECOND, "bea"))
        assert r.status_code == 403 and "COMMIT FAILED" not in r.text and ids["car-a1"] not in r.text.replace(path, ""), (path, r.text)
        r = c.get(path, headers=_page(MAIN))
        assert r.status_code == 200, (path, r.text)
    r = c.get(f"/api/deployments/{dep}/devices/{ids['car-b1']}/log", headers=_page(MAIN))
    assert r.status_code == 403


def test_a_production_fleets_refusal_of_an_unsigned_update_comes_through_the_rollout_as_it_is(station, mender, monkeypatch):
    """The route does not make a 502 of the station's own refusal (ruling (a); the rule itself: test_signed.py).
    A fleet's kind never changes; here the signer is said to call main production."""
    from gs_api import signedcheck
    c, ids = station
    monkeypatch.setattr(signedcheck, "kinds", lambda: {MAIN: "production", SECOND: "development"})
    r = _roll(c, KEY, [ids["car-a1"]])
    assert r.status_code == 422 and "production fleet" in r.json()["detail"], r.text
    assert mender.created_deployments == []
    r = _roll(c, KEY, [ids["car-b1"]])                                 # control: second is still development
    assert r.status_code == 201, r.text
