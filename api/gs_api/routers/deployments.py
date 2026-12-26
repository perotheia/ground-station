"""Deployments — the OTA rollout control plane (Mender deployments + artifacts).

list/status/statistics for the rollout timeline + create a deployment of a known
artifact to a device group (the operator's "roll out <artifact> to <fleet>"). The
group is resolved to its devices here (the v1 API takes a device list).
"""
from __future__ import annotations

import re
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import require_key
from ..clients import mender_client, plane_client, resolve_fleet, split_error
from ..colony_client import colony_client
from ..checks import recorded
from .artifacts import refuse_together
from .devices import _epoch, _flatten  # shared device helpers
from .rigs import vehicle_of_rig
from .ucm import progress_of
from ..settings import settings

router = APIRouter(prefix="/api/deployments", tags=["deployments"])


@router.get("")
def list_deployments() -> dict:
    """The UNIFIED rollout history — Mender (APP) deployments + colony (BASE)
    deployments, merged into one newest-first list, each row authority-tagged
    (`base`|`app`). The operator's one surface for two authorities (design §6).
    A source that errors is reported but doesn't sink the other."""
    import json
    s = settings()
    rows: list[dict] = []
    errors: dict[str, str] = {}

    # ── APP plane: Mender deployments ────────────────────────────────────────
    try:
        m = mender_client(s)
        st, data, _ = m._req("GET", f"{m.dep}?per_page=100")  # noqa: SLF001
        if st != 200:
            raise RuntimeError(f"[{st}] {data.decode(errors='replace')[:200]}")
        made = recorded()
        for d in json.loads(data or b"[]"):
            d["authority"] = "app"
            # made straight at Mender's server, so nothing was checked; None: this station does not write its own down
            d["past_station"] = None if made is None else d.get("id") not in made
            rows.append(d)
    except Exception as e:  # noqa: BLE001
        errors["app"] = str(e)

    # ── BASE plane: colony-api deployments ───────────────────────────────────
    try:
        for d in colony_client(s).deployments():
            d["authority"] = "base"   # colony rows already carry statistics.status
            rows.append(d)
    except Exception as e:  # noqa: BLE001
        errors["base"] = str(e)

    # Normalize the two planes timestamps to a comparable epoch: colony rows carry
    # a float epoch (created/created_ts), Mender rows an ISO-8601 string. A naive
    # string sort interleaves them wrong, so map both to seconds-since-epoch.
    def _epoch(d) -> float:
        c = d.get("created") or d.get("created_ts") or 0
        if isinstance(c, (int, float)):
            return float(c)
        try:
            from datetime import datetime
            return datetime.fromisoformat(str(c).replace("Z", "+00:00")).timestamp()
        except Exception:  # noqa: BLE001
            return 0.0
    rows.sort(key=_epoch, reverse=True)
    out: dict = {"deployments": rows, "count": len(rows)}
    if errors:
        out["errors"] = errors
    return out


@router.get("/rollouts")
def list_rollouts() -> dict:
    """Every named rollout entity on the package plane (theia-rollouts), newest
    first is not tracked (no timestamps) — returned in bucket order. Each is
    reconciled against live Mender state so `status` reflects finished phases."""
    s = settings()
    out = []
    rows, error = split_error(plane_client(s).rollouts_catalog())
    for ro in rows:
        try:
            ro = _reconcile_rollout(s, ro)
        except Exception:  # noqa: BLE001
            pass
        out.append(ro)
    return {"plane": "rollouts", "rollouts": out, **error}


def _rollout_sw_compare(s, doc: dict) -> list[dict]:
    """Which of the rollout's devices already run its version, by what each reports to Mender:
    [{machine, current, target, at_target}]."""
    from .artifacts import parse_name
    m = mender_client(s)
    tgt = doc.get("target", {}) or {}
    group, fleet = tgt.get("group"), tgt.get("fleet")
    devices = (resolve_fleet(m, fleet) if fleet
               else (m.device_ids_in_group(group) if group else []))
    by_id = {d.get("id"): _flatten(d) for d in m.devices()}
    to_version, app = str(doc.get("to_version", "")), doc.get("app")
    out = []
    for did in devices:
        d = by_id.get(did)
        if not d:
            continue
        has = parse_name(str(d.get("artifact") or ""))
        cur = has["version"] if has["app"] == app else None
        out.append({"machine": d.get("name") or did, "current": cur or "", "target": to_version,
                    "at_target": bool(cur) and cur == to_version, "state": ""})
    return out


def _reconcile_rollout(s, doc: dict) -> dict:
    """Advance a rollout's phase/overall status from the LIVE Mender deployment
    state. A phase is stored `deploying` at launch and only an explicit `advance`
    ever moved it — so a phase whose Mender deployment already FINISHED stayed
    `deploying` and the rollout `in_progress` forever (a 1-phase rollout could
    never reach `completed`). Here: for each `deploying` phase read its Mender
    deployment; finished(no failures) → `done`, finished-with-failures → `failed`.
    If no phase is still queued/deploying, the rollout is `completed` (or `failed`
    if any phase failed). Persists only when something actually changed."""
    phases = doc.get("phases", []) or []
    if doc.get("status") in ("aborted", "completed"):
        return doc
    m = mender_client(s)
    changed = False
    for ph in phases:
        if ph.get("status") != "deploying":
            continue
        dep_id = ph.get("deployment_id")
        if not dep_id:
            continue
        try:
            dep = m.deployment_status(dep_id)
        except Exception:  # noqa: BLE001
            continue                       # transient — leave as deploying
        if dep.get("status") != "finished":
            continue                       # still in flight
        stats = (dep.get("statistics") or {})
        st = stats.get("status", stats) if isinstance(stats, dict) else {}
        failed = (st.get("failure", 0) or 0) + (st.get("aborted", 0) or 0)
        ph["status"] = "failed" if failed else "done"
        changed = True
    if changed:
        pending = [p for p in phases if p.get("status") in ("queued", "deploying")]
        if any(p.get("status") == "failed" for p in phases) and not pending:
            doc["status"] = "failed"
        elif not pending:
            doc["status"] = "completed"
        else:
            doc["status"] = "in_progress"
        try:
            plane_client(s).save_rollout(doc.get("name", ""), doc)
        except Exception:  # noqa: BLE001
            pass                           # best-effort; the reconciled view still returns
    return doc


@router.get("/rollouts/{name}")
def get_rollout(name: str) -> dict:
    """A single named rollout entity (the live plan + status), plus a per-machine
    SW patch-compare (`sw`): each targeted board's installed current_version vs the
    rollout's to_version, so the operator sees which boards are already at target
    and which are behind. Best-effort — `sw` is [] when com is unreachable.

    Reconciles phase/overall status from the live Mender deployment state first, so
    a phase whose deployment finished flips deploying→done (and a 1-phase rollout
    reaches `completed`) without an explicit advance."""
    s = settings()
    doc = plane_client(s).fetch_rollout(name)
    if not doc:
        raise HTTPException(status_code=404, detail=f"no rollout '{name}'")
    doc = _reconcile_rollout(s, doc)
    doc["sw"] = _rollout_sw_compare(s, doc)
    return doc


@router.get("/{dep_id}")
def deployment(dep_id: str) -> dict:
    s = settings()
    m = mender_client(s)
    try:
        return {"deployment": m.deployment_status(dep_id),
                "statistics": m.deployment_statistics(dep_id)}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mender deployment {dep_id}: {e}")


# A deployment's device list, cached once every device in it is in a terminal
# state (it never changes after that). The OTA history matches a deployment to a
# device by THIS list, not by the deployment's name.
_DEVICE_TERMINAL = {"success", "failure", "aborted", "noartifact",
                    "already-installed", "decommissioned"}
_device_list_cache: dict[str, list] = {}


# presigned-URL secrets in a device log (the artifact download URL): shown as ***
_AMZ_SECRET_RE = re.compile(r"(X-Amz-(?:Credential|Signature)=)[^&\s\"'<>]*")


