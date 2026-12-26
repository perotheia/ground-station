"""Devices — the fleet inventory (Mender inventory API), normalized for the UI.

A device's Mender inventory attributes carry everything the operator dashboard
shows: device_type (the hardware class = our <fleet>), group, the running
artifact_name (== runtime release or app), and — once the rig reports it — Theia's
own health/SM-state/UCM-version inventory. We flatten the attribute list into a
dict so the UI doesn't re-walk it.
"""
from __future__ import annotations

import os

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel

from .. import addressing, com_client
from ..clients import mender_client
from ..colony_client import colony_client
from ..settings import settings

router = APIRouter(prefix="/api/devices", tags=["devices"])


def _require_key(x_gs_key: str | None = Header(default=None)) -> None:
    from ..auth import require_key
    require_key(x_gs_key)


# The com AGGREGATOR endpoint that answers ListMachines (the central board's com).
# The whole cluster's Observability presence comes from this one hub.
def _aggregator() -> str:
    return os.environ.get("GS_COM_AGGREGATOR", "")


def _epoch(ts) -> float | None:
    """A timestamp as seconds since the epoch: colony gives a float epoch, Mender an
    ISO-8601 string (…Z). None when absent or unreadable."""
    if ts is None or ts == "":
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except Exception:  # noqa: BLE001
        return None


def _scalar(v):
    """Mender attribute values can be a scalar OR a list (multi-valued, e.g. a NIC
    with several IPs). Coerce to a single hashable/renderable value for the UI:
    a 1-element list → its element, a longer list → comma-joined string."""
    if isinstance(v, list):
        # dedup preserving order (Mender often repeats device_type across scopes)
        seen = list(dict.fromkeys(str(x) for x in v))
        return seen[0] if len(seen) == 1 else ", ".join(seen)
    return v


def _flatten(dev: dict) -> dict:
    """Mender device → a flat record the UI renders directly."""
    attrs = {a["name"]: _scalar(a["value"]) for a in dev.get("attributes", []) or []}
    # STABLE IDENTITY = the device_id (the UUID/name in Mender identity_data —
    # the current design). MAC is a LEGACY identity kept as a display/fallback
    # only (older rigs enrolled by MAC; a UUID-identity rig reports mac=null).
    idd = dev.get("identity_data") or {}
    idd = idd if isinstance(idd, dict) else {}
    device_id = idd.get("device_id")
    mac = idd.get("mac")
    identity = device_id or mac              # the stable handle GS keys on
    return {
        "id": dev.get("id"),                 # server UUID (rotates — display only)
        "identity": identity,                # the STABLE identity (device_id, or MAC on legacy rigs)
        "mac": mac,                          # legacy identity (null on a UUID-identity rig)
        "updated_ts": dev.get("updated_ts"),
        # when the device last ASKED the server (updated_ts is the last changed inventory, which a board
        # that asks every minute may not touch for days). Mender writes it at a UTC day's first asking and
        # not again (seen on 4.1.5), so it is good for the day and no closer: web/src/device.js lastAsked.
        "last_asked": attrs.get("check_in_time"),
        # DISPLAY NAME: operator-assigned tag (set at Connect) → hostname →
        # the device_id → the MAC. Never blank for a UUID-identity rig.
        "name": attrs.get("name") or attrs.get("hostname") or device_id or mac,
        # the hardware-capability fleet (Mender device_type) — our <fleet> key
        "fleet": attrs.get("device_type"),
        "group": attrs.get("group"),
        # the installed BASE runtime — the P2 colony base-state mirror TAG. This is
        # the compatibility key the app deploy gate checks against requires_runtime.
        "base_version": attrs.get("base_version"),
        "base_authority": attrs.get("base_authority"),
        # operator pin (guards deletion). "true"/"false" tag → bool.
        "pinned": str(attrs.get("pinned", "")).lower() == "true",
        # what's RUNNING on the rig (Mender's record of the installed artifact)
        "artifact": attrs.get("artifact_name") or attrs.get("rootfs-image.version"),
        # Theia inventory (present once the rig reports it; absent on a bare rig)
        "health": attrs.get("theia_health"),
        "sm_state": attrs.get("theia_sm_state"),
        "ucm_version": attrs.get("theia_ucm_version"),
        "ip": attrs.get("ipv4_eth0") or attrs.get("network_interfaces"),
        # Operator-set IPs (Mender tags). local_ip = the on-site address used AT
        # deploy time (Connect-new or the Deploy prompt). remote_ip = a VPN address
        # added later (Add-to-VPN). We DON'T assume local_ip stays reachable. Ops
        # prefer remote_ip then local_ip. See project-preauth-device-workflow.
        "local_ip": attrs.get("local_ip"),
        "remote_ip": attrs.get("remote_ip"),
        "reachable_ip": addressing.reachable_ip(dev),   # the ONE rule (remote_ip, local_ip; never ipv4_*)
        # keep the raw attrs for a detail view / future panels
        "attributes": attrs,
    }


