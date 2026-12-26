"""The API's way to the signer (gs-vault), on the ground station's own network.

The API holds no key of a fleet and has nothing that opens the signer: it carries requests there and reads
public things from it. What the signer refuses, the API's caller gets as the signer said it.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from urllib.parse import urlencode

from fastapi import HTTPException

DOWN = "the signer (gs-vault) does not answer"


def _http(method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    url = os.environ.get("GS_VAULT_URL", "http://gs-vault:8080").rstrip("/") + path
    req = urllib.request.Request(url, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310  (a fixed scheme, our own network)
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except OSError as e:
        raise HTTPException(status_code=503, detail=f"{DOWN}: {e}") from None


transport = _http       # the tests put the signer's own application here


def ask(method: str, path: str, body: dict | None = None, *, with_key: bool = False, in_fleet: str | None = None,
        **query: str) -> dict:
    """One call to the signer. A refusal becomes this route's answer, with the signer's status and words.
    `with_key`: step 1's relay alone asks for the API key (signer.relay_sign); nothing else of the signer does.
    `in_fleet`: the fleet this call arrived for (the page's word, or the caller's at the host's door); a
    request that proves itself must be signed for that fleet."""
    q = {k: v for k, v in query.items() if v}
    headers = {"X-GS-Key": os.environ.get("GS_API_KEY", "")} if with_key else {}
    if in_fleet:
        headers["X-GS-Fleet"] = in_fleet
    headers = headers or None
    status, data = transport(method, path + ("?" + urlencode(q) if q else ""), body, headers)
    if status >= 400:
        raise HTTPException(status_code=status, detail=data.get("detail") or "refused by the signer")
    return data


def notices() -> list[str]:
    """What the fleet owner has to do, as the signer says it for each fleet (keys in two places, a CA from before)."""
    return [f"fleet {s['fleet']}: {n}" for s in ask("GET", "/v1/fleets")["fleets"] for n in s["notices"]]
