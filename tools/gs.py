#!/usr/bin/env python3
"""gs.py — scriptable client of the GS WEB API (the scriptable face of the UI).

This is the CI / dev / operator-script entry point. It calls the SAME /api the web
UI calls — it does NOT talk to Mender or MinIO directly (that's the backend's job,
which holds the credentials).

The ground station has two doors, and the address says which one this call takes:
  https://<gs>:<port>      the people's door (the page's port). You show an operator's certificate of the
                           fleet (tools/operator-cert.sh); no key is sent, and a key would change nothing.
  http://127.0.0.1:<port>  the host's door, on the ground station's own host only. It asks for X-GS-Key
                           (the file $GS_API_KEY_FILE names), a secret of that host that never leaves it:
                           this tool refuses to send it to any address but the host's own loopback.

This is NOT colony. colony does the factory runtime+services install. The USER
installs + updates software, via the web UI or this script (or the MCP in contrib/).

Usage:
  gs.py [--api URL] <command> [args]

  devices                          list enrolled rigs (fleet/artifact/health)
  apps                             the app vendoring catalog (fleet/app/versions)
  runtime                          the runtime vendoring catalog
  deployments                      rollout history
  status <dep_id>                  one deployment's status + statistics
  deploy-app <fleet> <app> <ver>   publish + deploy an app version to a fleet
        [--no-deploy]                 just upload to the GW, don't deploy
        [--wait]                      poll until the deployment finishes

Env: GS_API (default https://localhost:8088, the people's door on this machine);
     THEIA_GS_CA / THEIA_GS_CERT / THEIA_GS_CERT_KEY (default: what operator-cert.sh wrote);
     GS_API_KEY_FILE (the file with the X-GS-Key, for the host's door only; or GS_API_KEY).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

def door_tls(base: str):
    """The TLS side of a call, by the door the address names.

    https:// is the people's door (gs-web): it is checked against the fleet CA, and the caller shows an
    operator's certificate of the fleet. The three files are the ones tools/operator-cert.sh writes
    (~/.config/theia-fleet, or $THEIA_FLEET_DIR), or $THEIA_GS_CA / $THEIA_GS_CERT / $THEIA_GS_CERT_KEY.
    http:// is the host's door (gs-api on the host's loopback, with the key): no TLS, returns None."""
    if not base.lower().startswith("https://"):
        return None
    import ssl
    from pathlib import Path
    d = Path(os.environ.get("THEIA_FLEET_DIR") or Path.home() / ".config" / "theia-fleet")
    ca = os.environ.get("THEIA_GS_CA") or str(d / "ca.crt")
    crt = os.environ.get("THEIA_GS_CERT") or str(d / "operator.crt")
    key = os.environ.get("THEIA_GS_CERT_KEY") or str(d / "operator.key")
    missing = [p for p in (ca, crt, key) if not os.path.isfile(p)]
    if missing:
        raise SystemExit("gs: the ground station's page asks for an operator's certificate of the fleet; missing: "
                         + ", ".join(missing) + " (tools/operator-cert.sh makes them; or set THEIA_GS_CA, "
                         "THEIA_GS_CERT, THEIA_GS_CERT_KEY)")
    ctx = ssl.create_default_context(cafile=ca)
    ctx.verify_flags |= ssl.VERIFY_X509_STRICT      # as Python does by itself from 3.13 on: the same check everywhere
    ctx.load_cert_chain(crt, key)
    return ctx


def host_key() -> str:
    """The host's key: from the file $GS_API_KEY_FILE names, else $GS_API_KEY. Never from an argument:
    a command line is readable by every user of the host."""
    f = os.environ.get("GS_API_KEY_FILE", "")
    if f:
        with open(f) as fh:
            return fh.read().strip()
    return os.environ.get("GS_API_KEY", "")