def redact_log(log: str) -> str:
    """A device log with the X-Amz-Credential / X-Amz-Signature query values redacted."""
    return _AMZ_SECRET_RE.sub(r"\1***", log or "")


# theia-swp's rollback line in the device log: "ROLLBACK current → releases/<rel>"
_ROLLBACK_RE = re.compile(r"ROLLBACK current\s*(?:->|→)\s*(?:releases/)?(\S+)")


def rolled_back_to(log: str) -> str | None:
    """The release a device rolled back to, from its update log (None if it did not)."""
    hit = _ROLLBACK_RE.search(log or "")
    return hit.group(1) if hit else None


# theia-update refused it before anything was changed: "nothing to take back: the board still runs releases/<rel>"
_STILL_RE = re.compile(r"theia-update: nothing to take back: the board still runs (?:releases/)?(\S+)")


def still_on(log: str) -> str | None:
    """The release a device never left, when it refused the update (None if it did not)."""
    hit = _STILL_RE.search(log or "")
    return hit.group(1) if hit else None


# device-log lines that say nothing about WHY an update failed
_LOG_NOISE = ("Sending status update", "Running mender-update", "Deployment with ID",
              "Installing artifact", "theia-swp: no ", "supervisor restarted")
_LOG_PREFIX_RE = re.compile(r"^\d{4}-\d\d-\d\d \S+ [+-]\d{4} \S+ ")
_LOG_MEANINGFUL_RE = re.compile(r"^error:|FAILED|ROLLBACK|refus|denied|mismatch")


def failure_lines(log: str, n: int = 4) -> list[str]:
    """The last `n` meaningful lines of a device update log (errors, the update module's stderr, the
    commit-gate verdict, the rollback), timestamps and the 'Update Module output' wrapper dropped,
    redacted. Falls back to the last non-noise lines when nothing stands out."""
    lines = []
    for raw in redact_log(log).splitlines():
        ln = _LOG_PREFIX_RE.sub("", raw.strip())
        ln = re.sub(r"^(info|error|warning): Update Module output \((stdout|stderr)\): ",
                    lambda mm: "error: " if mm.group(2) == "stderr" else "", ln)
        if ln and not any(x in ln for x in _LOG_NOISE):
            lines.append(ln[:300])
    hits = [ln for ln in lines if _LOG_MEANINGFUL_RE.search(ln)]
    return (hits or lines)[-n:]


def deployment_device_list(m, dep_id: str, dep_status: str | None = None) -> list[dict]:
    """The devices of a Mender deployment ([{id, status, log, ...}]), kept once the DEPLOYMENT has ended
    (`dep_status`, read before this call). That all rows are ended is not enough: Mender lists a device only
    when it has asked, so the second of two devices may still be missing.
    A FAILED device with a log also gets `rolled_back_to` (the release theia-swp
    restored), `still_on` (it refused the update and never left that one) and `reason` (the last meaningful log lines, redacted), read once from its log."""
    from .. import fleetbind
    person = fleetbind.CALLER.get() is not None       # a person reads through the bound client, never the cache:
    hit = None if person else _device_list_cache.get(dep_id)     # the cache holds what the host read, every fleet's
    if hit is not None:
        return hit
    rows = m.deployment_devices(dep_id) or []
    complete = True
    for r in rows:
        if r.get("status") == "failure" and r.get("log"):
            try:
                log = m.deployment_device_log(dep_id, r.get("id"))
                r["rolled_back_to"] = rolled_back_to(log)
                r["still_on"] = still_on(log)
                r["reason"] = failure_lines(log)
            except Exception:  # noqa: BLE001
                complete = False          # read the log again next time
    if not person and dep_status in ("finished", "aborted") and complete and rows and all(
            r.get("status") in _DEVICE_TERMINAL for r in rows):
        _device_list_cache[dep_id] = rows
    return rows


@router.get("/{dep_id}/devices")
def deployment_devices(dep_id: str) -> dict:
    """Per-device status within a Mender deployment — WHICH device is failing,
    not just the rollup counts. (Mender API detail the GUI summary hides.)"""
    s = settings()
    try:
        return {"devices": deployment_device_list(mender_client(s), dep_id)}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mender devices {dep_id}: {e}")


@router.get("/{dep_id}/devices/{device_id}/log")
def deployment_device_log(dep_id: str, device_id: str) -> dict:
    """The on-device OTA update LOG (the theia-swp/theia-release update-module
    output the device reported) — the 'Mender log' our GS UI lacked. Empty when
    the device hasn't reported one yet."""
    s = settings()
    try:
        log = mender_client(s).deployment_device_log(dep_id, device_id)
        # the UI shows it: no presigned-URL credential / signature in the page
        return {"deployment_id": dep_id, "device_id": device_id, "log": redact_log(log)}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502,
                            detail=f"mender device log {dep_id}/{device_id}: {e}")


# ── APP rollout: one artifact to chosen devices (spec hil-app-ota G2c/G3) ─────
_IN_FLIGHT = {"pending", "downloading", "installing", "rebooting", "pause_before_installing",
              "pause_before_committing", "pause_before_rebooting"}
_ROLLOUT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:+-]{0,99}$")


def _device_outcome(r: dict) -> str:
    """success | rolled_back | refused | failure | aborted | in_progress, for one device row."""
    st = r.get("status") or "pending"
    if st in ("success", "already-installed"):
        return "success"
    if st == "failure":
        return "rolled_back" if r.get("rolled_back_to") else "refused" if r.get("still_on") else "failure"
    if st == "aborted":
        return "aborted"
    if st in ("noartifact", "decommissioned"):
        return "failure"
    return "in_progress"


def _target_ids(dep: dict) -> list[str]:
    """The device ids a deployment was created for (its filter's `id $in` term)."""
    for t in ((dep.get("filter") or {}).get("terms") or []):
        if t.get("attribute") == "id" and isinstance(t.get("value"), list):
            return [str(v) for v in t["value"]]
    return []


class AppRolloutRequest(BaseModel):
    artifact_name: str               # a Mender artifact (GET /api/artifacts)
    devices: list[str]               # Mender device ids (or Fleet names); one device = HIL
    name: str | None = None          # the deployment name; default gs-ui:<artifact>:<devices>:<UTC time>
    check_only: bool = False         # only say which devices it fits (gs_api/checks.py); nothing is sent


