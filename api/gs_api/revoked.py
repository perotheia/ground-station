"""A revoked unit is no longer accepted at the update server (step 2, line 16).

The fleet owner revokes a unit at the host (`vaultctl unit-revoke`). The register is the signer's; this thread
of the API reads it every half minute and has each revoked unit REJECTED at the update server: every
authentication set of its device that is accepted, pending or pre-authorised. Then it says to the signer what
it did, by a request that the API's own certificate for that fleet proves (purpose `unit-followed`); the
owner's command waits for that word and prints it.

It only ever takes away. A unit that is restored stays rejected until a person accepts it again.
"""
from __future__ import annotations

import base64
import json
import logging
import secrets
import threading
import time

from . import vault_client

log = logging.getLogger("uvicorn.error")
EVERY_S = 30
_said: dict[tuple[str, str], str] = {}          # (fleet, unit) -> the word already given to the signer


def reject_at_the_update_server(m, unit: str) -> tuple[str, str]:
    """("rejected" | "not known there" | "failed", a few words). `m`: the update server's client."""
    try:
        devices = [d for d in m.auth_devices() if (d.get("identity_data") or {}).get("device_id") == unit]
        if not devices:
            return "not known there", ""
        done = 0
        for d in devices:
            for a in d.get("auth_sets") or []:
                if a.get("status") in ("accepted", "pending", "preauthorized"):
                    m.set_auth_status(d["id"], a["id"], "rejected")
                    done += 1
        return "rejected", f"{done} authentication set(s) rejected now" if done else "it was rejected already"
    except Exception as e:  # noqa: BLE001
        return "failed", f"{type(e).__name__}: {e}"[:200]


def say(fleet: str, unit: str, says: str, detail: str) -> None:
    """Tell the signer, proved by the API's own certificate for the fleet. Without that certificate the unit
    is rejected all the same; only the owner's command does not get the word."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from .routers import pki
    d = pki.own_dir(fleet)
    if not ((d / pki.OWN_KEY).exists() and (d / pki.OWN_CERT).exists()):
        raise RuntimeError(f"no own certificate for the fleet {fleet!r}")
    key = serialization.load_pem_private_key((d / pki.OWN_KEY).read_bytes(), password=None)
    text = json.dumps({"purpose": "unit-followed", "fleet": fleet, "time": int(time.time()),
                       "nonce": secrets.token_urlsafe(24), "unit": unit, "update_server": says, "detail": detail})
    vault_client.ask("POST", "/v1/unit-followed", {
        "fleet": fleet, "text": text, "cert_pem": (d / pki.OWN_CERT).read_text(),
        "signature": base64.b64encode(key.sign(text.encode(), ec.ECDSA(hashes.SHA256()))).decode()})


def once(m) -> list[tuple[str, str, str]]:
    """One round: every revoked unit of every fleet. Returns (fleet, unit, word) of what was done."""
    out = []
    reg = vault_client.ask("GET", "/v1/units")
    revoked = {(u["fleet"], u["unit"]): u for u in reg["units"] if u.get("state") == "revoked"}
    for gone in [k for k in _said if k not in revoked]:
        del _said[gone]                                   # restored: a later revoke is followed anew
    for (fleet, unit), entry in sorted(revoked.items()):
        says, detail = reject_at_the_update_server(m, unit)
        out.append((fleet, unit, says))
        if _said.get((fleet, unit)) == says and (entry.get("update_server") or {}).get("says") == says:
            continue
        if _said.get((fleet, unit)) != says:
            (log.warning if says == "failed" else log.info)(
                "the revoked unit %s of the fleet %s at the update server: %s %s", unit, fleet, says, detail)
        try:
            say(fleet, unit, says, detail)
            _said[(fleet, unit)] = says
        except Exception as e:  # noqa: BLE001
            log.warning("the signer was not told about the revoked unit %s of the fleet %s: %s", unit, fleet,
                        getattr(e, "detail", e))
    return out


def follow(stop: threading.Event | None = None) -> None:
    from .clients import mender_client
    from .settings import settings
    while not (stop and stop.is_set()):
        try:
            once(mender_client(settings()))
        except Exception as e:  # noqa: BLE001  (the signer or the update server is not up: the next round)
            log.debug("revoked units were not followed this round: %s", getattr(e, "detail", e))
        if stop:
            stop.wait(EVERY_S)
        else:
            time.sleep(EVERY_S)