def is_host_door(base: str) -> bool:
    """True when `base` is plain http on this machine's own loopback: the only place the host's key goes."""
    from urllib.parse import urlparse
    u = urlparse(base)
    return u.scheme.lower() == "http" and (u.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")


def key_for(base: str, key: str) -> str:
    """The key this call may carry to `base`. The key is a secret of the ground station's host:
    at the page (https) it is not sent; at the host's door (http on loopback) it is; to any other address
    it is REFUSED, because plain http over a network would show it to whoever listens."""
    if not key or base.lower().startswith("https://"):
        return ""
    if is_host_door(base):
        return key
    raise SystemExit(f"gs: {base} is neither the page (https://) nor the host's door (http://127.0.0.1:<port>): "
                     "the host's key is not sent over a network. Unset GS_API_KEY_FILE / GS_API_KEY to call "
                     "this address without it.")


class GS:
    def __init__(self, base: str, key: str = ""):
        self.base = base.rstrip("/")
        self.tls = door_tls(self.base)
        self.key = key_for(self.base, key)      # the key is the host's: only to the host's own loopback

    def _req(self, method: str, path: str, body: dict | None = None, fleet: str = "") -> dict:
        url = f"{self.base}/api{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if fleet:      # at the host's door: the fleet this call is for. The page names the fleet itself.
            req.add_header("X-GS-Fleet", fleet)
        if self.key:
            req.add_header("X-GS-Key", self.key)
        try:
            with urllib.request.urlopen(req, context=self.tls) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            try:
                detail = json.loads(detail).get("detail", detail)
            except json.JSONDecodeError:
                pass
            raise SystemExit(f"gs: {method} {path} → {e.code}: {detail}")
        except urllib.error.URLError as e:
            raise SystemExit(f"gs: cannot reach {self.base} ({e.reason})")

    def devices(self):
        return self._req("GET", "/devices")

    def apps(self):
        return self._req("GET", "/planes/apps")

    def runtime(self):
        return self._req("GET", "/planes/runtime")

    def deployments(self):
        return self._req("GET", "/deployments")

    def deployment(self, dep_id):
        return self._req("GET", f"/deployments/{dep_id}")

    def publish(self, fleet, app, version, deploy):
        return self._req("POST", "/planes/apps/publish",
                         {"fleet": fleet, "app": app, "version": version, "deploy": deploy})


def _client(args) -> GS:
    base = args.api or os.environ.get("GS_API", "https://localhost:8088")
    key = host_key()
    return GS(base, key)


def cmd_devices(g, _a):
    d = g.devices()
    devices = d.get("devices", [])
    # the API's fast list (observed: false: the update server's state, the boards not looked at live) carries
    # neither 'count' nor 'fleets'; they are counted here, in the shape the full answer has
    fleets = d.get("fleets")
    if fleets is None:
        fleets = {}
        for dev in devices:
            if dev.get("fleet"):
                fleets[dev["fleet"]] = fleets.get(dev["fleet"], 0) + 1
    seen = "" if d.get("observed", True) else "  (the fast list: the boards were not looked at live)"
    print(f"# {len(devices)} device(s)  fleets={fleets}{seen}")
    for dev in devices:
        print(f"  {str(dev.get('id'))[:12]}  fleet={dev.get('fleet')}  "
              f"artifact={dev.get('artifact')}  health={dev.get('health') or '-'}")


def cmd_apps(g, _a):
    tree = g.apps().get("tree", {})
    for fleet, apps in tree.items():
        print(f"# fleet {fleet}")
        for app, vers in apps.items():
            print(f"  {app}: {', '.join(v['version'] for v in vers)}")


def cmd_runtime(g, _a):
    for r in g.runtime().get("releases", []):
        if "_error" in r:
            continue
        print(f"  {r.get('version')}  distro={r.get('distro')}  key={r.get('_key')}")


def cmd_deployments(g, _a):
    for d in g.deployments().get("deployments", []):
        print(f"  {d.get('id', '')[:12]}  {d.get('name')}  "
              f"{d.get('status')}  artifact={d.get('artifact_name')}")


def cmd_status(g, a):
    d = g.deployment(a.dep_id)
    dep = d.get("deployment", {})
    print(f"{dep.get('name')}: {dep.get('status')}  artifact={dep.get('artifact_name')}")
    print(f"  statistics: {json.dumps(d.get('statistics', {}))}")


def cmd_deploy_app(g, a):
    deploy = not a.no_deploy
    r = g.publish(a.fleet, a.app, a.version, deploy)
    print(f"[gs] {r.get('upload')}  artifact={r.get('artifact_name')}")
    dep = r.get("deployment")
    if dep:
        print(f"[gs] deployment {dep['id'][:12]} → {dep['devices']} device(s) in '{a.fleet}'")
        if a.wait:
            _wait(g, dep["id"])
    elif deploy:
        print("[gs] no deployment created (no matching devices?)")


def _wait(g, dep_id, timeout=600):
    print(f"[gs] waiting on deployment {dep_id[:12]}…")
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        d = g.deployment(dep_id)
        st = d.get("deployment", {}).get("status")
        if st != last:
            print(f"  status: {st}  {json.dumps(d.get('statistics', {}).get('status', {}))}")
            last = st
        if st in ("finished", "aborted"):
            return
        time.sleep(5)
    print("[gs] wait timed out")


def main() -> int:
    p = argparse.ArgumentParser(prog="gs", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--api", help="GS API base URL ($GS_API)")
    # no --key: a key on a command line is readable by every user of the host. $GS_API_KEY_FILE names its file.
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("devices").set_defaults(fn=cmd_devices)
    sub.add_parser("apps").set_defaults(fn=cmd_apps)
    sub.add_parser("runtime").set_defaults(fn=cmd_runtime)
    sub.add_parser("deployments").set_defaults(fn=cmd_deployments)
    sp = sub.add_parser("status"); sp.add_argument("dep_id"); sp.set_defaults(fn=cmd_status)
    sp = sub.add_parser("deploy-app")
    sp.add_argument("fleet"); sp.add_argument("app"); sp.add_argument("version")
    sp.add_argument("--no-deploy", action="store_true", help="upload only")
    sp.add_argument("--wait", action="store_true", help="poll until finished")
    sp.set_defaults(fn=cmd_deploy_app)
    args = p.parse_args()
    g = _client(args)
    args.fn(g, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