@router.post("/app", status_code=201, dependencies=[Depends(require_key)])
def create_app_rollout(req: AppRolloutRequest) -> dict:
    """Roll out ONE Mender artifact to the chosen devices (the HIL path: one device). Checks before
    Mender: the artifact exists, every device is an accepted Mender device of a compatible device type,
    and (G3) an app SWP's required runtime is the one each device's base runtime provides (the
    base_version from the Fleet data) — 422 with the reason otherwise. An UNSIGNED artifact is
    allowed (the rig refuses it); the answer says `signed: false`.

    Where the station has a check for this kind of update (gs_api/checks.py), each device has its own answer: those that it does not
    fit get nothing and are in `refused` with the reason, the others get it. 422 when it fits none."""
    from fastapi import Response
    from ..checks import refusals
    from . import rigs
    from .artifacts import list_summaries, runtime_refusal
    s = settings()
    m = mender_client(s)
    if not req.artifact_name.strip():
        raise HTTPException(status_code=422, detail="artifact_name: required")
    want = list(dict.fromkeys(d.strip() for d in req.devices if d and d.strip()))
    if not want:
        raise HTTPException(status_code=422, detail="devices: pick at least one target device")
    if len(want) > 100:
        raise HTTPException(status_code=422, detail="devices: at most 100 per rollout")
    if req.name is not None and not _ROLLOUT_NAME_RE.match(req.name):
        raise HTTPException(status_code=422,
                            detail="name: letters, digits, space and . _ : + - only, up to 100")
    try:
        arts = [a for a in list_summaries(m) if a["name"] == req.artifact_name]
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mender artifacts: {e}")
    if not arts:
        raise HTTPException(status_code=404, detail=f"no artifact '{req.artifact_name}' on the Mender server")
    if any(a["together"] for a in arts):
        raise HTTPException(status_code=422, detail=f"{req.artifact_name} belongs to an update of several boards: "
                                                    "start it from Vehicles")
    art = arts[0]
    dev_types = {t for a in arts for t in a["device_types"]}
    signed = all(a["signed"] for a in arts)

    rows = [r for r in rigs.fleet(Response(), com=False) if r.get("mender_id")]
    by_id = {r["mender_id"]: r for r in rows}
    by_name: dict[str, list] = {}
    for r in rows:
        by_name.setdefault(r["name"], []).append(r)
    try:
        inv = {d.get("id"): d for d in m.devices()}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mender inventory: {e}")
    from ..clients import _attr_raw
    targets, refused = [], []
    for d in want:
        named = by_name.get(d, [])
        if d not in by_id and len(named) > 1:
            raise HTTPException(status_code=422,
                                detail=f"device '{d}': {len(named)} devices have this name; give the Mender device id")
        row = by_id.get(d) or (named[0] if named else None)
        if not row:
            raise HTTPException(status_code=422, detail=f"device '{d}': not a Mender device in the fleet")
        if row.get("auth_status") != "accepted":
            raise HTTPException(status_code=422,
                                detail=f"device {row['name']}: not accepted in Mender ({row.get('auth_status')})")
        dt = _attr_raw(inv.get(row["mender_id"]) or {}, "device_type")
        dts = {str(x) for x in (dt if isinstance(dt, list) else [dt]) if x}
        if dev_types and dts and not (dts & dev_types):
            raise HTTPException(status_code=422,
                                detail=(f"device {row['name']} is device type {', '.join(sorted(dts))}; "
                                        f"{req.artifact_name} is for {', '.join(sorted(dev_types))}"))
        why = runtime_refusal(art, row["name"], row.get("base_version"))
        if why:
            refused.append(why)
        targets.append(row)
    if refused:
        raise HTTPException(status_code=422, detail="runtime mismatch: " + "; ".join(refused))
    try:
        no = refusals(m, req.artifact_name, [r["mender_id"] for r in targets])
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"the check: {e}")
    not_fit = [{"id": r["mender_id"], "name": r["name"], "why": no[r["mender_id"]]} for r in targets if r["mender_id"] in no]
    targets = [r for r in targets if r["mender_id"] not in no]
    if req.check_only:
        return {"id": None, "artifact_name": req.artifact_name, "kind": art["kind"], "signed": signed,
                "devices": [{"id": r["mender_id"], "name": r["name"]} for r in targets], "refused": not_fit}
    if not targets:
        raise HTTPException(status_code=422, detail=f"{req.artifact_name} fits none: " + "; ".join(f"{x['name']}: {x['why']}" for x in not_fit))
    ids = [r["mender_id"] for r in targets]
    names = [r["name"] for r in targets]
    # the time makes it a name of its own: the same update to the same devices again is another rollout
    at = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    name = req.name or f"gs-ui:{req.artifact_name}:{'+'.join(names)}"[:100 - len(at) - 1] + ":" + at
    try:
        dep_id = m.create_deployment(name, req.artifact_name, ids)
    except HTTPException:
        raise                                            # the station's own refusal (fleet, signature): as it is
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"create deployment: {e}")
    return {"id": dep_id, "name": name, "artifact_name": req.artifact_name, "kind": art["kind"],
            "signed": signed, "devices": [{"id": i, "name": n} for i, n in zip(ids, names)], "refused": not_fit}


@router.get("/{dep_id}/outcome")
def deployment_outcome(dep_id: str) -> dict:
    """A deployment's per-device progress + outcome, for the Rollout detail (polled): each target
    device with its Mender status and outcome — success / rolled_back (to `rolled_back_to`) / failure
    (`reason`: the last meaningful lines of its update log, redacted) / in_progress. A target that has
    not checked in yet is `pending`. `final` = nothing will change any more.
    `waiting`: the devices the deployment still waits for because they have not asked the server since it
    was made (a device that asks is handed the deployment and leaves `pending`), and `age_s`, how long ago
    that was by this server's clock: a board that is switched off reads otherwise like one that downloads."""
    s = settings()
    m = mender_client(s)
    try:
        dep = m.deployment_status(dep_id)
        rows = deployment_device_list(m, dep_id, dep.get("status"))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mender deployment {dep_id}: {e}")
    names: dict[str, str] = {}
    own: dict[str, dict] = {}                  # what tells two devices of one host name apart
    try:
        for d in m.devices():
            f = _flatten(d)
            names[d.get("id")] = f.get("name") or d.get("id")
            a = f.get("attributes") or {}      # as the fleet's row has them (rigs.fleet): never the host name
            own[d.get("id")] = {"own_name": a.get("name") or a.get("device_id"),
                                "mac": f.get("mac") or a.get("mac")}
    except Exception:  # noqa: BLE001
        pass                                   # names are cosmetic
    seen = {r.get("id") for r in rows}
    devs = []
    # a target Mender does not list has not asked. Mender ends a deployment by itself only when every target has
    # a result, so in an ended one it was a person's Abort (recorded as `finished`), and this device is never
    # handed it: `aborted`, not `pending` (it read "in progress" for ever)
    never = "aborted" if dep.get("status") in ("finished", "aborted") else "pending"
    for r in list(rows) + [{"id": i, "status": never} for i in _target_ids(dep) if i not in seen]:
        st = r.get("status") or "pending"
        devs.append({"id": r.get("id"), "name": names.get(r.get("id"), r.get("id")), "status": st,
                     **own.get(r.get("id"), {"own_name": None, "mac": None}),
                     "outcome": _device_outcome(r), "rolled_back_to": r.get("rolled_back_to"),
                     "still_on": r.get("still_on"),
                     "reason": r.get("reason") or [], "started": r.get("started"),
                     "finished": r.get("finished")})
    outs = [d["outcome"] for d in devs]
    dep_done = dep.get("status") in ("finished", "aborted")
    if not dep_done or "in_progress" in outs:
        overall = "in_progress"
    elif not devs:
        overall = "aborted" if dep.get("status") == "aborted" else "failure"
    elif all(o == "success" for o in outs):
        overall = "success"
    elif "failure" in outs:
        overall = "failure"
    elif "rolled_back" in outs:
        overall = "rolled_back"
    elif "refused" in outs:
        overall = "refused"
    elif "aborted" in outs:                    # some kept it, some were never reached: not "success"
        overall = "aborted"
    else:
        overall = outs[0]
    stats = dep.get("statistics") or {}
    waiting = [] if dep_done else [{"id": d["id"], "name": d["name"]} for d in devs if d["status"] == "pending"]
    made = _epoch(dep.get("created"))
    return {"id": dep_id, "name": dep.get("name"), "artifact_name": dep.get("artifact_name"),
            "status": dep.get("status"), "created": dep.get("created"), "finished": dep.get("finished"),
            "statistics": stats.get("status", stats) if isinstance(stats, dict) else {},
            "outcome": overall, "final": overall != "in_progress", "devices": devs,
            "waiting": waiting, "age_s": None if made is None else max(0, int(time.time() - made))}


@router.get("/artifacts/list")
def artifacts() -> dict:
    """Artifacts uploaded to the Mender GW (what CAN be deployed)."""
    s = settings()
    try:
        return {"artifacts": mender_client(s).list_artifacts()}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mender artifacts: {e}")