@router.get("")
def list_devices(group: str | None = Query(default=None),
                 status: str = Query(default="accepted"),
                 observe: bool = Query(default=False)) -> dict:
    """The fleet — sourced from deviceauth v2 (EVERY device + its auth status), so
    pending/preauthorized/rejected show too (Mender's single-list model). Accepted
    devices are enriched with their Mender inventory (fleet/base/app/health). The
    `status` filter: any|accepted|pending|preauthorized|rejected. A `group` filter
    narrows to a static group's members (accepted only)."""
    s = settings()
    m = mender_client(s)
    try:
        auth = m.auth_devices()                 # devauth v2: id, identity_data, status, auth_sets
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mender deviceauth: {e}")
    # inventory (accepted devices' attributes), keyed by device id — best-effort.
    inv_by_id: dict = {}
    group_ids: set | None = None
    try:
        for d in m.devices(group):
            inv_by_id[d.get("id")] = d
        if group:
            group_ids = set(inv_by_id.keys())   # the group's members (inventory)
    except Exception:  # noqa: BLE001
        pass            # inventory enrichment is best-effort; devauth is the spine
    devices = []
    for a in auth:
        st = a.get("status")
        if status != "any" and st != status:
            continue
        if group_ids is not None and a.get("id") not in group_ids:
            continue
        inv = inv_by_id.get(a.get("id"))
        _idd = (a.get("identity_data") or {})
        _did = _idd.get("device_id")
        _mac = _idd.get("mac")
        d = _flatten(inv) if inv else {
            "id": a.get("id"),
            "identity": _did or _mac,
            "mac": _mac,
            "name": _did or _mac,
            "fleet": None, "group": None, "attributes": {},
        }
        d["auth_status"] = st                   # accepted|pending|preauthorized|rejected
        # the first auth-set id (needed to accept/reject this device)
        asets = a.get("auth_sets") or []
        d["auth_set_id"] = asets[0]["id"] if asets else None
        devices.append(d)
    # ── connected state: cross-reference Mender (accepted) with the Observability
    #    cluster (ListMachines). Two states when ListMachines answers: mender+com
    #    (present in the cluster) or mender-only (accepted but the supervisor isn't
    #    published — a real health gap); `unknown` + the error when ListMachines
    #    itself fails (the cluster could not be read). (com-only boards
    #    aren't in Mender inventory → they surface via /pending.) ────────────────
    # Observability cross-ref is BEST-EFFORT now (the list is devauth-sourced; a
    # cluster fault or a non-accepted device must not sink the fleet list).
    # The observability cross-ref (com ListMachines, a live gRPC into the
    # cluster) is SLOW + best-effort — only do it when the caller asks
    # (observe=true). The default fast list returns Mender state immediately;
    # the UI fetches observe lazily in the background. Non-observe accepted rows
    # report connected=null (unknown until the lazy pass fills it in).
    if not observe:
        for d in devices:
            if d.get("auth_status") and d["auth_status"] != "accepted":
                d["connected"] = d["auth_status"]
            else:
                d["connected"] = None
            d["base_source"] = None
        return {"devices": devices, "observed": False}
    # A FAILED ListMachines is not "the board is not there": the accepted rows say
    # observability `unknown` and carry the error (mender-only would be a lie).
    obs_error = None
    try:
        observed = _observed()
    except HTTPException as e:
        obs_error = str(e.detail)
    except Exception as e:  # noqa: BLE001
        obs_error = str(e)
    if obs_error:
        observed = {"by_inst": {}, "by_name": {}, "rel_by_inst": {}, "rel_by_name": {}}
    by_inst = observed["by_inst"]
    by_name = observed["by_name"]
    rel_by_inst = observed["rel_by_inst"]
    rel_by_name = observed["rel_by_name"]
    for d in devices:
        # non-accepted devices (pending/preauthorized/rejected) have no cluster
        # presence — their connected state IS their auth status.
        if d.get("auth_status") and d["auth_status"] != "accepted":
            d["connected"] = d["auth_status"]
            d["base_source"] = None
            continue
        if obs_error:
            d["connected"] = "unknown"
            d["observability_error"] = obs_error
            d["base_source"] = "mirror" if d.get("base_version") else None
            continue
        attrs = d.get("attributes", {}) or {}
        # 1. by INSTANCE (authoritative): the device's machine_instance tag
        inst = attrs.get("machine_instance")
        in_cluster = bool(inst is not None and by_inst.get(str(inst)))
        live_rel = rel_by_inst.get(str(inst)) if inst is not None else ""
        # 2. by NAME (the manifest machine name, if the board reports it)
        if not in_cluster:
            mach = (attrs.get("machine") or d.get("name") or "").lower()
            for mn, present in by_name.items():
                if present and (mn.lower() == mach
                                or (mach and (mn.lower() in mach or mach in mn.lower()))):
                    in_cluster = True
                    live_rel = live_rel or rel_by_name.get(mn, "")
                    break
        d["connected"] = "mender+com" if in_cluster else "mender-only"
        # STATELESS base_version: prefer the LIVE supervisor-reported release; fall
        # back to the Mender mirror tag (transition: old runtimes report no release).
        d["base_version"] = live_rel or d.get("base_version")
        d["base_source"] = "live" if live_rel else ("mirror" if d.get("base_version") else None)
    # group rollup for the UI's fleet selector
    fleets: dict[str, int] = {}
    for d in devices:
        if d["fleet"]:
            fleets[d["fleet"]] = fleets.get(d["fleet"], 0) + 1
    out = {"devices": devices, "count": len(devices), "fleets": fleets,
           "cluster": by_name}
    if obs_error:
        out["observability_error"] = obs_error
    return out


