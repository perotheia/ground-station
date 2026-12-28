"""What a board's last update wrote about itself (update/<board> in the vehicle's shared store), read over com; and the
board's own image door (UCM's UcmImageIf): the station says what (the release its deployment offers the board), a person
says when (Install), and UCM on the board refuses another release, a car that is not parked, or a step under way."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from .. import com_client, vehicle
from ..addressing import COM_PORT, NoReachableAddress, com_endpoint
from ..auth import require_key
from ..clients import mender_client
from ..settings import settings

router = APIRouter(prefix="/api/ucm", tags=["ucm"])
log = logging.getLogger("gs_api.ucm")


def progress_of(ids: list[str], timeout: float = 8.0) -> list[dict]:
    """[{device, target, progress | error}]. Only a vehicle's first board has com and UCM: it is asked for the others."""
    from . import rigs
    m = mender_client(settings())
    by_id = {d.get("id"): d for d in m.devices()}
    rows = rigs.fleet(Response(), com=False)
    first = {b["mender_id"]: (v["first"], b["vehicle"]["board"]) for v in vehicle.vehicles(rows) if v["first"] for b in v["boards"]}
    out = []
    for i in ids:
        ask, board = first.get(i, (None, ""))
        rec: dict = {"device": i, "target": None}
        out.append(rec)
        try:
            rec["target"] = com_endpoint(by_id.get(ask["mender_id"] if ask else i), COM_PORT)
            rec["progress"] = com_client.board_progress(rec["target"], board, timeout=timeout)
        except NoReachableAddress as e:
            rec["error"], rec["no_address"] = str(e), True
        except Exception as e:  # noqa: BLE001
            rec["error"] = com_client.ucm_error(e)
    return out


@router.get("/{device_id}/progress")
def progress(device_id: str) -> dict:
    if not any(d.get("id") == device_id for d in mender_client(settings()).devices()):
        raise HTTPException(status_code=404, detail="device not found")
    r = progress_of([device_id])[0]
    if "error" in r:
        raise HTTPException(status_code=400 if r.get("no_address") else 502, detail=r["error"])
    return r


# ── one board's own image, on a person's word ─────────────────────────────────

def _door(device_id: str) -> tuple[dict, str]:
    """(the device, its com): the board must be this caller's and served, and the first of its vehicle: a board's own
    image door is its own UCM's, and only a vehicle's first board runs UCM."""
    from .. import fleetbind
    from . import rigs
    dev = next((d for d in mender_client(settings()).devices() if d.get("id") == device_id), None)
    if not dev:
        raise HTTPException(status_code=404, detail="device not found")
    row = next((r for r in rigs.fleet(Response(), com=False) if r.get("mender_id") == device_id), None)
    if row:
        fleetbind.check([row.get("unit") or row["name"]], serve=True)
        if (row.get("vehicle") or {}).get("number", 0) != 0:
            raise HTTPException(status_code=409, detail=f"{row['name']} is board {row['vehicle']['number']} of its vehicle: "
                                                        "its update goes with the vehicle's (POST /api/vehicles/<id>/update)")
    try:
        return dev, com_endpoint(dev, COM_PORT)
    except NoReachableAddress as e:
        raise HTTPException(status_code=409, detail=str(e))


def _asked(call) -> dict:
    try:
        return call()
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=com_client.ucm_error(e))


def _who() -> str:
    from .. import fleetbind
    c = fleetbind.CALLER.get()
    return f"{c.name} ({c.role}, fleet {c.fleet})" if c else "the ground station's host"


@router.get("/{device_id}/image")
def image(device_id: str) -> dict:
    """What the board runs, what the server offers it, the step it is at."""
    _dev, target = _door(device_id)
    r = _asked(lambda: com_client.image(target))
    if not r["valid"]:
        raise HTTPException(status_code=409, detail="the board has no update a person starts (its UCM has no image_dir)")
    return {"device": device_id, **r}


@router.post("/{device_id}/image/check", dependencies=[Depends(require_key)])
def image_check(device_id: str) -> dict:
    """The board asks the update server what it offers it."""
    _dev, target = _door(device_id)
    r = _asked(lambda: com_client.image_check(target))
    log.info("image check on %s for %s: %s", device_id, _who(), "accepted" if r["accepted"] else r["reason"])
    if not r["accepted"]:
        raise HTTPException(status_code=409, detail=r["reason"])
    return {"device": device_id, "ok": True}


class Install(BaseModel):
    release: str = ""            # "" = the one on offer now; another one is refused by UCM


@router.post("/{device_id}/image/install", dependencies=[Depends(require_key)])
def image_install(device_id: str, req: Install) -> dict:
    """A person says when: the board installs the release on offer (the station's deployment chose it)."""
    _dev, target = _door(device_id)
    release = req.release
    if not release:
        now = _asked(lambda: com_client.image(target))
        release = now["offered"] if now["valid"] else ""
        if not release:
            raise HTTPException(status_code=409, detail="no release is offered to this board: make its deployment, then check")
    r = _asked(lambda: com_client.image_install(target, release))
    log.info("image install of %s on %s for %s: %s", release, device_id, _who(), "accepted" if r["accepted"] else r["reason"])
    if not r["accepted"]:
        raise HTTPException(status_code=409, detail=r["reason"])
    return {"device": device_id, "release": release, "ok": True}
