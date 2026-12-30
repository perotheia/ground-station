"""/api/asset-deed/*: a build tool, or a person with the role release, brings an asset by a deed signed with their listed key. The door
is played here as web/fleet-server.conf.in has it (the signer first, then the API with its answer); the real one: test_web_door.py."""
from __future__ import annotations

import hashlib
import json

import pytest

from assethelp import SOURCE, map_files, plugin, plugin_words
from test_assets import KEY, LAMP, world  # noqa: F401
from vaulthelp import deed, list_person, ssh_key


@pytest.fixture
def desk(world, tmp_path):  # noqa: F811
    from fastapi.testclient import TestClient
    from gs_vault import register, signer
    from gs_vault.app import app
    for unit in ("car-d", "car-e", "car-x"):
        register.enter("dev", unit, "enrolled", key_sha256="0" * 64, serial="1", not_after="2027-01-01T00:00:00+00:00")
    register.revoke("dev", "car-x")
    world.keys = {n: ssh_key(tmp_path / f"ssh-{n}") for n in ("builder", "rita")}
    signer.tool_add("dev", "builder", world.keys["builder"][1], ["ivx-plugin-*", "maps-20[0-9]*"])
    list_person("dev", "rita", world.keys["rita"][1], roles=("release",))
    signer_ = TestClient(app)

    def door(what: str, header: str, fleet: str = "dev", **request):
        r = signer_.post("/v1/asset-deed", headers={"X-GS-Fleet": fleet, "X-GS-Deed": header})
        if r.status_code != 204:
            return r
        return world.http.post(f"/api/asset-deed/{what}", **request, headers={
            **KEY, "X-GS-Door": "page", "X-GS-Deed": header, **{h: r.headers[h] for h in ("X-GS-Fleet", "X-GS-Caller", "X-GS-Role")}})
    world.door = door

    def bring(signed, said: dict, blob: bytes | None = None, who: str = "builder", to: str = "trial", units=("car-d",), sent=None, **over):
        about, data = json.dumps(said), signed.read_bytes()
        count = lambda b: {"size": len(b), "sha256": hashlib.sha256(b).hexdigest()}  # noqa: E731
        artifact = f"ivx-plugin-{said['name']}-{said['version']}" if said["kind"] == "plugin" else f"maps-{said['version'].replace('-', '')}-{said['name']}"
        header = deed(world.keys[who][0], "dev", who, "store", **{
            "place": "/".join(said[k] for k in ("kind", "name", "version", "machine")), "artifact": artifact, "state": to, "units": list(units),
            "about_sha256": hashlib.sha256(about.encode()).hexdigest(), "signed": count(data), "blob": count(blob) if blob else None,
            "older": said.get("older", False), **over})
        form = {"about": about, "signed": data, **({"blob": blob} if blob else {}), **(sent or {})}
        return door("store", header, data={"about": form.pop("about")}, files={k: (k, v) for k, v in form.items()})
    world.bring = bring
    world.set = lambda to, units=(), who="builder", **over: door("state", deed(world.keys[who][0], "dev", who, state=to, units=list(units), **over))
    return world


def test_a_build_tool_brings_a_plugin_and_a_map_on_trial(desk):
    r = desk.bring(plugin(desk.tmp, key=desk.key("dev")), plugin_words())
    assert r.status_code == 201 and (r.json()["state"], r.json()["units"], r.json()["fleet"]) == ("trial", ["car-d"], "dev"), r.text
    a = desk.store.json(f"dev/{LAMP}/asset.json")
    assert a == r.json() and a["source"] == SOURCE and [h["by"] for h in a["history"]] == [{"name": "builder", "role": "tool"}] * 2
    signed, blob, said = map_files(desk.tmp, key=desk.key("dev"))
    assert desk.bring(signed, said | {"source": SOURCE}, blob, to="stored", units=()).json()["state"] == "stored"
    # the build is run again: the same update, though signed another time, is there already and nothing is written
    before, n = dict(desk.store.objects), len(desk.store.asked)
    r = desk.bring(_again(desk), plugin_words())
    assert r.status_code == 200 and desk.store.objects == before and not [x for x in desk.store.asked[n:] if x[0] == "PUT"], r.text


def _again(desk):
    """The stored plugin's update, signed once more."""
    from assethelp import tool
    first = desk.tmp / "first.mender"
    first.write_bytes(next(v for k, v in desk.store.objects.items() if k.startswith(f"theia-depot/dev/{LAMP}/") and k.endswith(".mender")))
    out = desk.tmp / "again.mender"
    tool("sign", "-f", "-k", desk.key("dev"), first, "-o", out)
    assert out.read_bytes() != first.read_bytes()
    return out