# ── BASE deployment (colony) + the base-state mirror into Mender ─────────────
def _mender_device_for_rig(s, m, rig: str, device_id: str | None = None) -> dict | None:
    """Map a colony rig → its Mender device for the base-state mirror. An explicit
    Mender device id (the caller knows it) wins. Else the robust key is the rig's
    `ansible_host` IP (registry) matched against the device's reported ipv4_* (the
    rpi4 reports hostname=raspberrypi, NOT the rig name 'central', so a name match
    alone fails). Then an EXACT match of the rig on the device's name / identity
    device_id / hostname / machine tag, and last the old fuzzy name match."""
    devs = m.devices()
    if device_id:
        dev = next((d for d in devs if d.get("id") == device_id), None)
        if dev:
            return dev
    rig_ip = None
    try:
        rinfo = next((r for r in colony_client(s).rigs() if r.get("name") == rig), {})
        rig_ip = str(rinfo.get("ansible_host") or "")
    except Exception:  # noqa: BLE001
        pass
    rigl = rig.lower()

    def _attrs(d):
        return {a["name"]: (a["value"][0] if isinstance(a["value"], list) and a["value"]
                            else a["value"]) for a in d.get("attributes", []) or []}
    # by IP (authoritative): any ipv4_* attr whose address equals the rig host
    if rig_ip:
        for d in devs:
            for k, v in _attrs(d).items():
                if k.startswith("ipv4") and str(v).split("/")[0] == rig_ip:
                    return d
    # by exact name: the operator name tag, the identity device_id (a provision
    # passes the identity as the rig), the hostname, the machine tag. The hostname
    # alone is not enough: the AI-64 reports hostname=BeagleBone, name=ai64-proto.
    for d in devs:
        attrs = _attrs(d)
        idd = d.get("identity_data") or {}
        cands = [attrs.get("name"), attrs.get("device_id"),
                 idd.get("device_id") if isinstance(idd, dict) else None,
                 attrs.get("hostname"), attrs.get("machine")]
        if rigl in {str(c).lower() for c in cands if c}:
            return d
    # by name/hostname (fuzzy fallback)
    for d in devs:
        attrs = _attrs(d)
        cand = str(attrs.get("machine") or attrs.get("hostname")
                   or attrs.get("name") or "").lower()
        if cand and (cand == rigl or rigl in cand or cand in rigl):
            return d
    return None


class BaseDeployRequest(BaseModel):
    rig: str
    kind: str = "orchestrate"        # provision | orchestrate
    schedule: float | None = None
    mirror: bool = True              # write the base-state tags on finish
    ip: str | None = None            # explicit target IP (preauth device w/ no
                                     # local_ip → the Deploy prompt supplies it)
    device_id: str | None = None     # the Mender device, to record local_ip on
    user: str | None = None          # the ssh user on the rig (ansible_user); colony's inventory default otherwise
    role: str | None = None          # the S3 manifest slice (master | zonal); provision defaults to master
    runtime_version: str | None = None  # provision/orchestrate: the theia-runtime build to take from S3
    run: str | None = None           # provision: the station's signed run for this unit (gs_api/stationrun.py)
    scope: dict | None = None        # cleanup SCOPE {app, runtime, mender} (bools);
                                     # None → colony defaults (app+runtime).


@router.post("/base", dependencies=[Depends(require_key)])
def deploy_base(req: BaseDeployRequest) -> dict:
    """Run a BASE deployment via colony-api, then MIRROR the result into the rig's
    Mender device tags (base_version / base_authority=colony / base_deployed_at) so
    Mender UX reflects what colony drove (design §5). Synchronous for a lab fleet:
    trigger → poll-to-finish → mirror. A scheduled deploy returns immediately (the
    mirror then happens on a later /base/{id}/mirror or the next poll)."""
    import time
    s = settings()
    col = colony_client(s)
    # Per-device IP: if the operator supplied an IP (a preauth device with no
    # local_ip), record it as the device's local_ip tag (we DON'T assume it stays
    # reachable) and use it as the colony host override. Otherwise colony resolves
    # the host from the registry (legacy) — see project-preauth-device-workflow.
    if req.ip and req.device_id:
        try:
            mender_client(s).set_tags(req.device_id, {"local_ip": req.ip})
        except Exception:  # noqa: BLE001
            pass            # tag is best-effort; the deploy still uses the IP
    # cleanup scope → ansible clean_app/clean_runtime/clean_mender flags.
    extra = None
    if req.kind == "cleanup" and req.scope is not None:
        extra = {f"clean_{k}": bool(v) for k, v in req.scope.items()
                 if k in ("app", "runtime", "mender")}
        # colony registry-free needs a role even for cleanup; it is role-agnostic
        # (the clean_* flags don't depend on the manifest slice) — default master.
        extra["role"] = "master"
    # registry-free colony needs a role for EVERY kind (it 'needs BOTH --host and --role'): /base passed one
    # only for cleanup, so a provision through the GS could not start.
    if req.kind in ("provision", "orchestrate"):
        extra = dict(extra or {})
        extra["role"] = req.role or "master"
        extra.update(vehicle_of_rig(req.rig, extra["role"]))
        if req.runtime_version:
            extra["runtime_version"] = req.runtime_version
        if req.kind == "provision":
            extra["mender_device_id"] = req.rig      # the rig's Mender identity (device_id); Connect accepts by it
        if req.user:
            if not req.user.replace("-", "").replace("_", "").isalnum():
                raise HTTPException(status_code=422, detail="user: letters, digits, - and _ only")
            extra["ansible_user"] = req.user
    # Resolve the host: the explicit ip, else the device's reachable_ip from Mender
    # inventory. colony is registry-free — without a host it 404s "no rig in the
    # registry", which otherwise bubbles up as a raw 500 (the GS UI then chokes on
    # the non-JSON body: "Unexpected token 'I', Internal S...").
    host = req.ip
    if not host and req.device_id:
        try:
            dev = next((d for d in mender_client(s).devices()
                        if d.get("id") == req.device_id), None)
            if dev:
                host = _flatten(dev).get("reachable_ip")
        except Exception:  # noqa: BLE001
            pass
    # ENROLLMENT through the GS: a provision also joins the rig to the fleet VPN. The GS mints the per-rig key
    # (single-use, tag:fleet-rig, short-lived) and hands it to colony as a deployment secret; colony reports the
    # rig's tailnet address, recorded below as remote_ip (ops prefer remote_ip over local_ip).
    secrets = None
    vpn_note = "n/a"
    if req.kind == "provision" and req.schedule:
        # the VPN key is minted now and lives 1 h; the tailnet IP is recorded when the play ends
        raise HTTPException(status_code=422, detail="a provision cannot be scheduled: run it now")
    if req.kind == "provision":
        from .. import fleetbind, vpn
        # PROVISIONING IS A STATION'S DEED: the run a station signed for this unit, asked of the signer before
        # anything is done (no key is minted and no play starts without it). It goes to colony as a secret of
        # the run; the play shows it to the signer with the board's request (tasks/pki-enroll.yml).
        fleetbind.station_run(req.run or "", req.rig)
        secrets = {"provision_run": req.run}
        if vpn.enabled():
            try:
                secrets["vpn_authkey"] = vpn.mint_rig_key(req.rig)
                vpn_note = "key minted"
            except HTTPException:
                raise
            except Exception as e:  # noqa: BLE001
                raise HTTPException(status_code=502, detail=f"fleet VPN: cannot mint the rig key: {e}")
        else:
            vpn_note = "not configured (TS_API_TOKEN_FILE): provision WITHOUT the VPN join"
    try:
        dep = col.create(req.rig, req.kind, req.schedule, host=host, extra=extra, secrets=secrets)
    except Exception as e:  # noqa: BLE001
        # Turn a colony error (404 no-rig / no-host, connection refused, …) into a
        # clean JSON 502 so the GS UI shows a message instead of failing JSON.parse.
        # colony's body is NEVER relayed (an older colony echoed the request, the VPN key included, in its 422):
        # a fixed message + the status, the body redacted in the GS log only.
        from .rigs import _colony_failed
        err = _colony_failed(req.kind, req.rig, e)
        raise HTTPException(status_code=502,
            detail=err.detail
                   + ("" if host else " (no reachable IP for the device — "
                      "pass an IP or add the device to the VPN)"))
    did = dep["id"]
    if req.schedule:          # future-dated → don't block; mirror later
        return {"deployment": dep, "mirrored": False, "note": "scheduled; mirror on finish"}
    # poll to finish (orchestrate ~60s; cap a few minutes)
    deadline = time.time() + 600
    while time.time() < deadline:
        dep = col.deployment(did)
        if dep.get("status") == "finished":
            break
        time.sleep(3)
    stats = (dep.get("statistics") or {}).get("status", {})
    ok = stats.get("success", 0) > 0 and stats.get("failure", 0) == 0
    mirrored = False
    vpn_ip = dep.get("vpn_ip")
    if vpn_ip and req.device_id:
        try:
            mender_client(s).set_tags(req.device_id, {"remote_ip": vpn_ip})
            vpn_note = f"joined: remote_ip {vpn_ip}"
        except Exception:  # noqa: BLE001
            vpn_note = f"joined ({vpn_ip}) but the remote_ip tag was not written"
    elif vpn_ip:
        vpn_note = f"joined: {vpn_ip}"
    elif vpn_note == "key minted" and ok:
        ok = False                       # a key was handed over but colony reported no tailnet address
        vpn_note = "key minted but colony reported no VPN address (old colony-api image, or the join was skipped)"
    _scope = req.scope or {"app": True, "runtime": True}
    if req.kind == "cleanup" and ok and _scope.get("runtime", True):
        # the device was deprovisioned — drop the colony base-state tags so the
        # Fleet UI stops showing a stale base_version. Keep the operator tags
        # (name / local_ip / remote_ip / device_type); the PUT replaces ALL
        # tags, so re-set the keepers. (artifact_name is device-reported
        # inventory — it self-corrects to 'unprovisioned' on the device's next
        # mender-update inventory submit; we can't clear it from here.)
        try:
            m = mender_client(s)
            # Prefer the explicit device_id (exact); fall back to rig-name match.
            dev = None
            if req.device_id:
                dev = next((d for d in m.devices() if d.get("id") == req.device_id), None)
            if not dev:
                dev = _mender_device_for_rig(s, m, req.rig)
            if dev:
                # read the RAW tags (scope=tags); drop ONLY the base-state keys
                # colony mirrored, keep every other operator tag verbatim
                # (local_ip / remote_ip / name / device_type / group / ...).
                drop = {"base_version", "base_authority", "base_kind",
                        "base_deployed_at", "base_status"}
                keep = {}
                for a in dev.get("attributes", []) or []:
                    if a.get("scope") != "tags" or a.get("name") in drop:
                        continue
                    v = a.get("value")
                    keep[a["name"]] = v[0] if isinstance(v, list) and v else v
                # replace=True: this is a base-state CLEAR (drop the
                # base_* keys), so a full rewrite is intended — the new
                # merge default would keep the dropped keys.
                m.set_tags(dev["id"], keep, replace=True)
        except Exception:  # noqa: BLE001
            pass            # tag-clear is best-effort; cleanup already ran
    elif req.mirror and ok:
        mirrored = _mirror_base_state(s, req.rig, dep, req.device_id)
    return {"deployment": dep, "ok": ok, "mirrored": mirrored, "vpn": vpn_note}


