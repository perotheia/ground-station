"""Several boards of one vehicle: how a board is told its place, and the update that all of them keep or none."""
from __future__ import annotations

import json

import pytest
from conftest import A_RUN, GS_PUBKEY, KEY, make_artifact, wait_for  # noqa: F401
from test_app_rollouts import _roll, _second_rig

from gs_api import com_client, vehicle

BASE = "0.3.4-trixie-arm64"
A, B = "app-2.0-trixie-arm64", "app-2.1-trixie-arm64"


class Ucm:
    """UCM of the vehicle's first board, as com answers for it."""

    def __init__(self):
        self.calls, self.answer, self.fail = [], {"accepted": True, "reason": "", "try": 4}, None
        self.record = {"valid": True, "name": "spring", "try": 4, "state": "open", "reason": "", "opened_at": 1, "ends_at": 2, "boards": []}

    def __call__(self, kind):
        def f(target, *a, **kw):
            self.calls.append((kind, target, *a))
            if self.fail:
                raise self.fail
            return self.record if kind == "campaign" else self.answer
        return f


@pytest.fixture
def ucm(monkeypatch):
    u = Ucm()
    for k in ("campaign", "campaign_start", "campaign_go", "campaign_back"):
        monkeypatch.setattr(com_client, k, u(k))
    return u


def _board(mender, colony, name, number, netid=4801, address=None, **more):
    did = _second_rig(mender, colony, name=name, base=BASE)
    mender.set_tags(did, {"role": "master" if number == 0 else "zonal", "machine_instance": str(number), "tipc_bearer": "eth0",
                          "tipc_netid": str(netid), "remote_ip": address or f"100.64.0.{100 + number}", **more})
    return did


@pytest.fixture
def car(wire, mender, colony, ucm):
    ids = [_board(mender, colony, "car-a", 0), _board(mender, colony, "car-b", 1)]
    mender.artifacts += [make_artifact(n, meta={"together": True, "requires_runtime": BASE}) for n in (A, B)]
    mender.artifacts.append(make_artifact("app-1.9-trixie-arm64"))
    return wire(), ids


def _start(c, boards, name="spring", vid=4801):
    return c.post(f"/api/vehicles/{vid}/update", headers=KEY,
                  json={"name": name, "boards": [{"device": d, "artifact": a} for d, a in boards]})


# ── a board's place ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("role,number,link,netid,word", [
    ("master", None, None, None, None), ("master", 0, "eth0", 4801, None), ("zonal", 1, "eth0", 9999, None),
    ("zonal", 1, "eth0", None, "all three"), ("zonal", None, None, 4801, "all three"), ("master", 0, "", 4801, "all three"),
    ("master", 1, "eth0", 4801, "number 0"), ("zonal", 0, "eth0", 4801, "number 0"), ("zonal", 64, "eth0", 4801, "0 to 63"),
    ("zonal", 1, "eth0", 0, "1 to 9999"), ("zonal", 1, "eth0; reboot", 4801, "interface"), ("zonal", 1, "eth0\n", 4801, "interface")])
def test_place(role, number, link, netid, word):
    why = vehicle.check(role, number, link, netid)
    assert why is None if word is None else word in why


def test_a_board_keeps_its_place_through_every_run(wire, mender, colony, ucm):
    """What Add device was told goes with the provision, and with every later runtime: else each board becomes number 0."""
    c = wire()
    body = {"name": "car-b", "address": "192.0.2.51", "user": "root", "role": "zonal",
            "machine_instance": 1, "tipc_bearer": "eth0", "tipc_netid": 4801, "run": A_RUN}
    r = c.post("/api/rigs", json=body, headers=KEY)
    assert r.status_code in (200, 201, 202), r.text
    laid = {"machine_instance": 1, "tipc_bearer": "eth0", "tipc_netid": 4801}
    assert laid.items() <= colony.created[-1]["extra"].items()
    # the station's run goes with the play as a secret, never as a plain variable of the run's record
    assert colony.created[-1]["provision_run"] == A_RUN and A_RUN not in json.dumps(colony.created[-1]["extra"])
    rid = next(iter(d["id"] for d in colony.journal.values() if d["rig"] == "car-b"))
    colony.finish(rid)
    r = c.post("/api/rigs/car-b/deploy", json={"runtime_version": "0.3.0"}, headers=KEY)
    assert r.status_code in (200, 201, 202), r.text
    assert colony.created[-1]["kind"] == "orchestrate" and laid.items() <= colony.created[-1]["extra"].items()