# ── Connect Device — the GS funnel (dual registration) ───────────────────────
# A board is "connected" only when it's in BOTH Mender (accepted, deployable) AND
# the Observability cluster (present in ListMachines). GS is the single onboarding
# path; nothing is connected until both are true. See docs/design/gs-ux-design.md §4.

def _observed() -> dict:
    """The ListMachines cluster view from the com aggregator. The whole fleet runs
    a runtime with ListMachines (no degrade) — a failure here is a REAL fault
    (aggregator down / wrong endpoint), surfaced as 502, not swallowed. Returns
    {by_name: {name: present}, by_inst: {instance: present}} so a device matches
    by INSTANCE (robust to the m<N> name fallback when a board doesn't report its
    manifest machine name) or by name."""
    try:
        machines = com_client.list_machines(_aggregator())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(
            status_code=502,
            detail=f"ListMachines @ {_aggregator()} failed: {com_client.short_error(e)}. The Observability "
                   "aggregator must be reachable (the fleet runs ListMachines "
                   "everywhere — no degrade).")
    return {
        "by_name": {m["name"]: m["present"] for m in machines},
        "by_inst": {str(m["instance"]): m["present"] for m in machines},
        # LIVE base version (stateless) per instance/name, from the supervisor's
        # release_version — the authoritative source GS reads (vs a stored tag).
        "rel_by_inst": {str(m["instance"]): m.get("release_version", "") for m in machines},
        "rel_by_name": {(m.get("machine_name") or m["name"]): m.get("release_version", "")
                        for m in machines},
    }


class PreauthorizeRequest(BaseModel):
    controller_id: str | None = None # the device's mender IDENTITY; server
                                     # generates a UUID if omitted (the device
                                     # must report it as its mender identity)
    pubkey: str                      # the device's public key (PEM the 3rd party gives us)
    name: str | None = None          # display name (Mender tag)
    fleet: str | None = None         # device_type (Type) — set as a tag too
    description: str | None = None


@router.get("/our-pubkey")
def our_pubkey() -> dict:
    """OUR SSH public key (from colony-api) to hand the 3rd party — they add it to
    a preauthorized device's authorized_keys so colony can SSH it at deploy time."""
    from ..colony_client import colony_client
    import json as _j
    s = settings()
    st, data = colony_client(s)._req("GET", "/pubkey")  # noqa: SLF001
    if st != 200:
        raise HTTPException(status_code=502, detail="our-pubkey: colony-api unavailable")
    return _j.loads(data or b"{}")


class IpRequest(BaseModel):
    ip: str
    kind: str = "local"          # "local" (on-site, deploy-time) | "remote" (VPN)


@router.post("/{device_id}/ip", dependencies=[Depends(_require_key)])
def set_ip(device_id: str, req: IpRequest) -> dict:
    """Record a device's IP as a Mender tag: local_ip (deploy-time on-site address)
    or remote_ip (VPN address, set by Add-to-VPN). We DON'T probe — it's recorded,
    not verified-reachable. Ops later prefer remote_ip then local_ip."""
    s = settings()
    tag = "remote_ip" if req.kind == "remote" else "local_ip"
    try:
        mender_client(s).set_tags(device_id, {tag: req.ip})
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"set {tag}: {e}")
    return {"device_id": device_id, tag: req.ip}


@router.post("/{device_id}/vpn", dependencies=[Depends(_require_key)])
def add_to_vpn(device_id: str, req: IpRequest) -> dict:
    """Add a device to the VPN: record its remote_ip (the reachable VPN address).
    A thin record for now — the actual VPN-join is operator/out-of-band; this makes
    remote_ip the authoritative ops address (precedence over local_ip)."""
    s = settings()
    try:
        mender_client(s).set_tags(device_id, {"remote_ip": req.ip})
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"add to vpn: {e}")
    return {"device_id": device_id, "remote_ip": req.ip}


