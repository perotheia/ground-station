"""A production fleet is sent only updates signed by its own release key, or its spare (revisor's ruling (a), 26 Dec).

The update files here are written and signed by the pinned update tool (mender-artifact) with keys of the test:
each fleet's release key as the vault made it, a spare's key made here. The station reads only the head of the
file (the stand-in serves its first bytes, as the update server's storage serves a range); the signer checks it."""
from __future__ import annotations

import io
import os
import subprocess
import tarfile
import uuid
from pathlib import Path

import pytest

from conftest import FakeMender
from vaulthelp import a_vault

UNITS = {"car-p": "main", "car-q": "other", "car-d": "dev"}


class Mender(FakeMender):
    """The update server, with the files behind its artifacts."""
    def __init__(self):
        super().__init__(auth=[{"id": f"mid-{u}", "identity_data": {"device_id": u}, "status": "accepted",
                                "auth_sets": [{"id": f"set-{u}", "identity_data": {"device_id": u},
                                               "status": "accepted"}]} for u in UNITS])
        self.files: dict[str, bytes] = {}
        self.heads_read: list[tuple[str, int]] = []

    def artifact_head(self, art_id, limit=262144):
        self.heads_read.append((art_id, limit))
        return self.files[art_id][:limit]


@pytest.fixture
def world(tmp_path, monkeypatch):
    from gs_api import fleetbind, vault_client
    from gs_vault import register, signer
    v = a_vault(tmp_path, monkeypatch, fleets=("main", "other"))
    signer.fleet_new("dev", "development")
    for unit, fleet in UNITS.items():
        register.enter(fleet, unit, "enrolled", key_sha256="0" * 64, serial="1", not_after="2027-01-01T00:00:00+00:00")
    asked = []
    real = vault_client.transport

    def counting(method, path, body=None, headers=None):
        asked.append(path)
        return real(method, path, body, headers)
    monkeypatch.setattr(vault_client, "transport", counting)
    from gs_api import signedcheck
    signedcheck._KEPT.clear()
    return fleetbind.bound_mender(Mender)(), v, tmp_path, asked


