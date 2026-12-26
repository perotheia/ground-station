"""The key that lets a board join the VPN is for one board, one use, and gone within a day (security model,
rule P4). Both places that can make one are checked: gs-api's vpn.py and the enrolment tool's client. No call
leaves the test; the token and the answers are made up."""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import types
from pathlib import Path

import pytest

DAY = 86400


@pytest.fixture
def minted(monkeypatch):
    """Call vpn.mint_rig_key_with_id against a fake Tailscale API; returns the request bodies it received."""
    from gs_api import vpn
    bodies: list[dict] = []

    def fake_urlopen(req, timeout=0):
        bodies.append(json.loads(req.data))
        return io.BytesIO(json.dumps({"key": "made-up-join-key", "id": "k1"}).encode())

    monkeypatch.setenv("TS_API_TOKEN", "made-up-api-token")
    monkeypatch.setattr(vpn.urllib.request, "urlopen", fake_urlopen)

    def mint(ttl: str | None) -> dict:
        if ttl is None:
            monkeypatch.delenv("GS_VPN_KEY_TTL", raising=False)
        else:
            monkeypatch.setenv("GS_VPN_KEY_TTL", ttl)
        assert vpn.mint_rig_key_with_id("unit-0001") == ("made-up-join-key", "k1")
        return bodies[-1]
    return mint


@pytest.mark.parametrize("ttl, want", [(None, 3600), ("900", 900), (str(DAY), DAY), ("0", 60), ("-5", 60),
                                       ("", 3600), ("ninety days", 3600)])
def test_the_joining_key_lives_a_day_at_most(minted, ttl, want):
    body = minted(ttl)
    assert body["expirySeconds"] == want and body["expirySeconds"] <= DAY


@pytest.mark.parametrize("ttl", [str(DAY + 1), "7776000"])
def test_a_lifetime_above_a_day_is_refused_and_no_key_is_made(monkeypatch, ttl):
    from gs_api import vpn
    asked: list = []
    monkeypatch.setenv("TS_API_TOKEN", "made-up-api-token")
    monkeypatch.setenv("GS_VPN_KEY_TTL", ttl)
    monkeypatch.setattr(vpn.urllib.request, "urlopen", lambda *a, **k: asked.append(a))
    with pytest.raises(RuntimeError, match="one day"):
        vpn.mint_rig_key_with_id("unit-0001")
    with pytest.raises(RuntimeError, match="one day"):
        vpn.mint_rig_key("unit-0001")
    assert asked == []                     # nothing was asked of the VPN's service


def test_the_joining_key_is_for_one_use_and_one_board(minted):
    create = minted(None)["capabilities"]["devices"]["create"]
    assert create["reusable"] is False
    assert create["tags"] == ["tag:fleet-rig"]


def _enrol_client(monkeypatch):
    """enroll/tailscale_client.py, loaded by path, with `requests` replaced: nothing is sent."""
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(Session=lambda: types.SimpleNamespace()))
    path = Path(__file__).resolve().parents[2] / "enroll" / "tailscale_client.py"
    spec = importlib.util.spec_from_file_location("enrol_tailscale_client", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    client = mod.TailscaleClient(api_token="made-up-api-token")
    sent: list[dict] = []
    client._req = lambda method, path, **kw: sent.append(kw["json"]) or {"key": "made-up-join-key"}
    return client, sent


def test_the_enrolment_client_makes_single_use_keys_of_a_day_at_most(monkeypatch):
    client, sent = _enrol_client(monkeypatch)
    assert client.create_authkey() == "made-up-join-key"
    assert client.create_authkey(expiry_seconds=DAY) == "made-up-join-key"
    for ttl in (DAY + 1, 7776000):
        with pytest.raises(ValueError, match="one day"):
            client.create_authkey(expiry_seconds=ttl)
    assert len(sent) == 2                  # the refused ones were not sent
    for body in sent:
        assert body["capabilities"]["devices"]["create"]["reusable"] is False
        assert 60 <= body["expirySeconds"] <= DAY
    assert sent[0]["expirySeconds"] == 3600 and sent[1]["expirySeconds"] == DAY


def test_the_enrolment_client_cannot_be_asked_for_a_reusable_key(monkeypatch):
    client, sent = _enrol_client(monkeypatch)
    with pytest.raises(TypeError):
        client.create_authkey(reusable=True)
    assert not sent