def test_a_number_is_there_once(car):
    c, _ = car
    body = {"name": "car-c", "address": "192.0.2.52", "user": "root", "role": "zonal",
            "machine_instance": 1, "tipc_bearer": "eth0", "tipc_netid": 4801, "run": A_RUN}
    r = c.post("/api/rigs", json=body, headers=KEY)
    assert r.status_code == 422 and "car-b" in r.json()["detail"]
    r = c.post("/api/rigs", json={**body, "tipc_netid": None}, headers=KEY)
    assert r.status_code == 422 and "all three" in r.json()["detail"]


def test_vehicles(car, mender, colony):
    c, ids = car
    row = next(r for r in c.get("/api/fleet", headers=KEY).json() if r["name"] == "car-b")
    assert row["vehicle"] == {"id": 4801, "number": 1, "link": "eth0", "board": "zonal-1", "problem": None}
    v = c.get("/api/vehicles", headers=KEY).json()["vehicles"]
    assert [x["id"] for x in v] == [4801] and [b["board"] for b in v[0]["boards"]] == ["master-0", "zonal-1"] and not v[0]["problem"]

    def says(word):
        a = mender.inv[ids[1]]["attributes"]
        a[:] = [x for x in a if x["name"] != "theia_board"] + [{"name": "theia_board", "value": word, "scope": "inventory"}]
        return c.get("/api/vehicles", headers=KEY).json()["vehicles"][0]
    assert says("compute-1")["boards"][1]["board"] == "compute-1", "an application may call its machines otherwise"
    assert "it says it is zonal-0" in says("zonal-0")["problem"]
    says("zonal-1")
    _board(mender, colony, "car-d", 1)
    assert "number 1 is there twice" in c.get("/api/vehicles", headers=KEY).json()["vehicles"][0]["problem"]


def test_set_up_anew_under_its_old_name(car, mender, colony):
    """Mender keeps the old entry; the board seen last is the living one."""
    c, ids = car
    mender.inv[ids[1]]["updated_ts"] = "2026-12-01T00:00:00Z"
    new = _board(mender, colony, "car-b", 1)
    mender.inv[new]["updated_ts"] = "2026-12-24T00:00:00Z"
    v = c.get("/api/vehicles", headers=KEY).json()["vehicles"][0]
    assert v["problem"] is None and [b["mender_id"] for b in v["boards"]] == [ids[0], new]
    rows = {r["mender_id"]: r for r in c.get("/api/fleet", headers=KEY).json()}
    assert rows[ids[1]]["replaced"] and not rows[new]["replaced"]


# ── the update ───────────────────────────────────────────────────────────────
def test_start(car, mender, ucm):
    c, ids = car
    r = _start(c, [("car-a", A), (ids[1], B)])
    assert r.status_code == 201, r.text
    kind, target, name, parts = ucm.calls[0]
    assert (kind, target, name) == ("campaign_start", "100.64.0.100:7700", "spring")
    assert [(p["board"], p["release"], p["device"]) for p in parts] == [("master-0", A, "car-a"), ("zonal-1", B, "car-b")]
    made = mender.created_deployments
    assert [(d["artifact_name"], d["devices"]) for d in made] == [(A, [ids[0]]), (B, [ids[1]])]
    assert all(d["name"].startswith("vehicle-4801:spring:4:car-") for d in made)
    assert r.json()["try"] == 4 and [d["deployment"] for d in r.json()["deployments"]] == [d["id"] for d in made]


def test_a_board_that_runs_it_gets_no_deployment(car, mender, ucm):
    """A broken vehicle made whole: UCM says who is there already."""
    c, ids = car
    ucm.record["boards"] = [{"board": "master-0", "result": "good"}, {"board": "zonal-1", "result": ""}]
    r = _start(c, [("car-a", A), ("car-b", A)])
    assert r.status_code == 201 and r.json()["there"] == ["car-a"]
    assert [d["devices"] for d in mender.created_deployments] == [[ids[1]]]
    ucm.record["try"] = 3                 # a record of another update says nothing
    assert _start(c, [("car-b", A)], name="one").json()["there"] == [] and len(mender.created_deployments) == 2