@router.post("/preauthorize", dependencies=[Depends(_require_key)])
def preauthorize(req: PreauthorizeRequest) -> dict:
    """Pre-authorize a device BEFORE it checks in (Connect option 2, vs the
    SSH-probe path). Identity = a UUID (Controller ID) the device must report as
    its mender identity; pubkey = the device's PEM key (from the 3rd party). When
    the device first connects with that identity+key Mender auto-accepts it.
    Name/Type/Description are recorded as Mender tags so the Target shows them."""
    import uuid as _uuid
    cid = req.controller_id or str(_uuid.uuid4())
    pub = (req.pubkey or "").strip()
    if not pub:
        raise HTTPException(status_code=400, detail="public key is required")
    s = settings()
    # Normalize the key to the PEM SubjectPublicKeyInfo Mender requires. The
    # operator may paste openssh ('ssh-rsa AAAA..') OR PEM — colony-api (has
    # ssh-keygen) converts; gs-api is distroless. PEM passes through unchanged.
    if "BEGIN PUBLIC KEY" not in pub:
        from ..colony_client import colony_client
        import json as _j
        st, data = colony_client(s)._req("POST", "/normalize-key", {"key": pub})  # noqa: SLF001
        if st != 200:
            try:
                why = _j.loads(data).get("detail", "")
            except Exception:  # noqa: BLE001
                why = data.decode(errors="replace")[:160]
            raise HTTPException(status_code=400,
                                detail=f"public key: paste an openssh 'ssh-rsa ..' line "
                                       f"or a PEM public key. ({why})")
        pub = _j.loads(data or b"{}").get("pem", pub)
    m = mender_client(s)
    try:
        # identity_data = {"device_id": <uuid>} — the device's mender identity must
        # match this. (MAC works too, but a UUID avoids the which-interface question.)
        r = m.preauthorize({"device_id": cid}, pub)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"preauthorize: {e}")
    # tag the resulting device with the operator metadata (best-effort; the device
    # record exists once preauth returns its Location).
    dev_id = (r.get("location") or "").rstrip("/").split("/")[-1]
    if dev_id:
        tags = {}
        if req.name: tags["name"] = req.name
        if req.fleet: tags["device_type"] = req.fleet
        if req.description: tags["description"] = req.description
        if tags:
            try:
                m.set_tags(dev_id, tags)
            except Exception:  # noqa: BLE001
                pass
    return {"controller_id": cid, "status": "preauthorized", **r}


class VerifyKeyRequest(BaseModel):
    # The device's OWN SWP artifact-verify PUBLIC key (PEM). Empty/None clears the
    # per-device override, so provisioning falls back to the FLEET verify key.
    pubkey: str | None = None


# Basic sanity so we don't tag a device with garbage that would then fail-close it
# at provision. A PEM public key is a small ASCII blob framed by BEGIN/END PUBLIC
# KEY. We store the whole PEM verbatim as a Mender tag (well under the tag size).
def _looks_like_pubkey(pem: str) -> bool:
    pem = pem.strip()
    return (pem.startswith("-----BEGIN PUBLIC KEY-----")
            and pem.rstrip().endswith("-----END PUBLIC KEY-----")
            and len(pem) < 4096)


@router.get("/{device_id}/verify-key")
def get_verify_key(device_id: str) -> dict:
    """Is a PER-DEVICE SWP verify key pinned on this rig? Returns the pinned PEM
    (so the operator can review/rotate it) or none — in which case provisioning
    uses the FLEET verify key. The key is stored as the Mender tag
    `swp_verify_key`; colony's provision prefers it over the S3 fleet key."""
    s = settings()
    try:
        for d in mender_client(s).devices(None):
            if d.get("id") == device_id:
                attrs = _flatten(d).get("attributes", {}) or {}
                pem = attrs.get("swp_verify_key")
                return {"device_id": device_id, "pinned": bool(pem),
                        "pubkey": pem or None}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"verify-key read: {e}")
    return {"device_id": device_id, "pinned": False, "pubkey": None}