def test_what_comes_is_what_was_signed_for(desk):
    f, other = plugin(desk.tmp, key=desk.key("dev")), plugin(desk.tmp, payload=b"another\n", key=desk.key("dev"))
    words = plugin_words()
    for sent, why in (({"signed": other.read_bytes()}, "signed"), ({"about": json.dumps(plugin_words(title="Lamp!"))}, "about_sha256"),
                      ({"blob": b"x"}, "blob")):
        r = desk.bring(f, words, sent=sent)
        assert r.status_code == 422 and "not what was signed for" in r.text and why in r.text, r.text
    r = desk.bring(f, words, sent={"signed": bytes(1 << 20)})
    assert r.status_code == 413 and "larger than what was signed for" in r.text
    # signed under the name of another of its own: the place, the name of the file and the words must be one
    r = desk.bring(f, words, place="plugin/torch/1.0.0/x86_64", artifact="ivx-plugin-torch-1.0.0")
    assert r.status_code == 422 and "not what was signed for" in r.text, r.text
    r = desk.bring(f, words, place="map/lamp/2026-12-24/any")
    assert r.status_code == 422 and "another name" in r.text, r.text
    r = desk.bring(f, words | {"older": True}, older=False)
    assert r.status_code == 422, r.text
    assert desk.store.objects == {}
    assert desk.bring(f, words).status_code == 201


def test_the_units_are_the_fleets_own_and_looked_at_before_anything_is_stored(desk):
    f = plugin(desk.tmp, key=desk.key("dev"))
    for unit in ("car-1", "car-x", "nobody"):
        r = desk.bring(f, plugin_words(), units=["car-d", unit])
        assert r.status_code == 422 and f"no active unit of the fleet dev: {unit}" in r.text, r.text
    assert desk.store.objects == {}


def test_the_rules_of_the_depot_hold_for_a_deed_too(desk):
    r = desk.bring(plugin(desk.tmp, key=desk.key("main")), plugin_words())
    assert r.status_code in (403, 422) and desk.store.objects == {}, r.text                 # another fleet's release key
    assert desk.bring(plugin(desk.tmp, version="1.1.0", key=desk.key("dev")), plugin_words(version="1.1.0")).status_code == 201
    r = desk.bring(plugin(desk.tmp, key=desk.key("dev")), plugin_words())
    assert r.status_code == 409 and "not above it" in r.text, r.text
    signed, blob, said = map_files(desk.tmp, key=desk.key("dev"))                           # a map has no need of a source, a deed has
    r = desk.bring(signed, said, blob)
    assert r.status_code == 422 and "from which commit" in r.text, r.text


def test_what_a_person_decided_a_tool_does_not_change(desk):
    assert desk.bring(plugin(desk.tmp, key=desk.key("dev")), plugin_words(), to="stored", units=()).status_code == 201
    r = desk.set("trial", ["car-e"])
    assert r.status_code == 200 and r.json()["units"] == ["car-e"], r.text
    for to in ("released", "withdrawn"):
        assert desk.set(to).status_code == 403                                               # the signer's no
        r = desk.set(to, who="rita")
        assert r.status_code == 200 and r.json()["history"][-1]["by"] == {"name": "rita", "role": "release"}, r.text
        r = desk.set("trial", ["car-d"])
        assert r.status_code == 409 and "a person decided that" in r.text, r.text
    assert desk.set("trial", ["car-1"], who="rita").status_code == 422


def test_a_deed_for_one_call_does_not_open_the_other_and_the_hosts_key_is_no_deed(desk):
    assert desk.bring(plugin(desk.tmp, key=desk.key("dev")), plugin_words(), to="stored", units=()).status_code == 201
    header = deed(desk.keys["builder"][0], "dev", "builder")
    assert desk.door("store", header, data={"about": "x"}, files={"signed": b"x"}).status_code == 422
    assert desk.http.post("/api/asset-deed/state", headers={**KEY, "X-GS-Deed": header}).status_code == 422
    header = deed(desk.keys["builder"][0], "dev", "builder", "store", about_sha256="a" * 64, signed={"size": 1, "sha256": "b" * 64}, blob=None, older=False)
    assert desk.door("state", header).status_code == 422
    header = deed(desk.keys["builder"][0], "dev", "builder")
    # by the page, but another's deed than the one the signer answered for
    r = desk.http.post("/api/asset-deed/state", headers={**KEY, "X-GS-Door": "page", "X-GS-Fleet": "dev", "X-GS-Caller": "rita", "X-GS-Role": "release",
                                                         "X-GS-Deed": header})
    assert r.status_code == 422 and "something else" in r.text
    assert desk.store.json(f"dev/{LAMP}/asset.json")["state"] == "stored"