def test_no_deployment_without_ucm(car, mender, ucm):
    c, _ = car
    ucm.answer = {"accepted": False, "reason": "'x' (try 3) is not over", "try": 0}
    r = _start(c, [("car-a", A), ("car-b", A)])
    assert r.status_code == 409 and r.json()["detail"] == "'x' (try 3) is not over"
    ucm.fail = RuntimeError("down")
    assert _start(c, [("car-a", A), ("car-b", A)]).status_code == 502
    assert mender.created_deployments == []


def test_a_deployment_that_cannot_be_made(car, mender, ucm, monkeypatch):
    c, _ = car
    real, aborted = mender.create_deployment, []
    monkeypatch.setattr(mender, "abort_deployment", aborted.append, raising=False)

    def second_fails(name, art, devs):
        if mender.created_deployments:
            raise RuntimeError("[500]")
        return real(name, art, devs)
    monkeypatch.setattr(mender, "create_deployment", second_fails)
    r = _start(c, [("car-a", A), ("car-b", A)])
    assert r.status_code == 502 and "nothing is updated" in r.json()["detail"] and "car-b" in r.json()["detail"]
    assert ucm.calls[-1][0] == "campaign_back" and ucm.calls[-1][2:4] == ("spring", 4)
    assert aborted == [mender.created_deployments[0]["id"]]


def test_refused_before_anybody_is_asked(car, mender, colony, ucm):
    c, ids = car
    _board(mender, colony, "van-a", 0, netid=77)
    _board(mender, colony, "lone-b", 1, netid=78)
    ab = [("car-a", A), ("car-b", A)]
    for code, word, boards, more in (
            (422, "no board is named", [], {}), (422, "named twice", [("car-a", A), (ids[0], A)], {}),
            (422, "not a board of vehicle", [("car-a", A), ("van-a", A)], {}), (404, "no artifact", [("car-a", A), ("car-b", "none")], {}),
            (422, "for one board", [("car-a", A), ("car-b", "app-1.9-trixie-arm64")], {}), (422, "name:", ab, {"name": "a:b"}),
            (404, "no vehicle", ab, {"vid": 5}), (409, "number 0", ab, {"vid": 78})):
        r = _start(c, boards, **more)
        assert r.status_code == code and word in r.json()["detail"], (word, r.status_code, r.text)
    mender.set_tags(ids[1], {"base_version": "0.2.9-trixie-arm64"})
    r = _start(c, ab)
    assert r.status_code == 422 and "runtime mismatch: car-b" in r.json()["detail"]
    assert ucm.calls == [] and mender.created_deployments == []


def test_status_is_ucms_record_with_menders_word_beside_it(car, mender, ucm):
    c, ids = car
    _start(c, [("car-a", A), ("car-b", A)])
    mender.report(mender.created_deployments[1]["id"], ids[1], "failure", "2026-12-25 error: theia-update: REFUSED: no room\n")
    s = c.get("/api/vehicles/4801/update", headers=KEY).json()
    assert s["campaign"]["state"] == "open" and s["error"] is None
    assert s["mender"]["car-b"]["status"] == "failure" and any("no room" in x for x in s["mender"]["car-b"]["reason"])
    assert s["mender"]["car-a"]["status"] == "pending"
    ucm.record = {**ucm.record, "try": 5}
    assert c.get("/api/vehicles/4801/update", headers=KEY).json()["mender"] == {}, "Mender's word is of another update"
    ucm.fail = RuntimeError("connection refused")
    s = c.get("/api/vehicles/4801/update", headers=KEY).json()
    assert s["campaign"] is None and "refused" in s["error"] and s["mender"]["car-b"]["status"] == "failure"


