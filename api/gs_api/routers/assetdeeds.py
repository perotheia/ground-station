"""The depot, for who holds the role release and shows no certificate: a build tool of a development fleet, or a person.

    POST /api/asset-deed/store      the form of POST /api/assets, and the state that the asset is to have
    POST /api/asset-deed/state      no body: all of it is in the deed

The page's two open places lead here and nothing else does (fleetbind.DEED_CALLS). The deed is the header X-GS-Deed, a text
signed by the caller's listed key. The signer has checked it before the page let the call through: the signature, its time, that
it passes once, the role, and what this caller may do (vault: signer.asset_deed). Here it is held against what the call brings:
every file by its checksum, the asset by its name, the units by the register. What is done is written into the asset's history
with the caller's name and role.
"""
from __future__ import annotations

import base64
import json

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from .. import assetform, fleetbind
from ..assetform import Wrong
from ..assetstore import depot
from . import assets

router = APIRouter(prefix="/api/asset-deed", tags=["assets"])


def _deed(header: str, deed: str) -> dict:
    """What the signer has read, read once more: its checks are not made again, but nothing is taken that is not as it says."""
    c = fleetbind.CALLER.get()
    try:
        said = json.loads(json.loads(base64.b64decode(header, validate=True))["text"])
        where = said["place"].split("/")
        kind = assetform.named(*where)
        if (said["purpose"], said["deed"]) != ("asset-deed", deed) or c is None or (said["fleet"], said["name"]) != (c.fleet, c.name):
            raise Wrong("this deed was signed for something else")
        if said["artifact"] != kind.artifact(where[1], where[2]):
            raise Wrong("place, artifact: the signed file of such an asset has another name")
        if deed == "store":
            for part in ("signed", "blob"):
                if said[part] is not None or part == "signed":
                    if set(said[part]) != {"size", "sha256"} or type(said[part]["size"]) is not int or said[part]["size"] < 1:
                        raise Wrong(f"{part}: its size and its sha256")
    except Wrong as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(status_code=422, detail="X-GS-Deed: not a deed at the depot") from None
    return {**said, "where": where}


@router.post("/store")
async def store(request: Request, x_gs_deed: str = Header(default="")) -> JSONResponse:
    deed = _deed(x_gs_deed, "store")
    d = await run_in_threadpool(depot, assets.settings())
    await run_in_threadpool(assets.units_are, d.fleet, deed["units"])       # before anything of it is read, or stored
    answer = await assets.upload(request, "", deed)
    if deed["state"] == "stored":
        return answer
    now = json.loads(answer.body)
    if (now["state"], now["units"]) == (deed["state"], sorted(set(deed["units"]))):
        return answer                                                       # a build run again: nothing new to write down
    return JSONResponse(await run_in_threadpool(_state, d, deed), status_code=answer.status_code)


@router.post("/state")
def state(x_gs_deed: str = Header(default="")) -> dict:
    return _state(depot(assets.settings()), _deed(x_gs_deed, "state"))


def _state(d, deed: dict) -> dict:
    return assets.put_state(d, deed["where"], assets.State(state=deed["state"], units=deed["units"]))
