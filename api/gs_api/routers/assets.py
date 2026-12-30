"""The depot's assets, as a fleet's operators see and set them (theia-depot's docs/depot.md): plugins, maps.

    GET    /api/assets[?kind=]                                 the fleet's assets, whatever their state
    POST   /api/assets                                         store one: `about` (JSON), `signed` (file), `blob` (file)
    POST   /api/assets/KIND/NAME/VERSION/MACHINE/state         {"state", "units", "remove"}
    DELETE /api/assets/KIND/NAME/VERSION/MACHINE               only a stored or a withdrawn one

By the page an operator reaches their own fleet's; at the host's door X-GS-Fleet names the fleet (none: the station's
first). A thing is stored only when the fleet's release key (or its spare) signed it, in a development fleet too, and once
stored it does not change: only its state does. It begins as `stored`, which offers it to nobody.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import shutil
import tempfile
import threading
from typing import BinaryIO, Literal

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .. import assetfile, assetform, fleetbind
from ..assetform import Wrong, order_of
from ..assetstore import AssetStore, depot
from ..settings import settings

router = APIRouter(prefix="/api/assets", tags=["assets"])

MAX_BODY = 4 << 30              # as web/fleet-server.conf.in lets in; a country's map is 0.7 GB
MAX_ABOUT = 65536
SPARE = 1 << 30                 # what stays free on the station's disk: everything of it is there
_one_at_a_time = threading.Lock()       # looked at and then written: two calls for one asset, or two versions at once


def _wrong(why: str, status: int = 422) -> HTTPException:
    return HTTPException(status_code=status, detail=why)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _by() -> dict:
    """Who does this: a name with its role. Whoever holds the host's key is the host."""
    c = fleetbind.CALLER.get()
    return {"name": c.name, "role": c.role} if c is not None else {"name": "", "role": "host"}


@router.get("")
def assets(kind: str = "", x_gs_fleet: str = Header(default="")) -> dict:
    if kind and kind not in assetform.KINDS:
        raise _wrong(f"the depot has no kind {kind[:40]!r}")
    d = depot(settings(), x_gs_fleet)
    return {"fleet": d.fleet, "assets": sorted(d.all(f"{kind}/" if kind else ""), key=lambda a: (
        a["kind"], a["name"], order_of(a["version"]), a["machine"]))}


@router.post("")
async def store(request: Request, x_gs_fleet: str = Header(default="")) -> JSONResponse:
    """Nothing of it is ever whole in memory: the parts lie on the station's disk while they come, and go to the store
    from there. So there must be room for it twice."""
    return await upload(request, x_gs_fleet)


async def upload(request: Request, named: str, deed: dict | None = None) -> JSONResponse:
    """`deed`: what a signed deed says of this upload (assetdeeds.py); it is held against what comes."""
    try:
        size = int(request.headers["content-length"])
    except (KeyError, ValueError):
        raise _wrong("how large is it? (Content-Length)", 411) from None
    if size > MAX_BODY:
        raise _wrong(f"at most {MAX_BODY >> 30} GiB at once", 413)
    if deed and size > deed["signed"]["size"] + (deed["blob"] or {"size": 0})["size"] + MAX_ABOUT + 4096:
        raise _wrong("this is larger than what was signed for", 413)
    if shutil.disk_usage(tempfile.gettempdir()).free < 2 * size + SPARE:
        raise _wrong("the station's disk has no room for it", 507)
    async with request.form(max_files=2, max_fields=1, max_part_size=MAX_ABOUT) as form:
        about, signed, blob = form.get("about"), form.get("signed"), form.get("blob")
        if set(form) - {"about", "signed", "blob"} or not isinstance(about, str) or not hasattr(signed, "file") \
                or not (blob is None or hasattr(blob, "file")):
            raise _wrong("a form with `about` (JSON), `signed` (a file) and, for a kind that has one, `blob` (a file)")
        asset, new = await run_in_threadpool(_store, about, signed.file, blob.file if blob else None, named, deed)
    return JSONResponse(asset, status_code=201 if new else 200)


def _count(f: BinaryIO) -> dict:
    f.seek(0)
    sha, size = hashlib.sha256(), 0
    while piece := f.read(1 << 20):
        sha.update(piece)
        size += len(piece)
    return {"size": size, "sha256": sha.hexdigest()}