def test_go_and_back(car, ucm):
    c, ids = car
    said = lambda w, **b: c.post(f"/api/vehicles/4801/{w}", headers=KEY, json={"name": "spring", "try_nr": 4, **b})  # noqa: E731
    assert said("go").status_code == 200 and ucm.calls[-1][0] == "campaign_go" and ucm.calls[-1][2:] == ("spring", 4)
    assert said("back", reason="wrong day").status_code == 200 and ucm.calls[-1][2:] == ("spring", 4, "wrong day")
    ucm.answer = {"accepted": False, "reason": "too late: the go is said", "try": 4}
    r = said("back")
    assert r.status_code == 409 and "too late" in r.json()["detail"]
    for w in ("go", "back", "update"):
        assert c.post(f"/api/vehicles/4801/{w}", json={"name": "x", "try_nr": 1, "boards": []}).status_code in (401, 403)


def test_back_calls_off_what_nobody_began(car, mender, ucm, monkeypatch):
    c, ids = car
    aborted = []
    monkeypatch.setattr(mender, "abort_deployment", aborted.append, raising=False)
    _start(c, [("car-a", A), ("car-b", A)])
    a, b = (d["id"] for d in mender.created_deployments)
    mender.report(a, ids[0], "installing", "")
    say = lambda nr: c.post("/api/vehicles/4801/back", headers=KEY, json={"name": "spring", "try_nr": nr})  # noqa: E731
    assert say(3).status_code == 200 and aborted == [], "of another try"
    assert say(4).status_code == 200 and aborted == [b], "the one that installs goes back by itself"
    real = mender._req

    def called_off(method, url, *x, **kw):               # Mender: "finished", and no device in it
        st, data, h = real(method, url, *x, **kw)
        if "deployments?" in url or url.endswith("/deployments"):
            data = json.dumps([{**d, "status": "finished"} if d["id"] == b else d for d in json.loads(data)]).encode()
        return st, data, h
    monkeypatch.setattr(mender, "_req", called_off)
    s = c.get("/api/vehicles/4801/update", headers=KEY).json()["mender"]
    assert (s["car-b"]["status"], s["car-b"]["outcome"], s["car-a"]["status"]) == ("aborted", "aborted", "installing")


def test_whose_address_it_is_now(car, mender, colony):
    c, ids = car
    mender.inv[ids[1]]["updated_ts"] = "2026-12-01T00:00:00Z"
    new = _board(mender, colony, "car-x", 2, address="100.64.0.101")
    mender.inv[new]["updated_ts"] = "2026-12-24T00:00:00Z"
    rows = {r["mender_id"]: r for r in c.get("/api/fleet", headers=KEY).json()}
    assert rows[ids[1]]["address_of"] == "car-x" and rows[new]["address_of"] is None and not rows[ids[1]]["replaced"]


def test_progress_of_another_board_is_asked_at_the_first(car, com_calls):
    c, ids = car
    r = c.get(f"/api/ucm/{ids[1]}/progress", headers=KEY).json()
    assert r["target"] == "100.64.0.100:7700" and ("board_progress", "100.64.0.100:7700") in com_calls


def test_a_plain_rollout_refuses_such_a_package(car, mender):
    c, ids = car
    arts = {a["name"]: a for a in c.get("/api/artifacts", headers=KEY).json()["artifacts"]}
    assert arts[A]["together"] is True and arts["app-1.9-trixie-arm64"]["together"] is False
    r = _roll(c, A, [ids[0]])
    assert r.status_code == 422 and "several boards" in r.json()["detail"]
    r = c.post("/api/deployments", headers=KEY, json={"artifact_name": A, "fleet": "theia-rig"})
    assert r.status_code == 422, r.text
    assert mender.created_deployments == []


def test_meta_data_as_every_server_lists_it():
    from gs_api.routers.artifacts import summarize
    want = {"requires_runtime": BASE, "together": True}
    listed = [{"Key": k, "Value": v} for k, v in want.items()]
    for upd in ({"metadata": want, "meta_data": listed}, {"meta_data": listed}, {"meta_data": want}):
        a = {**make_artifact(A), "updates": [{"type_info": {"type": "theia-swp"}, **upd}]}
        assert summarize(a)["together"] is True and summarize(a)["requires_runtime"] == BASE
    for upd in ({}, {"meta_data": None}, {"meta_data": ["x", {}]}, {"metadata": {"together": "yes"}}):
        assert summarize({**make_artifact(A), "updates": [upd]})["together"] is False
