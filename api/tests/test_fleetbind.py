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
    a_vault(tmp_path, monkeypatch, fleets=(MAIN, SECOND))
    from gs_vault import register as reg
    for unit, fleet in UNITS.items():
        reg.enter(fleet, unit, "enrolled", key_sha256="0" * 64, serial="1", not_after="2027-01-01T00:00:00+00:00")
    reg.revoke(MAIN, "car-gone")
    return reg


@contextlib.contextmanager
def person(fleet: str | None, name: str = "a-person"):
    """The caller of what happens inside: a person by the page of a fleet; None: the host, or the station."""
    from gs_api import fleetbind
    token = fleetbind.CALLER.set(fleetbind.Caller(fleet, name) if fleet else None)
    try:
        yield
    finally:
        fleetbind.CALLER.reset(token)


CALLERS = {"a person of main": MAIN, "a person of second": SECOND, "the host": None}


class Server:
    """The update server's client as fleet/fleet.py has it, in miniature: every change is a request."""

    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        names = [*UNITS, STRAY]
        self.auth = [{"id": _id(u), "identity_data": {"device_id": u}, "status": "accepted",
                      "auth_sets": [{"id": f"set-{u}", "status": "accepted", "identity_data": {"device_id": u}}]} for u in names]
        self.auth.append({"id": "id-mac-only", "identity_data": {"mac": "02:00:00:00:00:01"}, "status": "accepted", "auth_sets": []})
        self.deps = {f"dep-{u}": [_id(u)] for u in names}

    def _req(self, method, path, **_k):
        if method != "GET":
            self.sent.append((method, path))
        return 200, b"[]", {}

    def auth_devices(self):
        return copy.deepcopy(self.auth)

    def devices(self, group=None):
        return [{"id": a["id"], "attributes": []} for a in self.auth]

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
         "accept_device": lambda m, i: m.accept_device(i, "s"),
         "set_auth_status accepted": lambda m, i: m.set_auth_status(i, "s", "accepted")}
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


def test_a_new_unit_is_brought_in_at_the_host_or_by_the_first_fleet_and_never_from_another_fleet(server):
    from gs_api import fleetbind
    for who, fleet in CALLERS.items():
        for unit, want in [("car-new", fleet in (None, MAIN)),               # in no register yet
                           ("car-a1", fleet in (None, MAIN)),                # there already, active: its own fleet, the host
                           ("car-b1", fleet in (None, SECOND)),
                           ("car-gone", False),                              # revoked: nobody
                           (None, False)]:                                   # a device without a name
            server.sent.clear()
            with person(fleet):
                try:
                    server.preauthorize({"device_id": unit} if unit else {"mac": "02:00:00:00:00:09"}, "PUBKEY")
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
        assert server._req("GET", "/deployments")[0] == 200          # reading the server is not a change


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
    # a provision brings a unit in: as preauthorize
    for unit, want in [("car-new", fleet in (None, MAIN)), ("car-b1", fleet in (None, SECOND)), ("car-gone", False)]:
        controller.sent.clear()
        with person(fleet):
            try:
                controller.create(unit, "provision")
                went = True
            except fleetbind.Refused:
                went = False
        assert went == want and bool(controller.sent) == want, f"{who}: provision {unit}"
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
    return {**KEY, "X-GS-Door": "page", "X-GS-Fleet": fleet, "X-GS-Caller": name}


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
    r = c.get("/api/devices", headers={**KEY, "X-GS-Door": "page", "X-GS-Caller": "ada"})
    assert r.status_code == 403 and "did not say for which fleet" in r.json()["detail"]
    assert c.get("/api/devices", headers={**KEY, "X-GS-Door": "page", "X-GS-Fleet": "no-such-fleet"}).json()["devices"] == []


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
