#!/usr/bin/env python3
"""fleet/fleet.py (ground-station) — the fleet OTA spine (Mender Management API client).

The transport is a **Mender server**: you upload a `theia-release` artifact, create a *deployment* to a device *group*, and
the rig's mender client pulls it — the theia-release update module (theia-update
on the board) lays it, checks it and keeps it or goes back.

This is the MINIMAL, REUSABLE harness. The real management server (next release)
is a service that owns campaigns, approval, phased rollout, dependency graphs —
but it talks to Mender through these SAME Management API calls. So this file is the
spine: a thin, dependency-light client (urllib only) over the endpoints the real
server will reuse, plus a CLI to drive the loop by hand today.

Concept map (where this sits):
    colony provision                → identity/PKI/VPN, the key made on the rig [day-0]
    fleet.py    (this)              → OTA: upload+deploy via Mender API [day-2, field]
    api/gs_api/routers/vehicles.py  → an update of several boards       [UCM + one deployment per board]

Mender Management API (paths verified against the OSS server v4.0.1 on labhost):
    POST /api/management/v1/deployments/artifacts             upload a .mender
    GET  /api/management/v1/deployments/artifacts             list artifacts
    POST /api/management/v1/deployments/deployments           create a deployment
    GET  /api/management/v1/deployments/deployments/{id}      deployment status
    GET  /api/management/v1/deployments/deployments/{id}/statistics  rollup
    GET  /api/management/v1/inventory/devices                 device groups
    POST /api/management/v1/useradm/auth/login                JWT (basic-auth)
    POST /api/management/v1/useradm/settings/tokens           mint a PAT

Note: hosted Mender (hosted.mender.io) uses the v2 artifact/deployment paths; the
OSS v4 server nests them under /deployments/. The DEPLOY_BASE/ARTIFACT_BASE below
default to the OSS v4 layout; override via --api-flavor hosted if you target SaaS.

Auth: a Personal Access Token (PAT) minted in the Mender UI / `useradm`. Pass via
--token or $MENDER_TOKEN. Server URL via --server or $MENDER_SERVER
(default https://localhost — the local compose server).

Usage:
    fleet.py upload   <artifact.mender>
    fleet.py artifacts
    fleet.py deploy   <artifact-name> <device-group> [--name <deployment-name>]
    fleet.py status   <deployment-id>
    fleet.py devices  [--group <g>]
    fleet.py release  <version> <release-dir> <device-group>   # build+upload+deploy

`release` is the one-shot the real server's "roll out version X to group G" maps
onto: it shells out to mender/artifact/build-artifact.sh, uploads, and deploys.
"""
import argparse
import json
import os
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
BUILD_ARTIFACT = HERE.parent / "mender" / "artifact" / "build-artifact.sh"

# --- the management-API surface (the spine the real server reuses) -----------