def _store(text: str, signed: BinaryIO, blob: BinaryIO | None, named: str, deed: dict | None = None) -> tuple[dict, bool]:
    if deed is not None:
        comes = {"about_sha256": hashlib.sha256(text.encode()).hexdigest(), "signed": _count(signed), "blob": _count(blob) if blob else None}
        if odd := [k for k, v in comes.items() if deed[k] != v]:
            raise _wrong(f"not what was signed for: {', '.join(odd)}")
    try:
        said = json.loads(text)
        older = said.pop("older", False) if isinstance(said, dict) else False       # a word to the station, not of the asset
        if not isinstance(older, bool):
            raise Wrong("older: true or false")
        said = assetform.said(said)
        kind, artifact = assetform.KINDS[said["kind"]], assetform.KINDS[said["kind"]].artifact(said["name"], said["version"])
        if deed is not None and (deed["place"], deed["artifact"], deed["older"]) != (assetform.place(said), artifact, older):
            raise Wrong("not what was signed for: place, artifact or older")
        if deed is not None and said["source"] is None:
            raise Wrong("from which commit is it? What is brought by a signed deed says its source")
        d = depot(settings(), named)
        says, manifest = assetfile.look(signed, d.fleet, kind, artifact)
        must = kind.read(said, says)
    except Wrong as e:
        raise _wrong(str(e)) from None
    except ValueError:
        raise _wrong("about is no JSON") from None
    if (must is None) != (blob is None):
        raise _wrong(f"a {said['kind']} is one file: no blob belongs to it" if must is None else
                     f"the signed file names {must['file']}, and it did not come with it (blob)")
    if must is not None and {"file": must["file"], **_count(blob)} != must:
        raise _wrong(f"the blob is not the {must['file']} that the signed file names (its size or its checksum is another)")
    # the files' names are the station's, or the signed file's own word: never what the upload called them
    asset = assetform.new(d.fleet, said, {"file": assetform.signed_file(said), "artifact": artifact, **_count(signed),
                                          "manifest_sha256": manifest}, must, _now(), _by(), older)
    with _one_at_a_time:
        had = d.get(*(asset[k] for k in assetform.PLACE))
        if had is not None:
            # the manifest has the checksum of all that is in the update: the same one is the same update, though it be signed
            # another time (a build that is run again), and what is stored stays as it is
            if had["signed"]["manifest_sha256"] != manifest or had["blob"] != must:
                raise _wrong("this version is stored already, with other bytes: what is stored does not change, give it a "
                             "new version", 409)
            if had["about"] != asset["about"]:
                raise _wrong("this version is stored already, with other words about it: what is stored does not change", 409)
            return had, False
        _above(d, asset, older)
        d.lay(asset, asset["signed"]["file"], signed)
        if blob is not None:
            d.lay(asset, must["file"], blob)
        d.write(asset)
    return asset, True


def _above(d: AssetStore, asset: dict, older: bool) -> None:
    """A version that is not above the highest there is goes in only when that is meant (an older line, kept for older
    cars): by mistake it would be a way back that nobody wanted."""
    there = [a["version"] for a in d.all(f"{asset['kind']}/{asset['name']}/") if a["machine"] == asset["machine"]]
    highest = max(there, key=order_of, default=None)
    if highest is not None and order_of(asset["version"]) <= order_of(highest) and not older:
        raise _wrong(f"{asset['name']} {highest} is stored for {asset['machine']}, and {asset['version']} is not above it; "
                     "when an older one is meant, say so (\"older\": true)", 409)


class State(BaseModel):
    model_config = {"extra": "forbid"}
    state: Literal["trial", "released", "withdrawn"]        # `stored` is only how an asset begins: back is `withdrawn`
    units: list[str] = []
    remove: bool = False


def _one(d: AssetStore, kind: str, name: str, version: str, machine: str) -> dict:
    try:
        assetform.named(kind, name, version, machine)
    except Wrong as e:
        raise _wrong(str(e)) from None
    asset = d.get(kind, name, version, machine)
    if asset is None:
        raise _wrong(f"the depot of {d.fleet} has no {kind} {name} {version} for {machine}", 404)
    return asset


@router.post("/{kind}/{name}/{version}/{machine}/state")
def set_state(kind: str, name: str, version: str, machine: str, req: State, x_gs_fleet: str = Header(default="")) -> dict:
    return put_state(depot(settings(), x_gs_fleet), [kind, name, version, machine], req)


def units_are(fleet: str, units: list[str]) -> None:
    if units:
        register = (fleetbind.register() or {}).get("units", {})
        # the same words for another fleet's unit as for none at all: it tells nothing
        if odd := [u for u in units if (register.get(u) or {}).get("fleet") != fleet or register[u].get("state") != "active"]:
            raise _wrong(f"no active unit of the fleet {fleet}: {', '.join(odd)[:200]}")


def put_state(d: AssetStore, where: list[str], req: State) -> dict:
    units_are(d.fleet, req.units)
    c = fleetbind.CALLER.get()
    with _one_at_a_time:
        asset = _one(d, *where)
        if c is not None and c.role == "tool" and asset["state"] not in ("stored", "trial"):
            raise _wrong(f"it is {asset['state']}: a person decided that, and a build tool does not change it", 409)
        try:
            asset = assetform.with_state(asset, req.state, req.units, req.remove, _now(), _by())
        except Wrong as e:
            raise _wrong(str(e)) from None
        d.write(asset)
    return asset


@router.delete("/{kind}/{name}/{version}/{machine}")
def delete(kind: str, name: str, version: str, machine: str, x_gs_fleet: str = Header(default="")) -> dict:
    d = depot(settings(), x_gs_fleet)
    with _one_at_a_time:
        asset = _one(d, kind, name, version, machine)
        if asset["state"] not in ("stored", "withdrawn"):
            raise _wrong(f"it is offered ({asset['state']}): withdraw it first", 409)
        d.remove(asset)
    return {"fleet": d.fleet, "kind": kind, "name": name, "version": version, "machine": machine, "deleted": True}