@router.post("/{device_id}/verify-key", dependencies=[Depends(_require_key)])
def set_verify_key(device_id: str, req: VerifyKeyRequest) -> dict:
    """Pin (or clear) a PER-DEVICE SWP verify key on this rig — the OPT-IN override
    of the fleet-wide key. Stored as the Mender tag `swp_verify_key`; colony's
    provision writes it to /etc/mender/artifact-verify-key.pem (preferred over the
    S3 fleet key). Only the operator-signed SWP whose PRIVATE key matches THIS PEM
    will then install on this rig. Empty pubkey CLEARS the override (back to the
    fleet key). We DON'T touch other tags — set_tags replaces the whole set, so we
    merge the current tags first."""
    s = settings()
    m = mender_client(s)
    pem = (req.pubkey or "").strip()
    if pem and not _looks_like_pubkey(pem):
        raise HTTPException(
            status_code=400,
            detail="not a PEM public key (expected -----BEGIN PUBLIC KEY----- … "
                   "-----END PUBLIC KEY-----, < 4KB)")
    # merge: read current tags, set/drop swp_verify_key, PUT the whole set back
    # (set_tags replaces). Best-effort read; on failure we still write our key.
    # Also capture the device NAME — colony fetches the per-device key from S3 by
    # name (provisioning/by-name/<name>.pem), the identity `provision <target>` has.
    tags: dict = {}
    device_name: str | None = None
    try:
        for d in m.devices(None):
            if d.get("id") == device_id:
                flat = _flatten(d)
                device_name = flat.get("name") or flat.get("attributes", {}).get("name")
                tags = {k: v for k, v in (flat.get("attributes", {}) or {}).items()
                        # keep only operator tags (scope=tags); inventory attrs are
                        # reported by the device and must not be echoed back as tags.
                        if k in ("name", "device_type", "description",
                                 "local_ip", "remote_ip", "base_version",
                                 "base_authority", "swp_verify_key")}
                break
    except Exception:  # noqa: BLE001
        pass
    if pem:
        tags["swp_verify_key"] = pem
    else:
        tags.pop("swp_verify_key", None)
    try:
        # tags is the COMPLETE operator-tag set (merged above, verify-key set or
        # popped) — PUT-replace so a POPPED swp_verify_key actually clears. The
        # default MERGE would re-read the live key and re-add it (clear = no-op).
        m.set_tags(device_id, tags, replace=True)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"verify-key set: {e}")
    # MIRROR to the runtime provisioning plane so colony (which fetches from S3,
    # not Mender) can prefer the per-device key. Keyed by device NAME. Best-effort
    # but reported — a mirror failure means colony would fall back to the fleet key.
    mirror_ok = None
    if device_name:
        from ..clients import plane_client
        try:
            pc = plane_client(s)
            if pem:
                pc.put_verify_key(device_name, pem)
            else:
                pc.delete_verify_key(device_name)
            mirror_ok = True
        except Exception:  # noqa: BLE001
            mirror_ok = False
    return {"device_id": device_id, "device_name": device_name,
            "pinned": bool(pem), "s3_mirrored": mirror_ok,
            "note": ("per-device verify key pinned — re-provision this rig to apply"
                     if pem else
                     "per-device verify key cleared — rig falls back to the fleet key "
                     "on next provision")}


@router.get("/pending")
def pending() -> dict:
    """Boards Mender knows but hasn't accepted yet (auth-set status=pending) — the
    Connect candidates. Keyed by device_id identity (MAC on legacy rigs)."""
    s = settings()
    try:
        auth = mender_client(s).auth_devices()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mender devauth: {e}")
    out = [{"id": d["id"], "status": d.get("status"),
            "mac": (d.get("identity_data") or {}).get("mac"),
            "device_id": (d.get("identity_data") or {}).get("device_id"),
            "identity": d.get("identity_data")}
           for d in auth if d.get("status") == "pending"]
    return {"pending": out, "count": len(out)}


class ConnectRequest(BaseModel):
    identity: str | None = None     # the board's identity (device_id — the UUID/
                                    # name design). The stable Connect handle.
    mac: str | None = None          # LEGACY alias for identity (MAC was the old
                                    # identity); use `identity` for new callers.
    fleet: str | None = None        # expected device_type (compatibility class)
    group: str | None = None        # optional Mender group
    name: str | None = None         # operator-assigned display name (Mender tag)


@router.post("/connect", dependencies=[Depends(_require_key)])
def connect(req: ConnectRequest) -> dict:
    """Onboard a board: ACCEPT its pending Mender auth-set (by device_id identity;
    MAC on legacy rigs) + confirm it is present in the Observability cluster. The com-half is observational — a board
    self-publishes over TIPC, so we verify rather than register."""
    s = settings()
    m = mender_client(s)
    ident = req.identity or req.mac
    if not ident:
        raise HTTPException(status_code=422,
                            detail="connect needs `identity` (the board device_id)")
    # ── Mender-half: accept the pending auth-set by IDENTITY (device_id) ──────
    dev = m.find_by_identity(ident)
    if not dev:
        raise HTTPException(status_code=404,
                            detail=f"no Mender device with identity {ident!r} "
                                   "(is the board's mender client checking in?)")
    if dev.get("status") != "accepted":
        auth_sets = dev.get("auth_sets") or []
        pend = next((a for a in auth_sets if a.get("status") == "pending"), None)
        if not pend:
            raise HTTPException(status_code=409,
                                detail=f"device {ident!r} has no pending auth-set "
                                       f"(status={dev.get('status')})")
        m.accept_device(dev["id"], pend["id"])
        accepted = True
    else:
        accepted = False        # already accepted — idempotent
    # optional group assignment
    if req.group:
        try:
            m.assign_group(dev["id"], req.group)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass            # group is best-effort; accept already succeeded
    # operator-assigned display NAME → a Mender inventory tag. Keyed on the device
    # (which Mender ties to the immutable MAC identity), so the name is the same in
    # GS + Mender and survives re-enrol. _flatten reads attrs["name"] first.
    if req.name:
        try:
            m.set_tags(dev["id"], {"name": req.name})  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass            # name is best-effort; accept already succeeded
    # ── com-half: is the board present in the Observability cluster? ─────────
    observed = _observed()
    return {
        "identity": ident,
        "mac": req.mac,
        "device_id": dev["id"],
        "mender": {"accepted": True, "newly_accepted": accepted,
                   "fleet_expected": req.fleet},
        "observability": {"present_in_cluster": any(observed["by_name"].values()),
                          "machines": observed["by_name"],
                          "aggregator": _aggregator()},
        "connected": True,   # Mender-accepted; com presence may warm up on next poll
    }


