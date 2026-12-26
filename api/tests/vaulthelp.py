"""The security vault for the API's tests: a vault in a temporary folder with its fleets, and the signer's own
application in place of the ground station's network. What the fleet owner does at the host (vaultctl) the
helpers below do by calling the signer's functions."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO / "vault") not in sys.path:
    sys.path.insert(0, str(REPO / "vault"))


def a_vault(tmp: Path, monkeypatch, fleets: tuple[str, ...] = ("main",)) -> Path:
    from fastapi.testclient import TestClient
    from gs_api import vault_client
    from gs_vault import signer, store
    from gs_vault.app import app
    v = tmp / "security-vault"
    v.mkdir(mode=0o700, exist_ok=True)
    monkeypatch.setenv("GS_VAULT_DIR", str(v))
    monkeypatch.setenv("GS_WEB_TLS_DIR", str(tmp / "web-tls"))
    monkeypatch.setenv("GS_OWN_DIR", str(tmp / "gs-own"))
    for f in fleets:
        if f not in store.fleets():
            signer.fleet_new(f)
    http = TestClient(app)

    def transport(method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
        r = http.request(method, path, json=body, headers=headers)
        return r.status_code, (r.json() if r.content else {})
    monkeypatch.setattr(vault_client, "transport", transport)
    return v


def web_cert(names: list[str], ips: list[str], fleet: str = "main") -> Path:
    """vaultctl web-cert: the page's key and certificate, in <GS_WEB_TLS_DIR>/<fleet>."""
    import os
    from gs_vault import signer
    return signer.web_cert(fleet, names, ips, Path(os.environ["GS_WEB_TLS_DIR"]))


def host_cert(role: str, name: str, csr_pem: str, fleet: str = "main") -> str:
    """vaultctl cert: the ground station's own or a station's certificate."""
    from gs_vault import signer
    return signer.host_cert(fleet, name, role, csr_pem)["cert_pem"]


def any_cert(name: str, role: str, csr_pem: str, fleet: str = "main", days: int = 30) -> dict:
    """A certificate of any role straight from the fleet's CA, for a test that needs a caller of that role."""
    from gs_vault import certs
    return certs.issue(fleet, name, role, csr_pem, days=days)
