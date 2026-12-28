"""Vehicles: an update of several boards at once, which all of them keep or none.

Mender brings the packages (one deployment per board), UCM on the vehicle's first board lets all commit or takes all
back. The GS opens the update with UCM FIRST and makes the deployments after it: a board lays such a package only
while an update is open for it. The state shown is UCM's own record; beside it Mender's word per board, so that a
board that cannot reach the vehicle's store is still seen.
"""
from __future__ import annotations

import json
import re
import time

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from .. import com_client, vehicle
from ..addressing import COM_PORT, NoReachableAddress, com_endpoint
from ..auth import require_key
from ..clients import _attr_raw, mender_client
from ..settings import settings

router = APIRouter(prefix="/api/vehicles", tags=["vehicles"])

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,40}\Z")        # no ':', it parts the deployments' names
_DEP_RE = re.compile(r"^vehicle-(\d+):([^:]+):(\d+):([^:]+):")


def _fleet() -> list[dict]:
    from . import rigs
    return rigs.fleet(Response(), com=False)


def _vehicle(vid: int) -> dict:
    v = next((v for v in vehicle.vehicles(_fleet()) if v["id"] == vid), None)
    if not v:
        raise HTTPException(status_code=404, detail=f"no vehicle {vid}")
    return v


def _target(v: dict, m) -> str:
    """com of the vehicle's first board: UCM runs there and nowhere else."""
    from .. import fleetbind
    fleetbind.check([b.get("unit") or b["name"] for b in v["boards"]], serve=True)   # every board: this caller's, and active
    if not v["first"]:
        raise HTTPException(status_code=409, detail=f"vehicle {v['id']}: {v['problem']}")
    dev = next((d for d in m.devices() if d.get("id") == v["first"]["mender_id"]), None)
    try:
        return com_endpoint(dev, COM_PORT)
    except NoReachableAddress as e:
        raise HTTPException(status_code=409, detail=f"{v['first']['name']}: {e}")


def _view(v: dict) -> dict:
    return {"id": v["id"], "problem": v["problem"], "boards": [
        {"device": b["name"], "mender_id": b["mender_id"], "board": b["vehicle"]["board"], "number": b["vehicle"]["number"],
         "artifact": b.get("artifact"), "base_version": b.get("base_version")} for b in v["boards"]]}


@router.get("")
def list_vehicles() -> dict:
    return {"vehicles": [_view(v) for v in vehicle.vehicles(_fleet())]}


def _mender_words(m, vid: int) -> tuple[str | None, dict]:
    """Mender's side of the vehicle's last update: ("name:try", {device name: {deployment, status, outcome, reason}})."""
    from .deployments import _device_outcome, deployment_device_list
    st, data, _ = m._req("GET", f"{m.dep}?per_page=100")  # noqa: SLF001
    if st != 200:
        raise RuntimeError(f"[{st}]")
    last, rows = None, {}
    for d in sorted(json.loads(data or b"[]"), key=lambda d: str(d.get("created") or ""), reverse=True):
        hit = _DEP_RE.match(d.get("name") or "")
        if not hit or int(hit[1]) != vid:
            continue
        which = f"{hit[2]}:{hit[3]}"
        last = last or which
        if which != last:
            break
        devs = deployment_device_list(m, d["id"], d.get("status"))
        # over, and Mender lists no device: called off before the board had asked for it
        r = devs[0] if devs else {"status": "aborted"} if d.get("status") == "finished" else {}
        rows[hit[4]] = {"deployment": d["id"], "status": r.get("status") or "pending", "outcome": _device_outcome(r),
                        "reason": r.get("reason") or [], "artifact": d.get("artifact_name")}
    return last, rows


@router.get("/{vid}/update")
def update(vid: int) -> dict:
    """The vehicle's last update: UCM's record, a row per board, Mender's word beside it."""
    m = mender_client(settings())
    v = _vehicle(vid)
    out: dict = {**_view(v), "campaign": None, "error": None, "mender": {}}
    try:
        out["campaign"] = com_client.campaign(_target(v, m))
    except HTTPException as e:
        out["error"] = e.detail
    except Exception as e:  # noqa: BLE001
        out["error"] = com_client.ucm_error(e)
    try:
        which, words = _mender_words(m, vid)
        c = out["campaign"]
        if not c or not c["valid"] or which == f"{c['name']}:{c['try']}":       # else they are of another update
            out["mender"] = words
    except Exception as e:  # noqa: BLE001
        out["mender_error"] = f"mender: {e}"
    return out


class Part(BaseModel):
    device: str                      # a Mender device id, or the device's name
    artifact: str


class Start(BaseModel):
    name: str
    boards: list[Part]