def _device_pinned(m, device_id: str) -> bool:
    for d in m.devices():
        if d.get("id") == device_id:
            for a in d.get("attributes", []) or []:
                if a["name"] == "pinned":
                    v = a["value"]
                    return str(v[0] if isinstance(v, list) and v else v).lower() == "true"
    return False


class PinRequest(BaseModel):
    pinned: bool


@router.post("/{device_id}/pin", dependencies=[Depends(_require_key)])
def pin(device_id: str, req: PinRequest) -> dict:
    """Pin/unpin a device (a `pinned` Mender tag). A pinned device is guarded from
    deletion — you must unpin first (a deliberate two-step for the destructive op)."""
    s = settings()
    m = mender_client(s)
    # preserve other tags isn't trivial via PUT-replace; pin is a single managed
    # tag here — set_tags replaces the tag set, so re-merge the base-state tags.
    keep = {}
    for d in m.devices():
        if d.get("id") == device_id:
            for a in d.get("attributes", []) or []:
                if a.get("scope") == "tags" and a["name"] != "pinned":
                    v = a["value"]
                    keep[a["name"]] = v[0] if isinstance(v, list) and v else v
            break
    tags = dict(keep)
    if req.pinned:
        tags["pinned"] = "true"
    try:
        # tags is the COMPLETE final set (base-state re-merged above, pinned
        # set/dropped) — PUT-replace so a DROPPED pinned actually clears. The
        # Mender PUT .../tags removes attributes not provided (true replace); the
        # default set_tags MERGE would re-read the live pinned tag and fold it
        # back in, making unpin a silent no-op. See mender inventory mgmt API.
        m.set_tags(device_id, tags, replace=True)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"pin: {e}")
    return {"device_id": device_id, "pinned": req.pinned}


@router.delete("/{device_id}", dependencies=[Depends(_require_key)])
def decommission(device_id: str) -> dict:
    """The inverse of Connect: decommission the Mender device. GUARDED — a PINNED
    device must be unpinned first (the destructive op is deliberately two-step)."""
    s = settings()
    m = mender_client(s)
    if _device_pinned(m, device_id):
        raise HTTPException(status_code=409,
                            detail="device is pinned — unpin before deleting")
    try:
        # purge_device is robust to the accepted-orphan case: a plain
        # decommission (async workflow) leaves an ACCEPTED auth-set with no live
        # client on the active list, so the device "won't delete". purge rejects +
        # deletes each auth-set too, and REPORTS whether it actually cleared.
        result = m.purge_device(device_id)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"decommission: {e}")
    if result.get("still_present"):
        # honest failure instead of a false success — a stuck record the operator
        # (or a follow-up) needs to see, not a silent no-op.
        raise HTTPException(
            status_code=502,
            detail=f"decommission incomplete — device {device_id} still on the "
                   f"deviceauth list after purge (auth-sets cleared: "
                   f"{result.get('auth_sets_cleared')}).")
    return {"device_id": device_id, "decommissioned": True,
            "auth_sets_cleared": result.get("auth_sets_cleared", [])}


@router.post("/{device_id}/reject", dependencies=[Depends(_require_key)])
def reject(device_id: str) -> dict:
    """Put away a device that waits and that nobody will accept. Rejected, not deleted: a deleted one that still
    runs asks again and is back in the list. Only a pending one: an accepted device keeps its place."""
    m = mender_client(settings())
    try:
        dev = next((d for d in m.auth_devices() if d.get("id") == device_id), None)
        if dev is None:
            raise HTTPException(status_code=404, detail=f"no device {device_id}")
        if dev.get("status") != "pending":
            raise HTTPException(status_code=409, detail=f"the device is {dev.get('status')}, not pending")
        for a in dev.get("auth_sets") or []:
            if a.get("status") == "pending":
                m.set_auth_status(device_id, a["id"], "rejected")
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"reject: {e}")
    return {"device_id": device_id, "rejected": True}


