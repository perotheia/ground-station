"""Upstream clients — the Mender Management API + the MinIO distribution planes.

The Mender client is REUSED verbatim from fleet/fleet.py (the OTA spine — one
implementation, CLI and API share it). The plane client is a thin S3 lister over
MinIO that reads the index.json each plane writes (theia release --runtime / -app).
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from .settings import Settings

# ---- import the existing Mender client from fleet/fleet.py (no copy) ----------
# fleet.py lives at ground-station/fleet/fleet.py; load it as a module so the API
# and the CLI share ONE Mender Management API implementation.
_FLEET = Path(__file__).resolve().parents[2] / "fleet" / "fleet.py"


def _load_fleet():
    spec = importlib.util.spec_from_file_location("gs_fleet", _FLEET)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules["gs_fleet"] = mod
    spec.loader.exec_module(mod)
    return mod


fleet = _load_fleet()
Mender = fleet.Mender  # the Management API client (urllib-only)


def mender_client(s: Settings):
    """A configured Mender Management API client (from fleet.py)."""
    from .checks import guarded
    from .fleetbind import bound_mender
    # outermost: bound to the fleet (the register); then the check that the artifact fits
    return bound_mender(guarded(Mender))(s.mender_server, s.mender_token,
                                         insecure=s.mender_insecure, flavor=s.mender_flavor)


def _attr(dev: dict, name: str):
    for a in dev.get("attributes", []) or []:
        if a["name"] == name:
            v = a["value"]
            return v[0] if isinstance(v, list) and v else v
    return None


def _attr_raw(dev: dict, name: str):
    """The attribute value WITHOUT collapsing a multi-value list to its first
    element (unlike _attr). device_type often repeats across inventory scopes
    (e.g. ['theia-rig', 'theia-gateway']); fleet matching must see EVERY value,
    or a board that gained a second device_type is invisible to the new fleet."""
    for a in dev.get("attributes", []) or []:
        if a["name"] == name:
            return a["value"]
    return None


def resolve_fleet(m, fleet: str) -> list[str]:
    """A FLEET is a hardware-capability class == the Mender device_type. We deploy
    device-by-device (no Mender groups): resolve the fleet to the ids of every
    enrolled device whose device_type matches. The deployment API takes a device
    list, so this is the targeting primitive for both first-install + increments."""
    out = []
    for d in m.devices():
        dt = _attr_raw(d, "device_type")   # raw — keep ALL device_type values
        # device_type can repeat across scopes; match if any value equals the fleet
        vals = dt if isinstance(dt, list) else [dt]
        if fleet in [str(x) for x in (vals or [])] or dt == fleet:
            out.append(d["id"])
    return out


# ---- MinIO distribution planes (S3) -------------------------------------------
# boto3 is the only heavy dep; isolate it so the rest of the API imports without it.
class PlaneClient:
    """Reads the two distribution planes (theia-runtime, theia-swp) from MinIO.

    Each plane is keyed by an index.json that `theia release` writes:
      runtime:  theia-runtime/<ver>[-<distro>]/index.json   {version, distro, debs[]}
      swp:      theia-swp/user-software/<fleet>/<app>/<ver>/index.json
                                                            {fleet, app, version, files[]}
    The catalog = walk the bucket for index.json objects and parse them. This is
    the VENDORING view (what's publishable), distinct from Mender's deployed view.
    """

    def __init__(self, s: Settings):
        import boto3  # noqa: PLC0415 — isolate the heavy import
        from botocore.config import Config
        self._s3 = boto3.client(
            "s3", endpoint_url=s.s3_endpoint,
            aws_access_key_id=s.s3_access_key,
            aws_secret_access_key=s.s3_secret_key,
            config=Config(signature_version="s3v4"), region_name="us-east-1")
        self._runtime = s.s3_runtime_bucket
        self._swp = s.s3_swp_bucket
        self._roles = s.s3_roles_bucket
        self._dists = s.s3_distributions_bucket
        self._rollouts = s.s3_rollouts_bucket
        self._depot = s.s3_depot_bucket         # made here with the others; what is in it: assetstore.py

    # ── per-device SWP verify key (the opt-in override of the fleet key) ────────
    # The Mender tag is the operator record of truth; we MIRROR it to the runtime
    # provisioning plane at provisioning/by-name/<device>.pem so colony's
    # install-mender.yml (which fetches from the runtime bucket, and does NOT talk
    # to Mender) can prefer it over the fleet key. Keyed by device NAME — the
    # identity colony's `provision <target>` already has.
    def _verify_key_s3key(self, device: str) -> str:
        return f"provisioning/by-name/{device}.pem"

    def put_verify_key(self, device: str, pem: str) -> None:
        """Mirror a device's verify PEM to the runtime plane for colony to fetch."""
        self._s3.put_object(Bucket=self._runtime,
                            Key=self._verify_key_s3key(device),
                            Body=pem.encode(), ContentType="application/x-pem-file")

    def delete_verify_key(self, device: str) -> None:
        """Drop a device's per-device key → colony falls back to the fleet key."""
        try:
            self._s3.delete_object(Bucket=self._runtime,
                                   Key=self._verify_key_s3key(device))
        except Exception:  # noqa: BLE001 — absent is fine (idempotent clear)
            pass

    def make_buckets(self) -> list[str]:
        """Create the planes' buckets that are not there; the names of the new ones."""
        have = {b["Name"] for b in self._s3.list_buckets().get("Buckets", [])}
        new = [b for b in (self._runtime, self._swp, self._roles, self._dists, self._rollouts, self._depot) if b not in have]
        for b in new:
            self._s3.create_bucket(Bucket=b)
        return new

    def _indexes(self, bucket: str) -> list[dict]:
        out: list[dict] = []
        try:
            paginator = self._s3.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=bucket):
                for obj in page.get("Contents", []) or []:
                    key = obj["Key"]
                    if key.endswith("index.json"):
                        body = self._s3.get_object(Bucket=bucket, Key=key)["Body"].read()
                        try:
                            d = json.loads(body)
                            d["_key"] = key
                            out.append(d)
                        except json.JSONDecodeError:
                            continue
        except Exception as e:  # noqa: BLE001 — surface a partial catalog, not a 500
            out.append({"_error": str(e), "_bucket": bucket})
        return out

    def runtime_catalog(self) -> list[dict]:
        """Every published runtime release: {version, distro, key, debs[]}."""
        return [i for i in self._indexes(self._runtime) if i.get("plane") == "runtime"
                or "debs" in i or "_error" in i]

    def swp_catalog(self) -> list[dict]:
        """Every published Software Package: {fleet, app, version, artifact, files[]}."""
        return [i for i in self._indexes(self._swp)
                if i.get("plane") in ("swp", "app") or "app" in i or "_error" in i]

    def distributions_catalog(self) -> list[dict]:
        """Every Distribution (bundle): index.json under theia-distributions/
        <name>/<ver>/. {name, version, apps:[{fleet,app,version}], runtime_version}.
        runtime_version is ABI-AGNOSTIC (resolved per-rig at deploy)."""
        return [i for i in self._indexes(self._dists)
                if i.get("plane") == "distribution" or "apps" in i or "_error" in i]

    def save_distribution(self, name: str, version: str, dist: dict) -> str:
        key = f"{name}/{version}/index.json"
        body = json.dumps({"plane": "distribution", "name": name,
                           "version": version, **dist}).encode()
        self._s3.put_object(Bucket=self._dists, Key=key, Body=body,
                            ContentType="application/json")
        return key

    def delete_distribution(self, name: str, version: str) -> int:
        if not (name and version):
            raise ValueError("delete_distribution: name/version required")
        pfx = f"{name}/{version}/"
        paginator = self._s3.get_paginator("list_objects_v2")
        keys = [o["Key"] for page in paginator.paginate(Bucket=self._dists, Prefix=pfx)
                for o in page.get("Contents", [])]
        for k in keys:
            self._s3.delete_object(Bucket=self._dists, Key=k)
        return len(keys)

    # -- Rollouts: a STATEFUL, NAMED entity (survives reload; server-observable).
    #    Unlike a Distribution (name+version bundle), a rollout is a phased UPGRADE
    #    of an app group: s3://theia-rollouts/<name>/index.json holds the whole plan
    #    + live status. advance/abort key on the NAME (re-read the plan from S3).
    def rollouts_catalog(self) -> list[dict]:
        """Every rollout: index.json under theia-rollouts/<name>/.
        {name, app, from_version, to_version, direction, target, phases[], status}."""
        return [i for i in self._indexes(self._rollouts)
                if i.get("plane") == "rollout" or "phases" in i or "_error" in i]

    def fetch_rollout(self, name: str) -> dict | None:
        """The single rollout entity by name (None if absent)."""
        if not name:
            return None
        try:
            body = self._s3.get_object(Bucket=self._rollouts,
                                       Key=f"{name}/index.json")["Body"].read()
            d = json.loads(body)
            d["_key"] = f"{name}/index.json"
            return d
        except Exception:  # noqa: BLE001 -- absent / malformed -> not found
            return None

    def save_rollout(self, name: str, doc: dict) -> str:
        """Write/overwrite the rollout entity. `doc` carries the full plan +
        status; advance/abort re-save the same key with an updated status."""
        if not name:
            raise ValueError("save_rollout: name required")
        key = f"{name}/index.json"
        body = json.dumps({"plane": "rollout", "name": name, **doc}).encode()
        self._s3.put_object(Bucket=self._rollouts, Key=key, Body=body,
                            ContentType="application/json")
        return key

    def delete_rollout(self, name: str) -> int:
        """Delete every object under the rollout's prefix. Returns the count."""
        if not name:
            raise ValueError("delete_rollout: name required")
        pfx = f"{name}/"
        paginator = self._s3.get_paginator("list_objects_v2")
        keys = [o["Key"] for page in paginator.paginate(Bucket=self._rollouts, Prefix=pfx)
                for o in page.get("Contents", [])]
        for k in keys:
            self._s3.delete_object(Bucket=self._rollouts, Key=k)
        return len(keys)

    def roles_catalog(self) -> list[dict]:
        """Every published ROLE artifact. The roles plane has NO index.json — it's
        a tree of `<fleet>/<version>/<role>.mender` (theia release-role). Walk for
        the .mender objects and derive {fleet, version, role, key, size}."""
        out: list[dict] = []
        try:
            paginator = self._s3.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self._roles):
                for obj in page.get("Contents", []) or []:
                    key = obj["Key"]
                    if not key.endswith(".mender"):
                        continue
                    parts = key.split("/")
                    # <fleet>/<version>/<role>.mender
                    fleet = parts[0] if len(parts) >= 3 else ""
                    version = parts[1] if len(parts) >= 3 else ""
                    role = parts[-1][:-len(".mender")]
                    out.append({"plane": "role", "fleet": fleet, "version": version,
                                "role": role, "key": key, "size": obj.get("Size")})
        except Exception as e:  # noqa: BLE001
            out.append({"_error": str(e), "_bucket": self._roles})
        return out

    def presign(self, bucket_kind: str, key: str, expires: int = 3600) -> str:
        bucket = self._runtime if bucket_kind == "runtime" else self._swp
        return self._s3.generate_presigned_url(
            "get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=expires)

    def fetch(self, bucket_kind: str, key: str) -> bytes:
        bucket = self._runtime if bucket_kind == "runtime" else self._swp
        return self._s3.get_object(Bucket=bucket, Key=key)["Body"].read()

    # ── plane management (Releases ACT: pin/delete) ──────────────────────────
    def app_prefix(self, fleet: str, app: str, version: str) -> str:
        return f"user-software/{fleet}/{app}/{version}/"

    def is_pinned(self, fleet: str, app: str, version: str) -> bool:
        try:
            self._s3.head_object(Bucket=self._swp,
                                 Key=self.app_prefix(fleet, app, version) + ".pinned")
            return True
        except Exception:  # noqa: BLE001
            return False

    def set_pin(self, fleet: str, app: str, version: str, pinned: bool) -> None:
        key = self.app_prefix(fleet, app, version) + ".pinned"
        if pinned:
            self._s3.put_object(Bucket=self._swp, Key=key, Body=b"1")
        else:
            self._s3.delete_object(Bucket=self._swp, Key=key)

    def delete_app(self, fleet: str, app: str, version: str) -> int:
        """Delete every object under the app version's prefix. Returns the count."""
        if not (fleet and app and version):
            raise ValueError("delete_app: fleet/app/version all required (refusing a bucket-wide delete)")
        pfx = self.app_prefix(fleet, app, version)
        # SAFETY: a prefix must be specific (>= the 4 path segments). Never mass-delete.
        if pfx.count("/") < 4 or pfx in ("user-software/", "/"):
            raise ValueError(f"delete_app: refusing unsafe prefix {pfx!r}")
        paginator = self._s3.get_paginator("list_objects_v2")
        keys = [o["Key"] for page in paginator.paginate(Bucket=self._swp, Prefix=pfx)
                for o in page.get("Contents", [])]
        for k in keys:
            self._s3.delete_object(Bucket=self._swp, Key=k)
        return len(keys)

    # ── RUNTIME plane management (same .pinned-marker model as apps, but on the
    #    runtime bucket keyed by the version dir `<key>/`). GS stays STATELESS —
    #    the pin is an S3 object next to the release, not GS-held state. ────────
    def runtime_prefix(self, key: str) -> str:
        return f"{key}/"          # the version dir, e.g. 0.2.4-bookworm-arm64/

    def runtime_is_pinned(self, key: str) -> bool:
        try:
            self._s3.head_object(Bucket=self._runtime,
                                 Key=self.runtime_prefix(key) + ".pinned")
            return True
        except Exception:  # noqa: BLE001
            return False

    def set_runtime_pin(self, key: str, pinned: bool) -> None:
        marker = self.runtime_prefix(key) + ".pinned"
        if pinned:
            self._s3.put_object(Bucket=self._runtime, Key=marker, Body=b"1")
        else:
            self._s3.delete_object(Bucket=self._runtime, Key=marker)

    def delete_runtime(self, key: str) -> int:
        """Delete every object under a runtime version's prefix. Returns the count."""
        if not key or len(str(key).strip()) < 3:
            raise ValueError("delete_runtime: a specific runtime key is required (refusing a bucket-wide delete)")
        pfx = self.runtime_prefix(key)
        if pfx in ("/", ""):
            raise ValueError(f"delete_runtime: refusing unsafe prefix {pfx!r}")
        paginator = self._s3.get_paginator("list_objects_v2")
        keys = [o["Key"] for page in paginator.paginate(Bucket=self._runtime, Prefix=pfx)
                for o in page.get("Contents", [])]
        for k in keys:
            self._s3.delete_object(Bucket=self._runtime, Key=k)
        return len(keys)


def split_error(rows: list[dict]) -> tuple[list[dict], dict]:
    """A catalog without its error rows, and {"error": sentence} when its store could not be read (else {})."""
    bad = next((r for r in rows if "_error" in r), None)
    return ([r for r in rows if "_error" not in r],
            {"error": f"the store {bad.get('_bucket')} cannot be read: {bad['_error']}"} if bad else {})


def plane_client(s: Settings) -> PlaneClient:
    from .fleetbind import bound_store
    return bound_store(PlaneClient)(s)