@router.post("/{vid}/update", status_code=201, dependencies=[Depends(require_key)])
def start(vid: int, req: Start) -> dict:
    """(1) check everything, (2) UCM opens its record or says why not, (3) a Mender deployment per board that does not
    run its release yet; if one of them cannot be made, UCM is told `back` and nothing stays."""
    from .artifacts import list_summaries, runtime_refusal
    if not _NAME_RE.match(req.name):
        raise HTTPException(status_code=422, detail="name: letters, digits, space and . _ + -, up to 41")
    m = mender_client(settings())
    v = _vehicle(vid)
    if v["problem"]:
        raise HTTPException(status_code=409, detail=f"vehicle {vid}: {v['problem']}")
    if not req.boards:
        raise HTTPException(status_code=422, detail="no board is named")
    arts = {a["name"]: a for a in list_summaries(m)}
    inv = {d.get("id"): d for d in m.devices()}
    parts, seen = [], set()
    for p in req.boards:
        row = next((b for b in v["boards"] if p.device in (b["mender_id"], b["name"])), None)
        if not row:
            raise HTTPException(status_code=422, detail=f"'{p.device}' is not a board of vehicle {vid}")
        if row["mender_id"] in seen:
            raise HTTPException(status_code=422, detail=f"{row['name']}: named twice")
        seen.add(row["mender_id"])
        art = arts.get(p.artifact)
        if not art:
            raise HTTPException(status_code=404, detail=f"no artifact '{p.artifact}' on the Mender server")
        if not art["together"]:
            raise HTTPException(status_code=422, detail=f"{p.artifact} is a package for one board (made without "
                                                        "--together): each board would keep it alone")
        dt = _attr_raw(inv.get(row["mender_id"]) or {}, "device_type")
        dts = {str(x) for x in (dt if isinstance(dt, list) else [dt]) if x}
        if art["device_types"] and dts and not dts & set(art["device_types"]):
            raise HTTPException(status_code=422, detail=f"{row['name']} is device type {', '.join(sorted(dts))}; {p.artifact} "
                                                        f"is for {', '.join(art['device_types'])}")
        why = runtime_refusal(art, row["name"], row.get("base_version"))
        if why:
            raise HTTPException(status_code=422, detail=f"runtime mismatch: {why}")
        parts.append({"board": row["vehicle"]["board"], "release": p.artifact, "device": row["name"], "id": row["mender_id"]})
    target = _target(v, m)
    try:
        r = com_client.campaign_start(target, req.name, parts)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=com_client.ucm_error(e))
    if not r["accepted"]:
        raise HTTPException(status_code=409, detail=r["reason"])
    made, there = [], set()
    try:                                  # UCM's word, not the inventory's: that one is up to half an hour old
        c = com_client.campaign(target)
        if (c["name"], c["try"]) == (req.name, r["try"]):
            there = {b["board"] for b in c["boards"] if b["result"] == "good"}
    except Exception:  # noqa: BLE001
        pass                              # then such a board refuses the package itself, and UCM counts it as good all the same
    for p in parts:
        if p["board"] in there:
            continue
        name = f"vehicle-{vid}:{req.name}:{r['try']}:{p['device']}:" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        try:
            made.append({"device": p["device"], "board": p["board"], "deployment": m.create_deployment(name, p["release"], [p["id"]])})
        except Exception as e:  # noqa: BLE001
            why = f"{p['device']}: Mender did not take its deployment ({e})"
            told = ""
            try:
                b = com_client.campaign_back(target, req.name, r["try"], why[:190])
                if not b["accepted"]:
                    told = f"; UCM: {b['reason']}"
            except Exception as x:  # noqa: BLE001
                told = f"; UCM could not be told ({com_client.ucm_error(x)}) and takes it back by itself when its time is over"
            for d in made:
                try:
                    m.abort_deployment(d["deployment"])
                except Exception:  # noqa: BLE001
                    pass                  # a board without an open update refuses the package
            raise HTTPException(status_code=502, detail=f"nothing is updated: {why}{told}")
    return {"vehicle": vid, "name": req.name, "try": r["try"], "deployments": made,
            "there": [p["device"] for p in parts if p["board"] in there]}


class Word(BaseModel):
    name: str
    try_nr: int
    reason: str = ""


def _say(vid: int, call) -> dict:
    target = _target(_vehicle(vid), mender_client(settings()))
    try:
        r = call(target)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=com_client.ucm_error(e))
    if not r["accepted"]:
        raise HTTPException(status_code=409, detail=r["reason"])
    return {"vehicle": vid, "ok": True}


@router.post("/{vid}/go", dependencies=[Depends(require_key)])
def go(vid: int, req: Word) -> dict:
    """The person's word, where UCM is set to wait for it."""
    return _say(vid, lambda t: com_client.campaign_go(t, req.name, req.try_nr))


@router.post("/{vid}/back", dependencies=[Depends(require_key)])
def back(vid: int, req: Word) -> dict:
    """At any time before `go`. After it: a new update with the former release."""
    r = _say(vid, lambda t: com_client.campaign_back(t, req.name, req.try_nr, req.reason or "a person at the ground station"))
    # What no board has begun is called off, or Mender would write a failure for it. A board that has begun is not
    # disturbed: it goes back by UCM's word.
    try:
        m = mender_client(settings())
        which, words = _mender_words(m, vid)
        for w in words.values() if which == f"{req.name}:{req.try_nr}" else ():
            if w["status"] == "pending":
                m.abort_deployment(w["deployment"])
    except Exception:  # noqa: BLE001
        pass                              # the word is said; the board refuses the package
    return r