# ── Enrolment helpers (Create New Target modal) ──────────────────────────────
@router.get("/probe")
def probe(host: str, user: str | None = None) -> dict:
    """SSH-probe a host for its stable identity (MAC + hostname) to PREFILL the
    Create-Target modal. gs-api has no SSH; colony-api does (the rig key), so we
    proxy to it. The operator types a Host IP (+ the ssh user, default debian) →
    reload → Controller ID=MAC, Name=hostname. colony validates host and user."""
    import re as _re
    from urllib.parse import urlencode
    from ..colony_client import colony_client
    s = settings()
    col = colony_client(s)
    q = {"host": host}
    if user:
        if not _re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user):
            raise HTTPException(status_code=422, detail="user: not a valid ssh user name")
        q["user"] = user
    st, data = col._req("GET", f"/probe?{urlencode(q)}")  # noqa: SLF001
    if st != 200:
        import json as _j
        try:
            detail = _j.loads(data).get("detail", data.decode(errors="replace"))
        except Exception:  # noqa: BLE001
            detail = data.decode(errors="replace")[:200]
        raise HTTPException(status_code=502, detail=f"probe: {detail}")
    import json as _j
    return _j.loads(data or b"{}")


class SetIdentityRequest(BaseModel):
    host: str
    controller_id: str


@router.post("/set-identity", dependencies=[Depends(_require_key)])
def set_identity(req: SetIdentityRequest) -> dict:
    """Set a reachable device's mender IDENTITY to the UUID Controller ID (so
    Mender matches by device_id — consistent with preauth). Proxies to colony-api
    (it has the SSH key); colony writes the identity script + restarts mender-auth."""
    from ..colony_client import colony_client
    import json as _j
    s = settings()
    st, data = colony_client(s)._req("POST", "/set-identity",  # noqa: SLF001
                                     {"host": req.host, "controller_id": req.controller_id})
    if st != 200:
        try:
            why = _j.loads(data).get("detail", "")
        except Exception:  # noqa: BLE001
            why = data.decode(errors="replace")[:160]
        raise HTTPException(status_code=502, detail=f"set-identity: {why}")
    return _j.loads(data or b"{}")


@router.get("/types")
def device_types() -> dict:
    """The Type dropdown options — device_types seen in Mender inventory UNION the
    known Theia roles. STATELESS: derived live from Mender, not stored in GS."""
    s = settings()
    known = {"theia-rig", "theia-gateway"}
    seen = set()
    try:
        for d in mender_client(s).devices():
            f = _flatten(d)
            if f.get("fleet"):
                for tv in str(f["fleet"]).split(","):
                    if tv.strip():
                        seen.add(tv.strip())
    except Exception:  # noqa: BLE001
        pass            # types are advisory; fall back to the known set
    return {"types": sorted(known | seen)}


# Registered LAST so the static routes (/pending, /connect) win the path match —
# FastAPI matches in declaration order, and /{device_id} is a catch-all.
@router.get("/{device_id}")
def get_device(device_id: str) -> dict:
    s = settings()
    try:
        for d in mender_client(s).devices():
            if d.get("id") == device_id:
                return _flatten(d)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mender inventory: {e}")
    raise HTTPException(status_code=404, detail="device not found")


# ── Groups (P3): the named buckets a board can be assigned to ──────────────────
@router.get("/groups/list")
def list_groups() -> dict:
    """The named Mender groups + a member count, for the Fleet group selector.
    Derived from the device inventory (every device carries its `group` attr) so
    we don't depend on a separate groups API surface."""
    s = settings()
    m = mender_client(s)
    counts: dict[str, int] = {}
    try:
        for d in m.devices():
            g = _flatten(d).get("group")
            if g:
                counts[g] = counts.get(g, 0) + 1
        # include groups defined in Mender that currently have 0 members
        for g in m.list_groups():
            counts.setdefault(g, 0)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mender inventory: {e}")
    groups = [{"name": k, "count": v} for k, v in sorted(counts.items())]
    return {"groups": groups, "count": len(groups)}


class GroupRequest(BaseModel):
    group: str


@router.post("/{device_id}/group", dependencies=[Depends(_require_key)])
def assign_group(device_id: str, req: GroupRequest) -> dict:
    """Move a board into a named group (Mender inventory group). Idempotent."""
    s = settings()
    try:
        mender_client(s).assign_group(device_id, req.group)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"assign group: {e}")
    return {"device_id": device_id, "group": req.group}


@router.delete("/{device_id}/group", dependencies=[Depends(_require_key)])
def remove_group(device_id: str, group: str) -> dict:
    """Remove a board from a Mender static group. The group name is the membership
    key in Mender (DELETE .../group/<name>). Idempotent (404 = already out)."""
    s = settings()
    try:
        mender_client(s).remove_from_group(device_id, group)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"remove group: {e}")
    return {"device_id": device_id, "removed_from": group}