class Mender:
    """Thin Mender Management API client. urllib only — no requests dep, so it
    drops into the framework image / CI without extra packages."""

    # The OSS v4 server nests the deployments plane under /deployments/; hosted
    # Mender flattens it. Pick the base prefixes by flavor.
    BASES = {
        "oss":    {"art": "/api/management/v1/deployments/artifacts",
                   "dep": "/api/management/v1/deployments/deployments"},
        "hosted": {"art": "/api/management/v2/deployments/artifacts",
                   "dep": "/api/management/v1/deployments"},
    }

    def __init__(self, server: str, token: str, insecure: bool = False,
                 flavor: str = "oss"):
        self.server = server.rstrip("/")
        self.token = token
        self.art = self.BASES[flavor]["art"]
        self.dep = self.BASES[flavor]["dep"]
        # The local compose server uses a self-signed cert; --insecure skips
        # verification (dev only — the real server pins a CA).
        # MENDER_CA (a PEM file) pins the gateway certificate: the normal mode. insecure only for a throwaway dev box.
        ca = os.environ.get("MENDER_CA", "")
        if insecure:
            self._ctx = ssl._create_unverified_context()
        elif ca:
            self._ctx = ssl.create_default_context(cafile=ca)
        else:
            self._ctx = None

    def _req(self, method: str, path: str, *, body=None, ctype=None,
             raw: bytes | None = None) -> tuple[int, bytes, dict]:
        url = f"{self.server}{path}"
        data = raw if raw is not None else (
            json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        if ctype:
            req.add_header("Content-Type", ctype)
        elif body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, context=self._ctx) as r:
                return r.status, r.read(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    # ---- artifacts ----
    def artifact_head(self, art_id: str, limit: int = 262144) -> bytes:
        """The first bytes of an artifact's file, by the update server's own download link (a range, never the
        whole file): its version, manifest, manifest.sig and header come first."""
        st, body, _ = self._req("GET", f"{self.art}/{urllib.parse.quote(art_id, safe='')}/download")
        if st != 200:
            raise RuntimeError(f"artifact {art_id} download link: HTTP {st} {body[:200]!r}")
        uri = json.loads(body)["uri"]
        req = urllib.request.Request(uri, headers={"Range": f"bytes=0-{limit - 1}"})
        with urllib.request.urlopen(req, context=self._ctx, timeout=60) as r:
            if r.status not in (200, 206):
                raise RuntimeError(f"artifact {art_id}: HTTP {r.status} from the update server's storage")
            return r.read(limit)

    def upload_artifact(self, mender_file: Path, description: str = "") -> str:
        """POST a .mender as multipart/form-data. Returns the Location id."""
        boundary = f"----theia{uuid.uuid4().hex}"
        blob = mender_file.read_bytes()
        parts = []
        if description:
            parts += [f"--{boundary}".encode(),
                      b'Content-Disposition: form-data; name="description"', b"",
                      description.encode()]
        parts += [
            f"--{boundary}".encode(),
            (f'Content-Disposition: form-data; name="artifact"; '
             f'filename="{mender_file.name}"').encode(),
            b"Content-Type: application/octet-stream", b"", blob,
            f"--{boundary}--".encode(), b"",
        ]
        payload = b"\r\n".join(parts)
        st, data, hdrs = self._req(
            "POST", self.art,
            raw=payload, ctype=f"multipart/form-data; boundary={boundary}")
        if st not in (201, 200):
            raise RuntimeError(f"upload failed [{st}]: {data.decode(errors='replace')[:300]}")
        loc = hdrs.get("Location", "")
        return loc.rstrip("/").split("/")[-1]

    def list_artifacts(self) -> list:
        st, data, _ = self._req("GET", f"{self.art}?per_page=200")
        if st != 200:
            raise RuntimeError(f"list artifacts [{st}]: {data.decode(errors='replace')[:200]}")
        return json.loads(data or b"[]")

    # ---- deployments ----
    def create_deployment(self, name: str, artifact_name: str,
                          devices: list[str]) -> str:
        """Create a deployment of <artifact_name> to an explicit device-id list.
        (Group rollouts use create_deployment_for_group below — the v1 API takes a
        device list; a group is resolved to its devices by the caller.)"""
        st, data, hdrs = self._req(
            "POST", self.dep,
            body={"name": name, "artifact_name": artifact_name, "devices": devices})
        if st != 201:
            raise RuntimeError(f"create deployment [{st}]: {data.decode(errors='replace')[:300]}")
        return hdrs.get("Location", "").rstrip("/").split("/")[-1]

    def deployment_status(self, dep_id: str) -> dict:
        st, data, _ = self._req("GET", f"{self.dep}/{dep_id}")
        if st != 200:
            raise RuntimeError(f"status [{st}]: {data.decode(errors='replace')[:200]}")
        return json.loads(data or b"{}")

    def deployment_statistics(self, dep_id: str) -> dict:
        st, data, _ = self._req("GET", f"{self.dep}/{dep_id}/statistics")
        if st != 200:
            raise RuntimeError(f"statistics [{st}]: {data.decode(errors='replace')[:200]}")
        return json.loads(data or b"{}")

    def deployment_devices(self, dep_id: str) -> list:
        """Per-device status within a deployment (the rollup drilled down):
        GET .../{id}/devices/list → [{id, status, substate, …}]. This is the
        detail the GUI's status-count summary hides — WHICH device is failing.
        The devices appear as each asks for updates + evaluates this deployment."""
        st, data, _ = self._req(
            "GET", f"{self.dep}/{dep_id}/devices/list?per_page=500")
        if st == 404:                       # older/hosted path fallback
            st, data, _ = self._req("GET", f"{self.dep}/{dep_id}/devices")
        if st != 200:
            raise RuntimeError(f"devices [{st}]: {data.decode(errors='replace')[:200]}")
        return json.loads(data or b"[]")

    def deployment_device_log(self, dep_id: str, device_id: str) -> str:
        """The on-device OTA update LOG for one device in a deployment:
        GET .../{id}/devices/{devid}/log (text/plain). This is the Mender log —
        the actual theia-swp/theia-release update-module output the device
        submitted — NOT exposed by our GS UI today. 404 = no log yet (the
        device hasn't reported one). Returns the log text (or '' on 404)."""
        st, data, _ = self._req(
            "GET", f"{self.dep}/{dep_id}/devices/{device_id}/log")
        if st == 404:
            return ""
        if st != 200:
            raise RuntimeError(f"device log [{st}]: {data.decode(errors='replace')[:200]}")
        return data.decode(errors="replace")

    def device_deployment_history(self, device_id: str) -> list:
        """A device's deployment HISTORY (every deployment it was part of + the
        outcome): GET /deployments/devices/{id}/history. The per-device timeline
        the GUI scatters across per-deployment views."""
        st, data, _ = self._req(
            "GET",
            f"/api/management/v1/deployments/deployments/devices/{device_id}/history")
        if st != 200:
            raise RuntimeError(f"history [{st}]: {data.decode(errors='replace')[:200]}")
        return json.loads(data or b"[]")

    def abort_deployment(self, dep_id: str) -> bool:
        """Abort an in-flight deployment (the Mender transport-plane cancel):
        PUT .../{id}/status {status: aborted}. Devices not yet finished stop
        and take back what they had begun."""
        st, data, _ = self._req(
            "PUT", f"{self.dep}/{dep_id}/status", body={"status": "aborted"})
        if st not in (200, 204):
            raise RuntimeError(f"abort [{st}]: {data.decode(errors='replace')[:200]}")
        return True

    # ---- inventory (device groups) ----
    def devices(self, group: str | None = None) -> list:
        path = "/api/management/v1/inventory/devices?per_page=500"
        if group:
            path += f"&group={group}"
        st, data, _ = self._req("GET", path)
        if st != 200:
            raise RuntimeError(f"devices [{st}]: {data.decode(errors='replace')[:200]}")
        return json.loads(data or b"[]")

    def device_ids_in_group(self, group: str) -> list[str]:
        return [d["id"] for d in self.devices(group)]

    def remove_from_group(self, device_id: str, group: str) -> bool:
        """Remove a device from a Mender static group (DELETE the group membership).
        Idempotent-ish: a 404 (not in the group) is treated as success."""
        st, data, _ = self._req(
            "DELETE",
            f"/api/management/v1/inventory/devices/{device_id}/group/{group}")
        if st not in (204, 200, 404):
            raise RuntimeError(f"remove_from_group [{st}]: {data.decode(errors='replace')[:200]}")
        return True

    def list_groups(self) -> list[str]:
        """All static group names defined in Mender inventory."""
        st, data, _ = self._req("GET", "/api/management/v1/inventory/groups")
        if st != 200:
            raise RuntimeError(f"list_groups [{st}]: {data.decode(errors='replace')[:200]}")
        return json.loads(data or b"[]")

    # ---- device lifecycle (deviceauth + inventory): the Connect-Device plumbing -
    def auth_devices(self) -> list:
        """Every device auth-set (deviceauth v2) — id, identity_data, status."""
        st, data, _ = self._req(
            "GET", "/api/management/v2/devauth/devices?per_page=500")
        if st != 200:
            raise RuntimeError(f"auth_devices [{st}]: {data.decode(errors='replace')[:200]}")
        return json.loads(data or b"[]")

    def find_by_identity(self, ident: str) -> dict | None:
        """The device auth-set whose identity matches `ident`. Identity is the
        board's stable handle for Connect: a `device_id` (the current UUID/name
        design). A MAC was the OLD identity — matched only as a legacy fallback
        (containers + UUID-identity boards report device_id, no mac)."""
        for d in self.auth_devices():
            idd = d.get("identity_data") or {}
            if idd.get("device_id") == ident or idd.get("mac") == ident:
                return d
        return None

    # Back-compat alias — the old name; identity is device_id now, not mac.
    def find_by_mac(self, mac: str) -> dict | None:
        return self.find_by_identity(mac)

    def accept_device(self, device_id: str, auth_set_id: str) -> bool:
        """Accept a pending auth-set → the device becomes deployable (Mender 'sees'
        it). The com/Observability side is separate (ListMachines, observational)."""
        st, data, _ = self._req(
            "PUT",
            f"/api/management/v2/devauth/devices/{device_id}/auth/{auth_set_id}/status",
            body={"status": "accepted"})
        if st not in (204, 200):
            raise RuntimeError(f"accept [{st}]: {data.decode(errors='replace')[:200]}")
        return True

    def set_auth_status(self, device_id: str, auth_set_id: str, status: str) -> bool:
        """Set an auth-set's status (accepted|rejected|dismissed|preauthorized) —
        the generic form of accept_device. Mender devauth v2."""
        st, data, _ = self._req(
            "PUT",
            f"/api/management/v2/devauth/devices/{device_id}/auth/{auth_set_id}/status",
            body={"status": status})
        if st not in (204, 200):
            raise RuntimeError(f"set_auth_status [{st}]: {data.decode(errors='replace')[:200]}")
        return True

    def preauthorize(self, identity_data: dict, pubkey: str) -> dict:
        """Pre-authorize a device BEFORE it checks in (devauth v2): submit its
        identity_data (e.g. {"mac": ...}) + public key. When the real device first
        connects with that identity+key it is auto-accepted (status preauthorized →
        accepted). POST /api/management/v2/devauth/devices."""
        st, data, hdrs = self._req(
            "POST", "/api/management/v2/devauth/devices",
            body={"identity_data": identity_data, "pubkey": pubkey})
        if st not in (201, 200):
            raise RuntimeError(f"preauthorize [{st}]: {data.decode(errors='replace')[:300]}")
        return {"location": hdrs.get("Location", ""), "status": "preauthorized"}

    def decommission_device(self, device_id: str) -> bool:
        """Remove the device (deviceauth) — the inverse of accept."""
        st, data, _ = self._req(
            "DELETE", f"/api/management/v2/devauth/devices/{device_id}")
        if st not in (204, 200):
            raise RuntimeError(f"decommission [{st}]: {data.decode(errors='replace')[:200]}")
        return True

    def delete_auth_set(self, device_id: str, auth_set_id: str) -> bool:
        """Delete ONE auth-set (deviceauth v2). Needed to purge an ACCEPTED orphan
        that a plain decommission leaves behind: Mender's device DELETE is an async
        workflow that does NOT remove an accepted auth-set with no live client, so
        the device lingers on the active list. Reject-then-delete the auth-set drops
        it. 404 = already gone (idempotent)."""
        st, data, _ = self._req(
            "DELETE",
            f"/api/management/v2/devauth/devices/{device_id}/auth/{auth_set_id}")
        if st not in (204, 200, 404):
            raise RuntimeError(f"delete_auth_set [{st}]: {data.decode(errors='replace')[:200]}")
        return True

    def purge_device(self, device_id: str) -> dict:
        """Fully remove a device from deviceauth — robust to the accepted-orphan
        case. Steps: DELETE the device (enqueues decommission), then for EACH of
        its auth-sets reject -> delete (so an accepted orphan with no client, which
        the async decommission won't reap, still drops off the active list).
        Idempotent; returns what it acted on. Raises only on a hard API error."""
        # snapshot the auth-sets before we delete the device wrapper
        auth_sets = []
        for d in self.auth_devices():
            if d.get("id") == device_id:
                auth_sets = [a.get("id") for a in (d.get("auth_sets") or []) if a.get("id")]
                break
        self.decommission_device(device_id)      # async; may leave an accepted orphan
        for aset in auth_sets:
            try:
                self.set_auth_status(device_id, aset, "rejected")
            except Exception:  # noqa: BLE001
                pass                              # already gone / not rejectable
            self.delete_auth_set(device_id, aset)
        # verify: is it still on the active deviceauth list?
        still = any(d.get("id") == device_id and d.get("status") != "noauth"
                    for d in self.auth_devices())
        return {"device_id": device_id, "auth_sets_cleared": auth_sets,
                "still_present": still}

    def assign_group(self, device_id: str, group: str) -> bool:
        """Put a device into a Mender group (the Connect optional step)."""
        st, data, _ = self._req(
            "PUT", f"/api/management/v1/inventory/devices/{device_id}/group",
            body={"group": group})
        if st not in (204, 200):
            raise RuntimeError(f"assign_group [{st}]: {data.decode(errors='replace')[:200]}")
        return True

    def get_tags(self, device_id: str) -> dict:
        """Current scope=tags inventory attributes for a device, as {name: value}.
        Empty on a device with no tags (or a read error — best effort, since the
        only caller is set_tags's merge and a fresh device legitimately has none)."""
        try:
            st, data, _ = self._req(
                "GET", f"/api/management/v1/inventory/devices/{device_id}")
            if st != 200:
                return {}
            d = json.loads(data or b"{}")
            return {a["name"]: a["value"]
                    for a in d.get("attributes", []) or []
                    if a.get("scope") == "tags"}
        except Exception:  # noqa: BLE001
            return {}

    def set_tags(self, device_id: str, tags: dict, *, replace: bool = False) -> bool:
        """Operator-set inventory TAGS (scope=tags). The base-state mirror (P2)
        writes base_version/base_authority here so Mender UX reflects colony.

        The Mender tags PUT REPLACES the whole tag set, so a naive write of one
        key wipes every other tag (the `name` display tag vanished on every
        deploy — the local_ip/base_version writer clobbered it). Default now
        MERGES: read the current tags and overlay the new keys, so each caller
        only touches its own keys. Pass replace=True for a deliberate full
        rewrite / clear ({} + replace=True clears)."""
        if not replace:
            merged = self.get_tags(device_id)
            merged.update(tags)
            tags = merged
        st, data, _ = self._req(
            "PUT", f"/api/management/v1/inventory/devices/{device_id}/tags",
            body=[{"name": k, "value": v} for k, v in tags.items()])
        if st not in (200, 204):
            raise RuntimeError(f"set_tags [{st}]: {data.decode(errors='replace')[:200]}")
        return True


# --- CLI ----------------------------------------------------------------------

def _client(args) -> Mender:
    server = args.server or os.environ.get("MENDER_SERVER", "https://localhost")
    token = args.token or os.environ.get("MENDER_TOKEN", "")
    if not token:
        sys.exit("no token: pass --token or set MENDER_TOKEN (a Mender PAT)")
    return Mender(server, token, insecure=args.insecure, flavor=args.api_flavor)


def cmd_upload(args) -> int:
    m = _client(args)
    aid = m.upload_artifact(Path(args.artifact), args.description)
    print(f"[fleet] uploaded {args.artifact} → artifact id {aid}")
    return 0


def cmd_artifacts(args) -> int:
    m = _client(args)
    for a in m.list_artifacts():
        print(f"  {a.get('name'):20} {a.get('device_types_compatible')}  "
              f"size={a.get('size')}  id={a.get('id')}")
    return 0


def cmd_deploy(args) -> int:
    m = _client(args)
    devices = m.device_ids_in_group(args.group)
    if not devices:
        sys.exit(f"no devices in group '{args.group}' (is the rig enrolled + grouped?)")
    name = args.name or f"theia-{args.artifact_name}-{args.group}"
    dep_id = m.create_deployment(name, args.artifact_name, devices)
    print(f"[fleet] deployment '{name}' → {len(devices)} device(s) in '{args.group}': id {dep_id}")
    return 0


def cmd_status(args) -> int:
    m = _client(args)
    dep = m.deployment_status(args.deployment_id)
    stats = m.deployment_statistics(args.deployment_id)
    print(f"[fleet] {dep.get('name')}: {dep.get('status')}  artifact={dep.get('artifact_name')}")
    print(f"        stats: {json.dumps(stats)}")
    return 0


def cmd_devices(args) -> int:
    m = _client(args)
    for d in m.devices(args.group):
        attrs = {a["name"]: a["value"] for a in d.get("attributes", [])}
        print(f"  {d['id']}  group={attrs.get('group','-')}  "
              f"device_type={attrs.get('device_type','-')}")
    return 0


def cmd_release(args) -> int:
    """The one-shot the real server's 'roll out <version> to <group>' maps onto:
    build the theia-release artifact, upload it, deploy it to the group."""
    out = Path(f"/tmp/theia-{args.version}.mender")
    print(f"[fleet] build {args.version} from {args.release_dir} → {out}")
    rc = subprocess.call([str(BUILD_ARTIFACT), args.version, args.release_dir,
                          args.device_type, str(out)])
    if rc != 0:
        return rc
    m = _client(args)
    m.upload_artifact(out, f"theia release {args.version}")
    print(f"[fleet] uploaded {args.version}")
    devices = m.device_ids_in_group(args.group)
    if not devices:
        sys.exit(f"no devices in group '{args.group}'")
    dep_id = m.create_deployment(f"theia-{args.version}-{args.group}", args.version, devices)
    print(f"[fleet] deployed {args.version} → '{args.group}' ({len(devices)} dev): id {dep_id}")
    print(f"[fleet] track:  fleet.py status {dep_id}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="fleet OTA via the Mender Management API")
    p.add_argument("--server", help="Mender server URL ($MENDER_SERVER)")
    p.add_argument("--token", help="Mender PAT ($MENDER_TOKEN)")
    p.add_argument("--insecure", action="store_true",
                   help="skip TLS verify (local self-signed compose server)")
    p.add_argument("--api-flavor", choices=["oss", "hosted"], default="oss",
                   help="API path layout: oss (v4 self-hosted, default) or hosted (SaaS)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("upload"); sp.add_argument("artifact")
    sp.add_argument("--description", default=""); sp.set_defaults(fn=cmd_upload)

    sp = sub.add_parser("artifacts"); sp.set_defaults(fn=cmd_artifacts)

    sp = sub.add_parser("deploy")
    sp.add_argument("artifact_name"); sp.add_argument("group")
    sp.add_argument("--name"); sp.set_defaults(fn=cmd_deploy)

    sp = sub.add_parser("status"); sp.add_argument("deployment_id")
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("devices"); sp.add_argument("--group")
    sp.set_defaults(fn=cmd_devices)

    sp = sub.add_parser("release")
    sp.add_argument("version"); sp.add_argument("release_dir"); sp.add_argument("group")
    sp.add_argument("--device-type", default="theia-rig")
    sp.set_defaults(fn=cmd_release)

    args = p.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