def _mirror_base_state(s, rig: str, dep: dict, device_id: str | None = None) -> bool:
    """Write the base-state tags onto the rig's Mender device after a successful
    orchestrate: base_version = the runtime_version colony installed, base_status,
    base_deployed_at, and the cluster identity (machine = the machine name the rig
    reports in ListMachines, machine_instance). Authority is colony. A PROVISION lays
    no runtime (its runtime_version only says where the update modules come from): it
    writes the cluster identity alone.

    colony keeps runtime_version / role / machine_instance in the deployment's
    `extra` (registry-free colony has no rig record); read the deployment first,
    the top level and the old rig registry as fallbacks."""
    import time
    m = mender_client(s)
    dev = _mender_device_for_rig(s, m, rig, device_id)
    if not dev:
        return False
    extra = dep.get("extra") or {}
    ver = dep.get("runtime_version") or extra.get("runtime_version")
    # the machine name the rig reports is its manifest machine = the role slice
    # colony installed (master | zonal), not the GS device name (ai64-proto).
    machine = dep.get("machine") or extra.get("machine") or extra.get("role")
    machine_instance = extra.get("machine_instance")
    try:
        rinfo = next((r for r in colony_client(s).rigs() if r.get("name") == rig), {})
        ver = ver or rinfo.get("runtime_version")
        machine = machine or rinfo.get("machine")
        if machine_instance is None:
            machine_instance = rinfo.get("machine_instance")
    except Exception:  # noqa: BLE001
        pass
    finished = dep.get("finished")
    base = {} if dep.get("kind") == "provision" else {
        "base_version": ver or "unknown",
        "base_kind": dep.get("kind", "orchestrate"),
        "base_deployed_at": str(int(finished if isinstance(finished, (int, float))
                                    else time.time())),
        "base_status": "success",
    }
    try:
        m.set_tags(dev["id"], {
            **base,
            "base_authority": "colony",
            # the cluster identity — lets the Fleet tri-state match a Mender device
            # to a ListMachines entry by INSTANCE (robust to the m<N> name fallback)
            # or by the reported machine name.
            "machine": machine or rig,
            "machine_instance": str(machine_instance if machine_instance is not None else "0"),
        })
        return True
    except Exception:  # noqa: BLE001
        return False


@router.post("/base/{did}/mirror", dependencies=[Depends(require_key)])
def mirror_base(did: str, rig: str) -> dict:
    """Mirror a (already-finished) colony deployment's base-state into Mender tags.
    Used for scheduled deploys whose finish wasn't awaited inline."""
    s = settings()
    dep = colony_client(s).deployment(did)
    return {"mirrored": _mirror_base_state(s, rig, dep), "deployment_id": did}


class DeployRequest(BaseModel):
    artifact_name: str
    # Target EITHER a fleet (device_type — the default, device-by-device) OR a
    # Mender group. Exactly one is used; fleet wins if both are set.
    fleet: str | None = None
    group: str | None = None
    name: str | None = None


@router.post("", dependencies=[Depends(require_key)])
def create_deployment(req: DeployRequest) -> dict:
    """Roll out <artifact_name> to a fleet (device_type, device-by-device) or a
    Mender group. Returns the new deployment id. Mutating → X-GS-Key gated."""
    s = settings()
    m = mender_client(s)
    target = req.fleet or req.group
    if not target:
        raise HTTPException(status_code=400, detail="need a fleet or group to target")
    try:
        devices = (resolve_fleet(m, req.fleet) if req.fleet
                   else m.device_ids_in_group(req.group))
        if not devices:
            raise HTTPException(
                status_code=400,
                detail=f"no devices match {'fleet' if req.fleet else 'group'} "
                       f"'{target}' (enrolled?)")
        refuse_together(m, req.artifact_name)
        name = req.name or f"theia-{req.artifact_name}-{target}"
        dep_id = m.create_deployment(name, req.artifact_name, devices)
        return {"id": dep_id, "name": name, "devices": len(devices),
                "target": target, "artifact_name": req.artifact_name}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"create deployment: {e}")


# ── Phased rollouts (P6): a STATEFUL, NAMED entity on S3 (theia-rollouts) ───────
# A rollout is a phased UPGRADE (or downgrade) of an APP group from its installed
# SWP version to a new one. It is a named artifact — s3://theia-rollouts/<name>/
# index.json — so it survives a GS reload, is server-observable, and advance/abort
# key on the NAME (re-read the plan from S3). Rollouts are APP-PLANE ONLY: they
# reference an app SWP artifact (authority="app"); the base/runtime plane is
# re-provisioned by colony, never rolled.
def _semver_tuple(v: str) -> tuple:
    """<ver>[-<abi>] → numeric semver tuple (abi stripped). Non-numeric → (0,)."""
    core = (v or "").split("-", 1)[0]
    try:
        return tuple(int(x) for x in core.split("."))
    except ValueError:
        return (0,)


