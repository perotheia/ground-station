"""/api/assets: a fleet's plugins and maps in the depot (theia-depot's docs/depot.md), with the signer's own application behind the API
and files signed by the pinned update tool. What a car is then offered: theia-depot's tests."""
from __future__ import annotations

import dataclasses
import io
import json
import os
import tarfile
from pathlib import Path

import pytest

from assethelp import Store, map_files, plugin, plugin_words, release_key, update
from vaulthelp import REPO, a_vault

KEY = {"X-GS-Key": "test-key"}


def by_page(fleet: str = "main", name: str = "alice", role: str = "operator") -> dict:
    return {**KEY, "X-GS-Door": "page", "X-GS-Fleet": fleet, "X-GS-Caller": name, "X-GS-Role": role}


@pytest.fixture
def world(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from gs_api import settings as conf
    from gs_api.app import create_app
    from gs_api.routers import assets
    from gs_vault import register, signer
    v = a_vault(tmp_path, monkeypatch, fleets=("main", "other"))
    signer.fleet_new("dev", "development")
    for unit, fleet in {"car-1": "main", "car-2": "main", "car-gone": "main", "car-o": "other"}.items():
        register.enter(fleet, unit, "enrolled", key_sha256="0" * 64, serial="1", not_after="2027-01-01T00:00:00+00:00")
    register.revoke("main", "car-gone")
    s = Store()
    monkeypatch.setattr(assets, "settings", lambda: dataclasses.replace(
        conf.settings(), s3_endpoint=s.url, s3_access_key="k", s3_secret_key="s"))
    w = type("World", (), {})()
    w.http, w.store, w.vault, w.tmp = TestClient(create_app()), s, v, tmp_path
    w.key = lambda fleet="main": release_key(v, fleet)
    yield w
    s.shutdown()


def put(w, said: dict | str, signed, blob: bytes | None = None, headers: dict | None = None, **more):
    files = {"signed": ("../../etc/passwd", signed if isinstance(signed, bytes) else signed.read_bytes())}
    if blob is not None:
        files["blob"] = ("..", blob)
    return w.http.post("/api/assets", data={"about": said if isinstance(said, str) else json.dumps(said)}, files=files,
                       headers=headers or KEY)


def state(w, where: str, to: str, headers: dict | None = None, **more):
    return w.http.post(f"/api/assets/{where}/state", json={"state": to, **more}, headers=headers or KEY)


LAMP = "plugin/lamp/1.0.0/x86_64"


def test_a_plugin_is_stored_with_the_stations_own_count_and_offered_to_nobody(world):
    import hashlib
    f = plugin(world.tmp, key=world.key())
    r = put(world, plugin_words(), f, headers=by_page())
    assert r.status_code == 201, r.text
    a = r.json()
    assert (a["fleet"], a["state"], a["units"], a["remove"], a["blob"]) == ("main", "stored", [], False, None)
    data = f.read_bytes()
    assert a["signed"]["file"] == "ivx-plugin-lamp-1.0.0.x86_64.mender" and a["signed"]["artifact"] == "ivx-plugin-lamp-1.0.0"
    assert (a["signed"]["size"], a["signed"]["sha256"]) == (len(data), hashlib.sha256(data).hexdigest())
    assert a["by"] == {"name": "alice", "role": "operator"} and [h["state"] for h in a["history"]] == ["stored"]
    assert a["source"]["commit"] == "c" * 40
    assert sorted(world.store.objects) == [f"theia-depot/main/{LAMP}/{n}" for n in ("asset.json", a["signed"]["file"])]
    assert world.store.objects[f"theia-depot/main/{LAMP}/{a['signed']['file']}"] == data
    assert world.store.json(f"main/{LAMP}/asset.json") == a
    # asset.json is what makes it an asset: it is written last
    assert [k.rsplit("/", 1)[1] for m, k in world.store.asked if m == "PUT"][-1] == "asset.json"
    assert world.http.get("/api/assets?kind=plugin", headers=KEY).json() == {"fleet": "main", "assets": [a]}


def test_a_map_and_a_search_are_a_small_signed_file_and_the_package_that_it_names(world):
    for search in (False, True):
        signed, blob, said = map_files(world.tmp, key=world.key(), search=search)
        r = put(world, said, signed, blob)
        assert r.status_code == 201, r.text
        a = r.json()
        assert a["blob"]["file"] == f"{said['name']}-2026-12-24.ivxmap" and a["blob"]["size"] == len(blob)
        assert a["by"] == {"name": "", "role": "host"} and a["source"] is None
        assert world.store.objects[f"theia-depot/main/map/{said['name']}/2026-12-24/any/{a['blob']['file']}"] == blob
    rows = world.http.get("/api/assets", headers=KEY).json()["assets"]
    assert [x["name"] for x in rows] == ["atlantis", "atlantis-search"]


def test_the_package_of_a_map_is_the_one_that_the_signed_file_names(world):
    signed, blob, said = map_files(world.tmp, key=world.key())
    assert "did not come with it" in put(world, said, signed).json()["detail"]
    r = put(world, said, signed, blob[:-1] + b"X")
    assert r.status_code == 422 and "is not the atlantis-2026-12-24.ivxmap" in r.json()["detail"]
    r = put(world, {**said, "about": {**said["about"], "name": "Elsewhere"}}, signed, blob)
    assert r.status_code == 422 and "not what the signed file says" in r.json()["detail"]
    r = put(world, plugin_words(), plugin(world.tmp, key=world.key()), b"one more")
    assert r.status_code == 422 and "no blob belongs to it" in r.json()["detail"]
    assert world.store.objects == {}


@pytest.mark.parametrize("fleet", ["main", "dev"])
def test_what_the_fleets_release_key_did_not_sign_is_not_stored_in_a_development_fleet_either(world, fleet):
    host = {**KEY, "X-GS-Fleet": fleet}
    r = put(world, plugin_words(), plugin(world.tmp), headers=host)
    assert r.status_code == 422 and "not signed" in r.json()["detail"]
    r = put(world, plugin_words(), plugin(world.tmp, key=world.key("other")), headers=host)
    assert r.status_code == 422 and f"not signed by the release key of '{fleet}'" in r.json()["detail"]
    assert world.store.objects == {}
    assert put(world, plugin_words(), plugin(world.tmp, key=world.key(fleet)), headers=host).status_code == 201       # control


def test_the_spare_key_signs_too(world):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    k = ec.generate_private_key(ec.SECP256R1())
    (world.tmp / "spare.key").write_bytes(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                          serialization.NoEncryption()))
    f = plugin(world.tmp, key=world.tmp / "spare.key")
    assert put(world, plugin_words(), f).status_code == 422
    (world.vault / "main" / "release" / "spare.pub").write_bytes(k.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    assert put(world, plugin_words(), f).status_code == 201


def _with(f, swap: dict | None = None, add: tuple[str, bytes] | None = None) -> bytes:
    out = io.BytesIO()
    with tarfile.open(f) as old, tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as new:
        for m in old.getmembers():
            data = (swap or {}).get(m.name, old.extractfile(m).read())
            m.size = len(data)
            new.addfile(m, io.BytesIO(data))
        if add:
            m = tarfile.TarInfo(add[0])
            m.size = len(add[1])
            new.addfile(m, io.BytesIO(add[1]))
    return out.getvalue()


def test_a_signed_head_with_another_payload_or_one_part_more_is_refused(world):
    f = plugin(world.tmp, key=world.key())
    other = plugin(world.tmp, payload=b"something else\n")
    with tarfile.open(other) as t:
        data = t.extractfile("data/0000.tar.gz").read()
    r = put(world, plugin_words(), _with(f, {"data/0000.tar.gz": data}))
    assert r.status_code == 422 and "not what its manifest says" in r.json()["detail"], r.text
    r = put(world, plugin_words(), _with(f, {"data/0000.tar.gz": data[:-40]}))
    assert r.status_code == 422, r.text
    r = put(world, plugin_words(), _with(f, add=("header-augment.tar.gz", b"unsigned words")))
    assert r.status_code == 422 and "other parts" in r.json()["detail"], r.text
    assert put(world, plugin_words(), b"no tar").status_code == 422 and world.store.objects == {}
    assert put(world, plugin_words(), _with(f)).status_code == 201       # control: the same file, packed anew


@pytest.mark.parametrize("said, file, why", [
    (dict(name="torch"), {}, "'ivx-plugin-torch-1.0.0'"),
    (dict(version="1.0.1"), {}, "'ivx-plugin-lamp-1.0.1'"),
    (dict(machine="aarch64"), {}, "machine: the signed file says 'x86_64'"),
    ({}, dict(bundle="plugin torch 1.0.0\n"), "begins with 'plugin torch 1.0.0'"),
    (dict(interface="f" * 16), {}, "interface: the signed file says"),
    (dict(qt="6.13.0"), {}, "qt: the signed file says"),
    (dict(interface=None, qt=None), {}, "says its interface"),
])
def test_what_is_said_of_it_is_what_the_signed_file_says(world, said, file, why):
    r = put(world, plugin_words(**said), plugin(world.tmp, key=world.key(), **file))
    assert r.status_code == 422 and why in r.json()["detail"], r.text
    assert world.store.objects == {}


@pytest.mark.parametrize("about, why", [
    (dict(removable="yes"), "removable is not"), (dict(category="Upper Case"), "category is not"), (dict(description=""), "description is not"),
    (dict(description=None), "has no description"), (dict(title="two\nlines"), "title is not"), (dict(avatar="UklG"), "avatar is not"),
    (dict(price=3), "'price' is not known"), (dict(needs="ivx-view/2"), "needs is not"), (dict(keys=[]), "keys is not"),
])
def test_the_words_about_a_plugin_are_the_listings_fields(world, about, why):
    r = put(world, plugin_words(**about), plugin(world.tmp, key=world.key()))
    assert r.status_code == 422 and why in r.json()["detail"], r.text


def test_a_person_who_is_files_alone_is_for_any_machine(world):
    f = plugin(world.tmp, "persona-nobody", machine="any", key=world.key())
    assert put(world, plugin_words("persona-nobody", machine="any", interface="0" * 16), f).status_code == 422
    r = put(world, plugin_words("persona-nobody", machine="any"), f)
    assert r.status_code == 201 and r.json()["signed"]["file"] == "ivx-plugin-persona-nobody-1.0.0.any.mender", r.text


@pytest.mark.parametrize("change", [
    dict(kind="firmware"), dict(kind="../plugin"), dict(kind=7), dict(name="../other"), dict(name="lamp/x"), dict(name=".."), dict(name=""),
    dict(name="lamp\n"), dict(name="Lamp"), dict(version=".."), dict(version="1.0"), dict(version="1.0.0/../2.0.0"), dict(version="1.0.0\n"),
    dict(version=1), dict(machine="../x86_64"), dict(machine="armv7"), dict(machine=None), dict(fleet="other"), dict(state="released"),
    dict(source=None), dict(source={"repository": "r"}), dict(source={"repository": "r", "commit": "main"}),
    dict(source={"repository": "../r", "commit": "c" * 40}), dict(older="yes")])
def test_words_that_are_no_place_are_refused_before_anything_is_asked(world, change):
    r = put(world, {**plugin_words(), **change}, plugin(world.tmp, key=world.key()))
    assert r.status_code == 422, r.text
    assert world.store.asked == []


@pytest.mark.parametrize("where", ["plugin/lamp/1.0.0/..", "plugin/..%2f..%2fother/1.0.0/x86_64", "plugin/lamp/%2e%2e/x86_64", "x/lamp/1.0.0/any",
                                   "plugin/lamp/1.0.0/x86_64%2f..", "plugin/%2e%2e/1.0.0/x86_64"])
def test_path_tricks_reach_no_key(world, where):
    from urllib.parse import unquote
    assert put(world, plugin_words(), plugin(world.tmp, key=world.key())).status_code == 201
    before = dict(world.store.objects)
    for r in (state(world, where, "withdrawn"), world.http.delete(f"/api/assets/{where}", headers=KEY)):
        assert r.status_code in (404, 405, 422), (where, r.status_code)
    assert world.store.objects == before and unquote(where) != LAMP


@pytest.mark.parametrize("where", ["plugin/LAMP/1.0.0/x86_64", "plugin/lamp/1.0/x86_64", "plugin/lamp/1.0.0/armv7", "firmware/lamp/1.0.0/x86_64"])
def test_what_cannot_be_a_name_is_not_asked_of_the_store(world, where):
    for r in (state(world, where, "withdrawn"), world.http.delete(f"/api/assets/{where}", headers=KEY)):
        assert r.status_code == 422, r.text
    assert world.store.asked == []


def test_a_file_of_another_update_type_is_no_plugin_though_it_is_signed_and_so_named(world):
    f = update(world.tmp, "ivx-plugin-lamp-1.0.0", "ivx-maps", {"bundle": b"plugin lamp 1.0.0\n"}, {
        "machine": "x86_64", "qt": "6.12.0", "interface": "0123456789abcdef"}, world.key())
    r = put(world, plugin_words(), f)
    assert r.status_code == 422 and "of the type 'ivx-maps'" in r.json()["detail"], r.text


def test_what_is_stored_does_not_change_and_the_same_bytes_are_fine(world):
    f = plugin(world.tmp, key=world.key())
    first = put(world, plugin_words(), f)
    state(world, LAMP, "released")
    again = put(world, plugin_words(), f, headers=by_page(name="bob"))
    assert (first.status_code, again.status_code) == (201, 200) and again.json()["state"] == "released"
    assert again.json()["by"] == first.json()["by"]
    before = dict(world.store.objects)
    r = put(world, plugin_words(), plugin(world.tmp, key=world.key(), payload=b"another\n"))
    assert r.status_code == 409 and "with other bytes" in r.json()["detail"]
    r = put(world, plugin_words(description="another lamp"), f)
    assert r.status_code == 409 and "other words" in r.json()["detail"]
    assert world.store.objects == before


def test_a_version_not_above_the_highest_goes_in_only_when_that_is_meant(world):
    make = lambda v, **k: plugin(world.tmp, version=v, key=world.key(), **k)  # noqa: E731
    assert put(world, plugin_words(version="1.10.0"), make("1.10.0")).status_code == 201
    old = make("1.9.0")
    r = put(world, plugin_words(version="1.9.0"), old)
    assert r.status_code == 409 and "lamp 1.10.0 is stored" in r.json()["detail"], r.text      # numbers, not letters
    r = put(world, {**plugin_words(version="1.9.0"), "older": True}, old)
    assert r.status_code == 201 and r.json()["history"][0]["older"] is True
    assert put(world, plugin_words(version="1.9.0"), old).status_code == 200                    # it is there: nothing new
    # another machine, another name and another fleet have a line of their own
    assert put(world, plugin_words(version="1.0.0", machine="aarch64"), make("1.0.0", machine="aarch64")).status_code == 201
    r = put(world, plugin_words(), plugin(world.tmp, key=world.key("other")), headers=by_page("other", "olga"))
    assert r.status_code == 201 and "older" not in r.json()["history"][0]
    assert put(world, plugin_words(version="1.11.0"), make("1.11.0")).status_code == 201


def test_the_states_and_who_set_them(world):
    put(world, plugin_words(), plugin(world.tmp, key=world.key()))
    r = state(world, LAMP, "trial", units=["car-2", "car-1", "car-1"], headers=by_page())
    assert r.status_code == 200 and r.json()["units"] == ["car-1", "car-2"]
    r = state(world, LAMP, "released", headers=by_page(name="bob"))
    assert r.json()["units"] == [] and r.json()["state"] == "released"
    r = state(world, LAMP, "withdrawn", remove=True)
    assert r.json()["remove"] is True
    assert [(h["state"], h["by"]["name"], h["by"]["role"], h.get("remove")) for h in r.json()["history"]] == [
        ("stored", "", "host", None), ("trial", "alice", "operator", None), ("released", "bob", "operator", None), ("withdrawn", "", "host", True)]
    assert state(world, LAMP, "released").json()["remove"] is False             # taken back
    for bad in (dict(to="stored"), dict(to="gone"), dict(to="trial"), dict(to="trial", units=[]), dict(to="released", units=["car-1"]),
                dict(to="released", remove=True), dict(to="withdrawn", why="x")):
        assert state(world, LAMP, **bad).status_code == 422, bad
    for unit in ("car-o", "car-gone", "nobody", "*"):                           # another fleet's, a revoked one, none at all
        r = state(world, LAMP, "trial", units=["car-1", unit])
        assert r.status_code == 422 and f"no active unit of the fleet main: {unit}" in r.json()["detail"]
    assert state(world, "plugin/lamp/9.0.0/x86_64", "released").status_code == 404


def test_a_part_of_the_car_is_never_taken_out(world):
    put(world, plugin_words(removable=False), plugin(world.tmp, key=world.key()))
    r = state(world, LAMP, "withdrawn", remove=True)
    assert r.status_code == 422 and "taken out of no car" in r.json()["detail"]
    assert state(world, LAMP, "withdrawn").status_code == 200


def test_only_what_is_not_offered_is_deleted(world):
    put(world, plugin_words(), plugin(world.tmp, key=world.key()))
    state(world, LAMP, "trial", units=["car-1"])
    r = world.http.delete(f"/api/assets/{LAMP}", headers=KEY)
    assert r.status_code == 409 and "withdraw it first" in r.json()["detail"]
    state(world, LAMP, "withdrawn")
    world.store.asked.clear()
    assert world.http.delete(f"/api/assets/{LAMP}", headers=KEY).status_code == 200
    assert world.store.objects == {}
    assert [k.rsplit("/", 1)[1] for m, k in world.store.asked if m == "DELETE"][0] == "asset.json"      # then nothing half is offered


def test_a_person_reaches_their_own_fleets_assets_and_no_others(world):
    put(world, plugin_words(), plugin(world.tmp, key=world.key()))
    theirs = by_page("other", "olga")
    assert world.http.get("/api/assets", headers=theirs).json() == {"fleet": "other", "assets": []}
    before = dict(world.store.objects)
    assert state(world, LAMP, "released", headers=theirs).status_code == 404
    assert world.http.delete(f"/api/assets/{LAMP}", headers=theirs).status_code == 404
    # main's own file, brought by a person of the other fleet: it is signed for main, not for them
    assert put(world, plugin_words(), plugin(world.tmp, key=world.key()), headers=theirs).status_code == 422
    assert world.store.objects == before
    # the same build in two fleets is two assets
    assert put(world, plugin_words(), plugin(world.tmp, key=world.key("other")), headers=theirs).status_code == 201
    state(world, LAMP, "released", headers=theirs)
    assert world.store.json(f"main/{LAMP}/asset.json")["state"] == "stored"
    assert world.http.get("/api/assets", headers={**KEY, "X-GS-Fleet": "nowhere"}).status_code == 404


def test_neither_a_station_nor_anybody_without_the_key_gets_in(world):
    f = plugin(world.tmp, key=world.key())
    assert put(world, plugin_words(), f, headers=by_page(role="station", name="station-01")).status_code == 403
    assert world.http.get("/api/assets", headers={"X-GS-Fleet": "main"}).status_code == 401
    assert put(world, plugin_words(), f, headers={"X-GS-Key": "wrong"}).status_code == 401


def test_the_store_or_the_signer_away_is_said_and_nothing_is_left(world, monkeypatch):
    from fastapi import HTTPException
    from gs_api import vault_client
    f = plugin(world.tmp, key=world.key())
    world.store.away = True
    r = put(world, plugin_words(), f)
    assert r.status_code == 503 and "store does not answer" in r.json()["detail"]
    assert world.http.get("/api/assets", headers=KEY).status_code == 503
    world.store.away = False
    real = vault_client.transport

    def half(method, path, *a):                 # the register answers, the check does not
        if "artifact-check" in path:
            raise HTTPException(status_code=503, detail=vault_client.DOWN)
        return real(method, path, *a)
    monkeypatch.setattr(vault_client, "transport", half)
    r = put(world, plugin_words(), f)
    assert r.status_code == 503 and "signer" in r.json()["detail"]
    monkeypatch.setattr(vault_client, "transport", lambda *a: half("GET", "artifact-check"))
    assert world.http.get("/api/assets", headers=KEY).status_code == 503
    assert world.store.objects == {}


def test_the_size_is_looked_at_before_the_body(world, monkeypatch):
    from gs_api.routers import assets
    f = plugin(world.tmp, key=world.key())
    monkeypatch.setattr(assets, "MAX_BODY", 1000)
    assert put(world, plugin_words(), f).status_code == 413
    monkeypatch.undo()
    r = world.http.post("/api/assets", content=iter([b"x"]), headers={**KEY, "Content-Type": "multipart/form-data; boundary=b"})
    assert r.status_code == 411


def test_a_full_disk_and_a_form_that_is_none(world, monkeypatch):
    from gs_api.routers import assets
    f = plugin(world.tmp, key=world.key())
    assert put(world, "no json", f).status_code == 422 and put(world, "[]", f).status_code == 422
    r = world.http.post("/api/assets", data={"about": "{}", "signed": "words"}, files={"x": b"y"}, headers=KEY)
    assert r.status_code in (400, 422)
    assert put(world, json.dumps(plugin_words()) + " " * 70000, f).status_code in (400, 413)
    monkeypatch.setattr(assets.shutil, "disk_usage", lambda _p: type("D", (), {"free": assets.SPARE})())
    r = put(world, plugin_words(), f)
    assert r.status_code == 507 and world.store.objects == {}


def test_the_form_of_an_asset_is_the_depots_own_to_the_byte():
    """api/gs_api/assetform.py is theia-depot's gs_depot/form.py: what this API writes, gs-depot reads."""
    here = REPO / "api" / "gs_api" / "assetform.py"
    there = Path(os.environ.get("DEPOT_DIR") or REPO.parent / "theia-depot") / "gs_depot" / "form.py"
    if not there.is_file():
        pytest.skip(f"NOT RUN: {there} is not here (a checkout of theia-depot, DEPOT_DIR)")
    assert here.read_bytes() == there.read_bytes(), f"copy {there} to {here}: it is changed there, and never here"
