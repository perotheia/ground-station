"""What a board's last update wrote about itself (update/<board> in the vehicle's shared store), read over com."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Response

from .. import com_client, vehicle
from ..addressing import COM_PORT, NoReachableAddress, com_endpoint
from ..clients import mender_client
from ..settings import settings

router = APIRouter(prefix="/api/ucm", tags=["ucm"])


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
