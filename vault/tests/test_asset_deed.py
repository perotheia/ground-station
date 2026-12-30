"""Who may have an asset stored in a fleet's depot without a certificate (signer.asset_deed; what is then done with the answer:
api/tests/test_asset_deeds.py). Every refusal here is one change of a deed that passes."""
from __future__ import annotations

import base64
import json
import secrets
import time

import pytest
from fastapi.testclient import TestClient

from conftest import ssh_key, ssh_sign
from gs_vault import people, signer, store
from gs_vault.app import app

NAMES = ["ivx-plugin-*", "maps-20[0-9]*"]
STORE = {"deed": "store", "about_sha256": "a" * 64, "signed": {"size": 9, "sha256": "b" * 64}, "blob": None, "older": False}


@pytest.fixture
def ask(vault, tmp_path):
    """The door's question. dev is a development fleet with a tool (builder), prod is none and has one that was written in by hand;
    rita holds release in both, ada is an operator."""
    signer.fleet_new("dev", "development")
    signer.fleet_new("prod", "production")
    keys = {n: ssh_key(tmp_path / n) for n in ("builder", "rita", "ada")}
    signer.tool_add("dev", "builder", keys["builder"][1], NAMES)
    people.add("prod", "builder", ["release"], keys["builder"][1], tool=True, names=NAMES)
    for f in ("dev", "prod"):
        signer.person_add(f, "rita", ["release"], keys["rita"][1])
        signer.person_add(f, "ada", ["operator"], keys["ada"][1])
    http = TestClient(app)

    def ask(name="builder", fleet="dev", key=None, namespace="asset-deed", at=None, drop=(), header=None, **over):
        f = {"purpose": "asset-deed", "fleet": fleet, "time": int(time.time()), "nonce": secrets.token_urlsafe(18), "name": name,
             "deed": "state", "place": "plugin/lamp/1.0.0/x86_64", "artifact": "ivx-plugin-lamp-1.0.0", "state": "trial", "units": ["car-1"], **over}
        text = json.dumps({k: v for k, v in f.items() if k not in drop})
        said = {"text": text, "signature": ssh_sign(keys[key or name][0], namespace, text.encode())}
        ask.last = header if header is not None else base64.b64encode(json.dumps(said).encode()).decode()
        return http.post("/v1/asset-deed", headers={"X-GS-Fleet": at or fleet, "X-GS-Deed": ask.last})
    ask.http = http
    return ask


def who(r) -> tuple:
    assert r.status_code == 204, r.text
    return tuple(r.headers[f"X-GS-{x}"] for x in ("Fleet", "Caller", "Role"))


def no(r, why: str) -> None:
    assert r.status_code == 403 and why in r.json()["detail"] and "X-GS-Role" not in r.headers, (r.status_code, r.text)
    assert r.headers["X-GS-Why"] and not set(r.headers["X-GS-Why"]) & set('"\\\n')          # the page puts it into JSON as it is


def test_a_build_tool_stores_and_tries_in_a_development_fleet_and_no_more(ask):
    assert who(ask()) == ("dev", "builder", "tool")
    assert who(ask(**STORE)) == ("dev", "builder", "tool")
    assert who(ask(**STORE, state="stored", units=[])) == ("dev", "builder", "tool")
    assert who(ask(place="map/atlantis/2026-12-24/any", artifact="maps-20261224-atlantis")) == ("dev", "builder", "tool")
    no(ask(fleet="prod"), "only to a development fleet")
    for state in ("released", "withdrawn", "stored", "deleted", None, ["trial"]):
        no(ask(state=state, units=[]), "a build tool may set an asset to trial")
    for state in ("released", "withdrawn"):
        no(ask(**STORE, state=state, units=[]), "a build tool may store an asset as stored or trial")
    no(ask(**{**STORE, "older": True}), "no older version")
    for artifact in ("ivx-image-1.0.0", "maps-atlantis", "ivx-plugi"):
        no(ask(artifact=artifact), "may bring only what it may sign")


def test_a_person_with_the_role_release_also_releases_and_withdraws(ask):
    for fleet in ("dev", "prod"):
        assert who(ask("rita", fleet)) == (fleet, "rita", "release")
        for state in ("released", "withdrawn"):
            assert who(ask("rita", fleet, state=state, units=[])) == (fleet, "rita", "release")
        assert who(ask("rita", fleet, **{**STORE, "older": True}, state="released", units=[])) == (fleet, "rita", "release")
    no(ask("rita", deed="delete"), "deed: store or state")
    no(ask("rita", remove=True), "deed: store or state")
    no(ask("ada"), "the role release is not listed")


def test_a_trial_names_its_units_and_nothing_else_does(ask):
    for units in ([], ["car-1"] * 65, ["*"], [""], [1], "car-1", None, {"car-1": 1}):
        no(ask(units=units), "units: for a trial")
    no(ask("rita", state="released"), "units: for a trial")


def test_a_deed_is_good_once_here_and_now_and_for_this_alone(ask):
    assert who(ask()) and (again := ask.last)
    no(ask(header=again), "")
    no(ask(at="prod"), "signed for another fleet")
    no(ask(time=int(time.time()) - 400), "not fresh")
    no(ask(key="ada"), "no key that is listed")
    no(ask(name="nobody", key="ada"), "no key that is listed")
    no(ask(namespace="release-signature"), "no key that is listed")
    no(ask(purpose="release-signature"), "another purpose")
    for header in ("", "x", "e30=", base64.b64encode(b'{"text": 1, "signature": "x"}').decode(), base64.b64encode(b"[]").decode(), "A" * 8196):
        no(ask(header=header), "X-GS-Deed")
    for more in ({"place": "../x"}, {"place": None}, {"artifact": "a/b"}, {"place": "plugin/lamp/1.0.0/x86_64/.."}):
        no(ask(**more), "place, artifact")
    no(ask(drop=("units",)), "exactly the fields")
    no(ask(**STORE, drop=("blob",)), "exactly the fields")
    no(ask(about_sha256="a" * 64), "exactly the fields")


def test_every_deed_and_every_refusal_is_in_the_log(ask):
    assert who(ask(**STORE))
    no(ask(state="released", units=[]), "")
    good, bad = [x for x in store.log_lines("dev") if x["what"] == "a deed at the depot"]
    assert good["asset"] == "plugin/lamp/1.0.0/x86_64" and good["signed_sha256"] == "b" * 64 and "tool builder" in json.dumps(good)
    assert "tool builder" in json.dumps(bad) and "not 'released'" in json.dumps(bad)