def _direction(frm: str, to: str) -> str:
    """upgrade | downgrade | same, from comparing the two SWP semvers."""
    a, b = _semver_tuple(frm), _semver_tuple(to)
    if b > a:
        return "upgrade"
    if b < a:
        return "downgrade"
    return "same"


def _swp_entry(s, app: str, version: str) -> dict | None:
    """The published SWP catalog row for <app>-<version> (abi-tolerant match), or
    None. Used to (a) prove the target is an APP artifact and (b) read its abi."""
    want = _semver_tuple(version)
    for row in plane_client(s).swp_catalog():
        if row.get("_error"):
            continue
        if row.get("app") != app:
            continue
        if _semver_tuple(row.get("version", "")) == want:
            return row
    return None


def _device_base_version(m, device_id: str) -> str | None:
    """A device's installed base runtime — the colony base-state mirror tag
    `base_version` (the runtime-compat key). Mirrors planes.py._device_base_version."""
    for d in m.devices():
        if d.get("id") == device_id:
            for a in d.get("attributes", []) or []:
                if a.get("name") == "base_version":
                    v = a.get("value")
                    return v[0] if isinstance(v, list) and v else v
    return None


class RolloutRequest(BaseModel):
    name: str                              # the rollout's IDENTITY (S3 key)
    app: str                               # the app SWP being rolled (app plane)
    to_version: str                        # the SWP version to roll the group TO
    from_version: str | None = None        # the installed version (for direction)
    artifact_name: str | None = None       # Mender artifact; default <app>-<to>
    group: str | None = None
    fleet: str | None = None
    direction: str | None = None           # auto (upgrade|downgrade) if omitted
    phases: int = 2                        # split the target into N sub-groups
    when: str = "now"                     # "now" | "scheduled" (create paused)


def _rollout_targets(m, req) -> list[str]:
    if req.fleet:
        return resolve_fleet(m, req.fleet)
    if req.group:
        return m.device_ids_in_group(req.group)
    return []


def _chunk(seq: list, n: int) -> list[list]:
    """Split into n near-equal contiguous chunks (sub-groups). n>=1."""
    n = max(1, min(n, len(seq) or 1))
    k, r = divmod(len(seq), n)
    out, i = [], 0
    for j in range(n):
        size = k + (1 if j < r else 0)
        out.append(seq[i:i + size]); i += size
    return [c for c in out if c]


@router.post("/rollouts", dependencies=[Depends(require_key)])
def create_rollout(req: RolloutRequest) -> dict:
    """Create a NAMED, STATEFUL rollout (UF Rollout, trimmed for a lab fleet):
    split the target group/fleet into N sequential sub-groups, deploy phase 1 NOW,
    and PERSIST the whole plan + status to s3://theia-rollouts/<name>/index.json.
    Subsequent phases launch via POST /rollouts/advance keyed on the name (the plan
    is re-read from S3 — it survives a GS reload). The operator gates progression
    (no percent thresholds / auto-halt; design §P6). `when=scheduled` builds the
    entity WITHOUT launching phase 1. APP PLANE ONLY — the target must be a
    published app SWP (authority="app"); base/runtime is re-provisioned, not rolled."""
    s = settings()
    m = mender_client(s)
    target = req.fleet or req.group
    if not target:
        raise HTTPException(status_code=400, detail="need a fleet or group to target")
    if not req.name:
        raise HTTPException(status_code=400, detail="a rollout needs a name")
    # Enforce app-plane: the target version must be a published app SWP. This is
    # what makes a rollout an APP upgrade/downgrade and never a base/runtime roll.
    swp = _swp_entry(s, req.app, req.to_version)
    if not swp:
        raise HTTPException(
            status_code=400,
            detail=(f"no published app SWP {req.app}-{req.to_version} on the "
                    "package plane — rollouts target apps only (release it first)"))
    if plane_client(s).fetch_rollout(req.name):
        raise HTTPException(status_code=409,
                            detail=f"rollout '{req.name}' already exists")
    artifact_name = req.artifact_name or f"{req.app}-{req.to_version}"
    refuse_together(m, artifact_name)
    direction = req.direction or _direction(req.from_version or "", req.to_version)
    try:
        devices = _rollout_targets(m, req)
        if not devices:
            raise HTTPException(status_code=400,
                                detail=f"no devices match '{target}'")
        # ── runtime-compat gate (no backward compat) ─────────────────────────
        # A rollout swaps the APP plane on a FIXED runtime. An app deploys ONLY
        # onto a device whose installed base_version == the app SWP's
        # requires_runtime; a mismatch means "update the base (colony) first". A
        # MAJOR SWP (major=true / migration set) is ALWAYS pinned, so this gate is
        # what enforces the migration's runtime dependency.
        need = (swp.get("requires_runtime") or "").strip()
        blocked = []
        if need:
            # Two-plane OTA version rule (theia docs/design/two-plane-ota.md): an SWP
            # is coupled to the runtime at the MAJOR.MINOR level, not the patch. A
            # runtime PATCH (0.3.0 → 0.3.2) is a no-interface binary swap — it must
            # NOT invalidate an SWP pinned to 0.3.0 (the planes are independent on
            # patch). A runtime MINOR change IS an interface change, which forces a
            # new SWP major; that's what this gate enforces. So compare major.minor:
            # the device's runtime minor must equal the SWP's requires_runtime minor.
            # requires_runtime + base_version are both abi-keyed (0.3.0-noble-amd64);
            # take the semver prefix, then major.minor.
            def _mm(v):
                sv = (v or "").split("-", 1)[0]        # drop the abi suffix
                parts = sv.split(".")
                return ".".join(parts[:2]) if len(parts) >= 2 else sv
            need_mm = _mm(need)
            inv = {did: _device_base_version(m, did) for did in devices}
            ok_devices = [did for did in devices if _mm(inv.get(did)) == need_mm]
            blocked = [{"device": did, "base_version": inv.get(did)}
                       for did in devices if _mm(inv.get(did)) != need_mm]
            devices = ok_devices
        if not devices:
            raise HTTPException(
                status_code=409,
                detail=(f"runtime-incompatible: {req.app} {req.to_version} needs "
                        f"base '{need}', but no targeted device runs its major.minor. A runtime PATCH is fine; a MINOR change needs the base updated (colony) first. Update the "
                        f"base (colony) first. Blocked: {blocked}"))
        chunks = _chunk(devices, req.phases)
        plan = [{"phase": i + 1, "devices": c, "count": len(c),
                 "name": f"{req.name}-p{i + 1}", "deployment_id": None,
                 "status": "queued"}
                for i, c in enumerate(chunks)]
        launched = None
        if req.when != "scheduled" and plan:
            plan[0]["deployment_id"] = m.create_deployment(
                plan[0]["name"], artifact_name, plan[0]["devices"])
            plan[0]["status"] = "deploying"
            launched = plan[0]["deployment_id"]
        status = "in_progress" if launched else "scheduled"
        doc = {"app": req.app, "authority": "app",
               "from_version": req.from_version or "",
               "to_version": req.to_version, "direction": direction,
               "artifact_name": artifact_name,
               "target": {"group": req.group, "fleet": req.fleet},
               "abi": swp.get("abi", ""),
               "requires_runtime": need,
               "migration": swp.get("migration", ""),
               "major": bool(swp.get("major", False)),
               "blocked": blocked,
               "phases": plan, "total_devices": len(devices),
               "status": status, "current_phase": 1 if launched else 0}
        # Persist the entity — advance/abort re-read + re-save this same key.
        plane_client(s).save_rollout(req.name, doc)
        return {"name": req.name, **doc, "launched": launched}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"create rollout: {e}")


class AdvanceRequest(BaseModel):
    name: str                       # the rollout's name (S3 key) — the state lives there