def _tool(*args) -> None:
    r = subprocess.run([os.environ["GS_MENDER_ARTIFACT"], *map(str, args)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def update(at: Path, name: str, key: Path | None = None) -> bytes:
    """An update file as the update tool writes it; signed with `key` if one is given."""
    d = at / f"u-{uuid.uuid4().hex[:8]}"
    d.mkdir()
    (d / "payload.bin").write_bytes(b"the application\n" * 64)
    _tool("write", "module-image", "-T", "ivx-test", "-n", name, "-t", "emu", "-f", d / "payload.bin", "-o", d / "u.mender")
    if key is None:
        return (d / "u.mender").read_bytes()
    _tool("sign", "-k", key, d / "u.mender", "-o", d / "s.mender")
    return (d / "s.mender").read_bytes()


def release_key(vault: Path, fleet: str) -> Path:
    return vault / fleet / "release" / "release.key"


def listed(m, name: str, data: bytes) -> str:
    """The update server holds a file under this name."""
    from conftest import make_artifact
    a = make_artifact(name, signed=b"manifest.sig" in data[:4096])
    m.artifacts.append(a)
    m.files[a["id"]] = data
    return a["id"]


def roll(m, name: str, units: list[str]):
    from gs_api.signedcheck import NotSigned
    try:
        return m.create_deployment("t", name, [f"mid-{u}" for u in units])
    except NotSigned as e:
        assert e.status_code == 422
        return e.detail


def test_a_production_fleet_is_not_sent_an_unsigned_update(world):
    m, v, tmp, asked = world
    listed(m, "app-1", update(tmp, "app-1"))
    why = roll(m, "app-1", ["car-p"])
    assert "not signed (no manifest.sig)" in why and m.created_deployments == [], why
    # the same file to a development fleet: sent
    assert roll(m, "app-1", ["car-d"]) == m.created_deployments[-1]["id"]
    # with a unit of each: refused for the production one, nothing created
    why = roll(m, "app-1", ["car-d", "car-p"])
    assert "fleet main" in why and len(m.created_deployments) == 1


def test_a_production_fleet_is_not_sent_an_update_signed_by_another_fleets_key(world):
    m, v, tmp, asked = world
    listed(m, "app-2", update(tmp, "app-2", release_key(v, "other")))
    why = roll(m, "app-2", ["car-p"])
    assert "not signed by the release key of 'main'" in why and m.created_deployments == [], why
    assert roll(m, "app-2", ["car-q"]) == m.created_deployments[-1]["id"]          # control: its own fleet takes it
    # one file goes to two production fleets only if both keys hold, which one signature cannot do
    why = roll(m, "app-2", ["car-q", "car-p"])
    assert "'main'" in why and len(m.created_deployments) == 1


def test_a_production_fleet_takes_its_own_release_key_and_its_spare(world):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    m, v, tmp, asked = world
    listed(m, "app-3", update(tmp, "app-3", release_key(v, "main")))
    assert roll(m, "app-3", ["car-p"]) == m.created_deployments[-1]["id"]
    spare = ec.generate_private_key(ec.SECP256R1())
    sk = tmp / "spare.key"
    sk.write_bytes(spare.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    listed(m, "app-4", update(tmp, "app-4", sk))
    why = roll(m, "app-4", ["car-p"])
    assert "not signed by the release key of 'main' or its spare" in why, why            # no spare in the vault yet
    (v / "main" / "release" / "spare.pub").write_bytes(spare.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    assert roll(m, "app-4", ["car-p"]) == m.created_deployments[-1]["id"]
    assert len(m.created_deployments) == 2


def test_the_answer_is_kept_and_only_the_head_is_read(world):
    from gs_api.signedcheck import LIMIT
    m, v, tmp, asked = world
    aid = listed(m, "app-5", update(tmp, "app-5", release_key(v, "main")))
    roll(m, "app-5", ["car-p"])
    roll(m, "app-5", ["car-p"])
    assert len(m.created_deployments) == 2
    assert asked.count("/v1/artifact-check") == 1                    # the second time, the kept answer
    assert m.heads_read == [(aid, LIMIT), (aid, LIMIT)] and LIMIT <= 262144


def test_a_file_that_names_another_update_than_the_server_lists_is_refused(world):
    m, v, tmp, asked = world
    listed(m, "app-6", update(tmp, "app-other", release_key(v, "main")))      # signed, but its header names app-other
    why = roll(m, "app-6", ["car-p"])
    assert "names itself 'app-other'" in why and m.created_deployments == [], why


def _rebuilt(data: bytes, order=None, swap: dict | None = None) -> bytes:
    """The same update file with its members in another order, or one member's bytes replaced."""
    src = tarfile.open(fileobj=io.BytesIO(data), mode="r:")
    members = [(m, src.extractfile(m).read()) for m in src.getmembers()]
    if order:
        members = sorted(members, key=lambda x: order.index(x[0].name) if x[0].name in order else 99)
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:", format=tarfile.USTAR_FORMAT) as t:
        for m, b in members:
            b = (swap or {}).get(m.name, b)
            m.size = len(b)
            t.addfile(m, io.BytesIO(b))
    return out.getvalue()


def test_a_head_out_of_order_or_too_large_or_with_a_changed_part_is_refused(world):
    m, v, tmp, asked = world
    good = update(tmp, "app-7", release_key(v, "main"))
    listed(m, "app-7", _rebuilt(good, order=["version", "manifest", "header.tar.gz", "manifest.sig"]))
    assert "not signed (no manifest.sig)" in roll(m, "app-7", ["car-p"])
    m.artifacts.clear()
    listed(m, "app-7", _rebuilt(good, order=["manifest", "version", "manifest.sig", "header.tar.gz"]))
    assert "where 'version' belongs" in roll(m, "app-7", ["car-p"])
    m.artifacts.clear()
    listed(m, "app-7", _rebuilt(good, swap={"manifest": b"0" * 70000}))
    assert "manifest is not a file of at most 64 KiB" in roll(m, "app-7", ["car-p"])
    m.artifacts.clear()
    listed(m, "app-7", _rebuilt(good, swap={"version": b'{"format":"mender","version":3} '}))
    assert "version is not the one the manifest lists" in roll(m, "app-7", ["car-p"])
    m.artifacts.clear()
    listed(m, "app-7", b"not a tar at all" * 100)
    assert "not an update file's head" in roll(m, "app-7", ["car-p"])
    assert m.created_deployments == []
    m.artifacts.clear()
    listed(m, "app-7", good)                                                       # control: the file as signed
    assert roll(m, "app-7", ["car-p"]) == m.created_deployments[-1]["id"]


def test_a_head_the_station_cannot_read_is_refused(world, monkeypatch):
    m, v, tmp, asked = world
    listed(m, "app-8", update(tmp, "app-8", release_key(v, "main")))

    def down(*a, **k):
        raise RuntimeError("storage away")
    monkeypatch.setattr(m, "artifact_head", down)
    why = roll(m, "app-8", ["car-p"])
    assert "could not read the file's head" in why and m.created_deployments == [], why


def test_a_fleet_of_no_kind_is_under_productions_rule(world):
    """A fleet made before kinds (its state names none) takes only signed updates, as production does."""
    from gs_vault import store
    m, v, tmp, asked = world
    store.set_state("other", kind="")
    listed(m, "app-9", update(tmp, "app-9"))
    why = roll(m, "app-9", ["car-q"])
    assert "not signed (no manifest.sig)" in why and m.created_deployments == [], why
    assert roll(m, "app-9", ["car-d"]) == m.created_deployments[-1]["id"]          # control: development


def test_a_unit_whose_entry_names_no_fleet_is_refused(world, monkeypatch):
    from gs_api import fleetbind
    m, v, tmp, asked = world
    listed(m, "app-10", update(tmp, "app-10"))
    real = fleetbind.register

    def without_fleet():
        r = real()
        r["units"]["car-d"] = {**r["units"]["car-d"], "fleet": None}
        return r
    assert roll(m, "app-10", ["car-d"]) == m.created_deployments[-1]["id"]        # control: its fleet, development
    monkeypatch.setattr(fleetbind, "register", without_fleet)
    why = roll(m, "app-10", ["car-d"])
    assert "no fleet in its register entry" in why and len(m.created_deployments) == 1, why