# ── Merged timeline (P3): base (colony) + app (Mender) + state, chronological ──
@router.get("/{device_id}/timeline")
def device_timeline(device_id: str) -> dict:
    """The device side-panel feed: colony BASE deployments + Mender APP deployments
    that touched this board + its current Theia state — merged newest-first, each
    event authority-tagged. Mirrors the unified-deployments model (design §6), but
    scoped to one device. A failing source is reported, not fatal."""
    import json
    s = settings()
    events: list[dict] = []
    errors: dict[str, str] = {}

    # Resolve the device's identity keys (id, hostname, fleet) to match events.
    dev_name = None
    fleet = None
    try:
        for d in mender_client(s).devices():
            if d.get("id") == device_id:
                f = _flatten(d)
                dev_name, fleet = f.get("name"), f.get("fleet")
                # current-state markers (no timestamp → "now")
                if f.get("base_version"):
                    events.append({"authority": "base", "kind": "installed",
                                   "title": f"base {f['base_version']}",
                                   "detail": f"source={f.get('base_source') or f.get('base_authority') or '?'}",
                                   "ts": f.get("updated_ts"), "status": "current"})
                if f.get("artifact"):
                    events.append({"authority": "app", "kind": "installed",
                                   "title": f"app {f['artifact']}",
                                   "ts": f.get("updated_ts"), "status": "current"})
                for k, lbl in (("health", "health"), ("sm_state", "SM"),
                               ("ucm_version", "UCM")):
                    if f.get(k):
                        events.append({"authority": "state", "kind": k,
                                       "title": f"{lbl}: {f[k]}",
                                       "ts": f.get("updated_ts"), "status": "info"})
                break
    except Exception as e:  # noqa: BLE001
        errors["inventory"] = str(e)

    # ── APP plane: Mender deployments that included this device ──────────────
    # A deployment belongs to this device's history only when the device is in
    # the deployment's DEVICE LIST (Mender /deployments/{id}/devices, cached once
    # final) — never because the deployment simply has devices.
    from .deployments import deployment_device_list
    try:
        m = mender_client(s)
        st, data, _ = m._req("GET", f"{m.dep}?per_page=100")  # noqa: SLF001
        if st == 200:
            for d in json.loads(data or b"[]"):
                try:
                    dlist = deployment_device_list(m, d.get("id"), d.get("status"))
                except Exception as e:  # noqa: BLE001
                    errors["app"] = f"device list of {d.get('id')}: {e}"
                    continue
                mine = next((x for x in dlist if x.get("id") == device_id), None)
                if mine:
                    # THIS device's outcome in the deployment (success / failure /
                    # ...), not the deployment's own `finished`.
                    dst = mine.get("status") or d.get("status") or "?"
                    rb, on = mine.get("rolled_back_to"), mine.get("still_on")
                    events.append({
                        "authority": "app", "kind": "deployment",
                        "title": d.get("name") or d.get("artifact_name") or d.get("id"),
                        "detail": (f"{dst}: rolled back to {rb}" if rb else f"refused: still on {on}" if on else dst),
                        "ts": mine.get("created") or d.get("created"), "status": dst,
                        "rolled_back_to": rb, "has_log": bool(mine.get("log")),
                        "id": d.get("id"),
                        # a Mender app deployment has a per-device log — the
                        # frontend expands the event to fetch it
                        # (GET /api/deployments/{id}/devices/{device_id}/log).
                        "log_ref": {"deployment_id": d.get("id"),
                                    "device_id": device_id},
                    })
    except Exception as e:  # noqa: BLE001
        errors["app"] = str(e)

    # ── BASE plane: colony deployments for this rig (by hostname) ────────────
    try:
        for d in colony_client(s).deployments():
            rig = d.get("rig") or d.get("rig_id") or ""
            if dev_name and rig and (rig == dev_name or rig.startswith(str(dev_name))):
                stats = d.get("statistics") or {}
                # statistics is a counts dict {success,failure,pending,…}; a
                # status STRING is what the UI renders, so summarize it.
                st = stats.get("status")
                if isinstance(st, dict):
                    st = ", ".join(f"{k}={v}" for k, v in st.items() if v) or "queued"
                elif not isinstance(st, str):
                    st = d.get("status")
                if isinstance(st, dict):
                    st = ", ".join(f"{k}={v}" for k, v in st.items() if v) or "queued"
                rv = d.get("runtime_version") or (d.get("extra") or {}).get("runtime_version") or ""
                events.append({
                    "authority": "base", "kind": "deployment",
                    "title": f"{d.get('kind', 'orchestrate')} {rv}".strip(),
                    "detail": st or "?",
                    "ts": d.get("created") or d.get("created_ts"),
                    "status": st,
                    "id": d.get("id"),
                })
    except Exception as e:  # noqa: BLE001
        errors["base"] = str(e)

    # one clock: every ts as epoch seconds (ISO from Mender, float from colony),
    # sorted numerically, newest first; the UI renders it in local time.
    for e in events:
        e["ts"] = _epoch(e.get("ts"))
    events.sort(key=lambda e: e.get("ts") or 0.0, reverse=True)
    out: dict = {"device_id": device_id, "name": dev_name, "fleet": fleet,
                 "events": events, "count": len(events)}
    if errors:
        out["errors"] = errors
    return out