@router.post("/rollouts/advance", dependencies=[Depends(require_key)])
def advance_rollout(req: AdvanceRequest) -> dict:
    """Launch the NEXT phase of a NAMED rollout — the operator-gated step. The
    plan lives in S3 (not the client): we re-read s3://theia-rollouts/<name>/, find
    the first phase still `queued`, create its Mender deployment, mark it
    `deploying`, and re-save. When the last phase launches the rollout status
    becomes `completed`. Idempotent-ish: a rollout with no queued phase 400s."""
    s = settings()
    m = mender_client(s)
    pc = plane_client(s)
    doc = pc.fetch_rollout(req.name)
    if not doc:
        raise HTTPException(status_code=404, detail=f"no rollout '{req.name}'")
    if doc.get("status") == "aborted":
        raise HTTPException(status_code=409, detail="rollout is aborted")
    phases = doc.get("phases", [])
    nxt = next((p for p in phases if p.get("status") == "queued"), None)
    if not nxt:
        raise HTTPException(status_code=400, detail="no queued phase to advance")
    if not nxt.get("devices"):
        raise HTTPException(status_code=400, detail="phase has no devices")
    try:
        dep_id = m.create_deployment(nxt["name"], doc["artifact_name"], nxt["devices"])
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"advance rollout: {e}")
    nxt["deployment_id"] = dep_id
    nxt["status"] = "deploying"
    doc["current_phase"] = nxt["phase"]
    remaining = [p for p in phases if p.get("status") == "queued"]
    doc["status"] = "completed" if not remaining else "in_progress"
    pc.save_rollout(req.name, doc)
    return {"name": req.name, "deployment_id": dep_id, "phase": nxt["phase"],
            "count": len(nxt["devices"]), "status": doc["status"]}


@router.post("/rollouts/{name}/abort", dependencies=[Depends(require_key)])
def abort_rollout(name: str) -> dict:
    """Abort a NAMED rollout: abort every phase that has an in-flight Mender
    deployment, mark the entity `aborted`, and re-save. Queued phases just stop."""
    s = settings()
    m = mender_client(s)
    pc = plane_client(s)
    doc = pc.fetch_rollout(name)
    if not doc:
        raise HTTPException(status_code=404, detail=f"no rollout '{name}'")
    aborted = []
    for p in doc.get("phases", []):
        did = p.get("deployment_id")
        if did and p.get("status") in ("deploying", "queued"):
            try:
                m.abort_deployment(did)
                aborted.append(did)
            except Exception:  # noqa: BLE001 — best-effort; already-finished 4xxs
                pass
        if p.get("status") in ("queued", "deploying"):
            p["status"] = "aborted"
    doc["status"] = "aborted"
    pc.save_rollout(name, doc)
    return {"name": name, "aborted_deployments": aborted, "status": "aborted"}


@router.delete("/rollouts/{name}", dependencies=[Depends(require_key)])
def delete_rollout(name: str) -> dict:
    """Delete a rollout entity from S3 (does NOT touch already-launched Mender
    deployments — abort those first if in-flight)."""
    n = plane_client(settings()).delete_rollout(name)
    if not n:
        raise HTTPException(status_code=404, detail=f"no rollout '{name}'")
    return {"name": name, "deleted": n}


@router.post("/{dep_id}/abort", dependencies=[Depends(require_key)])
def abort_deployment(dep_id: str) -> dict:
    """Abort an in-flight deployment (the Mender transport-plane cancel). Devices
    not yet finished stop, and take back what they had begun. Mutating → X-GS-Key gated."""
    s = settings()
    try:
        mender_client(s).abort_deployment(dep_id)
        return {"id": dep_id, "aborted": True}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"abort {dep_id}: {e}")


@router.get("/{dep_id}/rollout")
def rollout(dep_id: str) -> dict:
    """The COMBINED rollout view — both planes for one deployment:
      transport plane: the Mender deployment status + statistics (download/install).
      ECU plane:       what each board's update wrote, and the state machine (over com).
    The ECU plane is best-effort (a rig unreachable over com
    just shows ecu.ok=false)."""
    s = settings()
    m = mender_client(s)
    try:
        dep = m.deployment_status(dep_id)
        stats = m.deployment_statistics(dep_id)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"deployment {dep_id}: {e}")

    ecu = progress_of(_deployment_device_ids(m, dep_id, dep), timeout=4.0)
    return {"transport": {"deployment": dep, "statistics": stats},
            "ecu": ecu}


def _deployment_device_ids(m, dep_id: str, dep: dict) -> list[str]:
    """The device ids a deployment targets. Mender's per-deployment /devices is only
    populated once a device CHECKS IN for the deployment (poll interval), so for a
    fresh/pending deployment it's empty. Then the devices it was created for (its filter),
    so the ECU plane shows the target rigs even before they pick up the artifact; the whole
    fleet (device_type from the artifact's compatibility) only for a deployment that names none."""
    import json
    try:
        st, data, _ = m._req("GET", f"{m.dep}/{dep_id}/devices?per_page=100")  # noqa: SLF001
        if st == 200:
            ids = [d.get("id") for d in json.loads(data or b"[]") if d.get("id")]
            if ids:
                return ids
    except Exception:  # noqa: BLE001
        pass
    named = _target_ids(dep)
    if named:
        return named
    # fallback: the deployment's name encodes the fleet (theia-<artifact>-<fleet>),
    # but simplest + robust — show every enrolled device whose device_type matches
    # the deployment's compatible types. The artifact's compatibility is on the
    # artifact, not the deployment dict, so resolve it; if that's unavailable, show
    # all enrolled rigs (the deployment targeted the fleet).
    compat: list[str] = []
    for art_id in (dep.get("artifacts") or []):
        try:
            st, data, _ = m._req("GET", f"{m.art}/{art_id}")  # noqa: SLF001
            if st == 200:
                compat += json.loads(data or b"{}").get("device_types_compatible", [])
        except Exception:  # noqa: BLE001
            pass
    out = []
    for d in m.devices():
        dt = next((a["value"] for a in d.get("attributes", []) or []
                   if a["name"] == "device_type"), None)
        dtv = dt[0] if isinstance(dt, list) and dt else dt
        if not compat or dtv in compat:
            out.append(d["id"])
    return out


# ── Distribution one-click deploy (UF concept) ───────────────────────────────
# A Distribution = {app(s) + ABI-agnostic runtime version}. Deploying it to a
# rig: (1) resolve the runtime version to the rig's arch/os build, (2) base-deploy
# that runtime via colony, (3) app-deploy each app via Mender. One click, two
# authorities, the requires_runtime gate satisfied by construction.

def _rig_abi(dev: dict) -> str:
    """Infer a rig's runtime ABI suffix (e.g. 'bookworm-arm64', 'focal-arm64')
    from its inventory attrs (os + kernel/arch). Best-effort string match."""
    attrs = dev.get("attributes", {}) or {}
    osr = (attrs.get("os") or "").lower()
    kern = (attrs.get("kernel") or "").lower()
    arch = "arm64" if ("aarch64" in kern or "arm64" in kern or "arm64" in osr) else            ("amd64" if ("x86_64" in kern or "amd64" in kern) else "")
    # distro family
    # LSB codenames — must match the target registry abi_key (targets.bzl):
    # focal/jammy/noble for Ubuntu, bookworm for Debian 12/trixie.
    if "focal" in osr or "20.04" in osr: distro = "focal"
    elif "jammy" in osr or "22.04" in osr: distro = "jammy"
    elif "noble" in osr or "24.04" in osr: distro = "noble"
    elif "bookworm" in osr or "debian gnu/linux 12" in osr: distro = "bookworm"
    elif "trixie" in osr or "debian gnu/linux 13" in osr: distro = "bookworm"  # trixie≈bookworm-arm64 build for now
    else: distro = ""
    return f"{distro}-{arch}".strip("-")


def _resolve_runtime(s, version: str, abi: str) -> str | None:
    """Find the runtime-plane build whose key is <version>-<abi> (or just version
    if no abi). Returns the key, or None if unavailable."""
    try:
        keys = [r.get("key") or r.get("version") for r in plane_client(s).runtime_catalog()
                if "_error" not in r]
    except Exception:  # noqa: BLE001
        keys = []
    want = f"{version}-{abi}" if abi else version
    if want in keys:
        return want
    # fallback: any key starting with the version + matching the abi suffix
    for k in keys:
        if k and k.startswith(version + "-") and (not abi or k.endswith(abi)):
            return k
    return None


class RoleAssignment(BaseModel):
    role: str                        # the distribution role (central / compute)
    device_id: str                   # the machine assigned to this role
    ip: str | None = None            # deploy IP if the device has no reachable_ip


class DistDeployRequest(BaseModel):
    name: str                        # distribution name
    version: str                     # distribution version
    assignments: list[RoleAssignment] = []   # role → machine (one per role)


@router.post("/distribution", dependencies=[Depends(require_key)])
def deploy_distribution(req: DistDeployRequest) -> dict:
    """Deploy a Distribution: for EACH role, validate the assigned machine's abi
    matches the role, then deploy that role's runtime_build (colony) + app_build
    (Mender) to its machine. One logical deploy, N coordinated per-role actions.
    Compatibility is enforced (machine.abi == role.abi) — the strict ER."""
    s = settings()
    m = mender_client(s)
    dist = next((d for d in plane_client(s).distributions_catalog()
                 if d.get("name") == req.name and str(d.get("version")) == str(req.version)), None)
    if not dist:
        raise HTTPException(status_code=404, detail=f"distribution {req.name}:{req.version} not found")
    roles = {r["role"]: r for r in dist.get("roles", [])}
    if not roles:
        raise HTTPException(status_code=400, detail="distribution has no roles")
    if len(req.assignments) != len(roles):
        raise HTTPException(status_code=400,
            detail=f"need a machine for each of {len(roles)} role(s): {sorted(roles)}")
    # devices by id (for abi + ip)
    devs = {d.get("id"): _flatten(d) for d in m.devices()}
    result = {"distribution": f"{req.name}:{req.version}", "steps": []}
    # validate ALL assignments first (fail before any deploy) — abi must match.
    for a in req.assignments:
        role = roles.get(a.role)
        if not role:
            raise HTTPException(status_code=400, detail=f"unknown role {a.role}")
        dev = devs.get(a.device_id)
        if not dev:
            raise HTTPException(status_code=404, detail=f"device {a.device_id} not found")
        m_abi = _rig_abi(dev)
        if role.get("abi") and m_abi and m_abi != role["abi"]:
            raise HTTPException(status_code=409,
                detail=f"role {a.role} needs abi {role['abi']}, but {dev.get('name')} is {m_abi}")
    # all valid → deploy per role. The ORCHESTRATION role (master|zonal) is the
    # runtime slice colony pulls from S3 — distinct from the Distribution role
    # NAME. Model: exactly ONE master (the etcd/coordinator = assignment index 0),
    # the rest zonal workers. machine_instance = the assignment index (master=0,
    # workers=1,2,…) → the supervisor's per-board TIPC instance shift.
    for _i, a in enumerate(req.assignments):
        role = roles[a.role]
        dev = devs[a.device_id]
        rig = (dev.get("attributes", {}) or {}).get("machine") or dev.get("name")
        ip = a.ip or dev.get("reachable_ip")
        orch_role = "master" if _i == 0 else "zonal"
        step = {"role": a.role, "orch_role": orch_role, "device": a.device_id,
                "rig": rig}
        # 1) base: the role's runtime_build via colony (registry-free: host from
        #    Mender, role picks the S3 manifest slice, machine_instance = index).
        try:
            dep = colony_client(s).create(
                rig, "orchestrate", host=ip,
                extra={**vehicle_of_rig(rig, orch_role), "role": orch_role, "machine_instance": _i,
                       "runtime_version": role["runtime_build"]})
            if ip:
                try: m.set_tags(a.device_id, {"local_ip": ip, "base_version": role["runtime_build"]})
                except Exception: pass  # noqa: BLE001
            step["base"] = role["runtime_build"]; step["colony_id"] = dep.get("id")
            # SERIALIZE the planes: the runtime (colony) writes the release +
            # its config/executor.json, and the app SWP FLIPS `current` to a new
            # release. If Mender picks up the SWP before colony finishes, the flip
            # races the config write (the runtime release can end up with an empty
            # config → a rollback has no executor). Wait for the colony orchestrate
            # to FINISH before creating the Mender deployment. Best-effort: on a
            # colony error or timeout, still fire the SWP (the on-device runtime
            # gate then holds it until the runtime deb lands).
            import time as _t
            _dl = _t.time() + 600
            _cid = dep.get("id")
            while _cid and _t.time() < _dl:
                _d = colony_client(s).deployment(_cid)
                if _d.get("status") == "finished":
                    _st = (_d.get("statistics") or {}).get("status", {})
                    step["base_ok"] = bool(_st.get("success", 0)) and not _st.get("failure", 0)
                    if step["base_ok"]:
                        # the same base-state mirror as /base (machine, base_version, ...)
                        step["mirrored"] = _mirror_base_state(s, rig, _d, a.device_id)
                    break
                _t.sleep(3)
        except Exception as e:  # noqa: BLE001
            step["base_error"] = str(e)
        # 2) SWP: the role's swp_build via Mender (to this one device). Fired only
        #    AFTER the colony orchestrate above finished, so the flip never races
        #    the runtime release's config write.
        swp_build = role.get("swp_build") or role.get("app_build")
        if swp_build:
            try:
                depid = m.create_deployment(f"{req.name}-{a.role}-{swp_build}",
                                            swp_build, [a.device_id])
                step["swp"] = swp_build; step["app"] = swp_build; step["mender_id"] = depid
            except Exception as e:  # noqa: BLE001
                step["app_error"] = str(e)
        result["steps"].append(step)
    return result

class ClearActionsRequest(BaseModel):
    rig: str | None = None           # colony rig; None/"" = GLOBAL (all rigs)
    before: float | None = None      # epoch; app rows older are UI-hidden
                                     # (Mender owns its records — not deletable)

@router.post("/clear", dependencies=[Depends(require_key)])
def clear_actions(req: ClearActionsRequest) -> dict:
    """Clear FINISHED base actions from colony's journal + return a
    `cleared_before` epoch the UI uses to hide app (Mender) rows (Mender owns
    those records — the app side is a UI-only hide). GLOBAL by default (rig
    None/empty prunes EVERY rig): Action History is one shared surface, and a
    per-target clear orphaned history when a target was deleted. Pass a rig to
    scope the colony prune to it."""
    import time
    s = settings()
    pruned = 0
    try:
        # rig None/"" → prune all rigs (the colony prune treats a None rig as all).
        r = colony_client(s).prune(req.rig or None, finished_only=True)
        pruned = r.get("pruned", 0)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"clear (colony): {e}")
    return {"rig": req.rig, "global": not req.rig, "colony_pruned": pruned,
            "cleared_before": req.before or time.time()}


class CancelActionRequest(BaseModel):
    id: str                          # the deployment id (mender or colony)
    authority: str                   # "app" (Mender) | "base" (colony)

@router.post("/cancel", dependencies=[Depends(require_key)])
def cancel_action(req: CancelActionRequest) -> dict:
    """Cancel ONE in-flight action from the Action History — routed to the
    right authority: app→Mender abort_deployment (PUT status=aborted),
    base→colony abort (POST /deployments/{id}/abort). A pending SWP waiting on
    its runtime (the theia-swp gate) is cancelled this way; a finished action is
    a no-op. Returns the authority + id acted on."""
    s = settings()
    try:
        if req.authority == "base":
            colony_client(s).abort(req.id)
        else:                        # app / Mender (default)
            mender_client(s).abort_deployment(req.id)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502,
                            detail=f"cancel ({req.authority}): {e}")
    return {"cancelled": req.id, "authority": req.authority}

