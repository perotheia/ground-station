"""`vaultctl spare-sign`: the day the spare release key is needed, the fleet owner signs an update with it at
the host, the spare's disk mounted for the one run. No person's signature: holding the disk is the proof. The
command is run here as it is run at the host: a process of its own, the update on stdin, the result on stdout.
(The spare vault of these tests is a folder beside the vault, so it is made with --emulated.)"""
from __future__ import annotations

import hashlib
import io
import os
import subprocess
import sys
import tarfile

import pytest

from test_release_tool import NAME, _parts, _tar, _verifies, an_update, ma  # noqa: F401  (ma: a fixture)
from vaulthelp import REPO, a_vault


@pytest.fixture
def host(tmp_path, monkeypatch):
    a_vault(tmp_path, monkeypatch, fleets=("main", "second"))
    spare = tmp_path / "security-vault-spare"
    spare.mkdir(mode=0o700)
    env = {"PATH": os.environ["PATH"], "GS_VAULT_DIR": str(tmp_path / "security-vault"), "GS_VAULT_SPARE_DIR": str(spare),
           "PYTHONPATH": str(REPO / "vault"), "GS_MENDER_ARTIFACT": os.environ["GS_MENDER_ARTIFACT"]}

    def ctl(*args: str, stdin: bytes = b"") -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "gs_vault.vaultctl", *args], input=stdin, env=env, capture_output=True,
                              timeout=120)
    assert ctl("spare-make", "main", "--emulated").returncode == 0
    ctl.vault, ctl.spare, ctl.tmp = tmp_path / "security-vault", spare, tmp_path
    return ctl


def _log(fleet: str = "main") -> list[dict]:
    from gs_vault import store
    return [r for r in store.log_lines(fleet) if r["what"] == "a release signature by the spare key"]


def test_the_spare_signs_an_update_and_the_vaults_log_says_so(host):
    src = host.tmp / "app.mender"
    manifest = an_update(src)
    r = host("spare-sign", "main", stdin=src.read_bytes())
    assert r.returncode == 0, r.stderr
    signed = host.tmp / "signed.mender"
    signed.write_bytes(r.stdout)
    after = _parts(signed)
    assert [n for n, _ in after] == ["version", "manifest", "manifest.sig", "header.tar.gz", "data/0000.tar.gz"]
    assert [p for p in after if p[0] != "manifest.sig"] == _parts(src)            # nothing else of the file changed
    sig = dict(after)["manifest.sig"]
    assert _verifies((host.vault / "main/release/spare.pub").read_bytes(), manifest, sig)
    assert not _verifies((host.vault / "main/release/release.pub").read_bytes(), manifest, sig)   # not the working key
    row = _log()[-1]
    assert (row["for"], row["result"], row["artifact"], row["spare"]) == ("at the host", "given", NAME, True)
    assert row["manifest_sha256"] == hashlib.sha256(manifest).hexdigest() and len(row["key_sha256"]) == 64
    assert b"PRIVATE" not in r.stdout + r.stderr and b"SPARE release key" in r.stderr


def test_the_spare_signs_nothing_but_a_whole_unsigned_update_of_its_own_fleet(host):
    src = host.tmp / "app.mender"
    an_update(src)
    good = src.read_bytes()
    parts = _parts(src)
    changed = _tar([(n, _tar([(f"{NAME}.tar.gz", b"something else\n"), ("version.txt", NAME.encode() + b"\n")], gz=True)
                     if n == "data/0000.tar.gz" else d) for n, d in parts])
    signed = host("spare-sign", "main", stdin=good).stdout
    odd = _tar([(n, b"0" * 64 + b"  version\n" if n == "manifest" else d) for n, d in parts])     # a manifest of one line
    twice = _tar([(n, d + d.splitlines(keepends=True)[-1] if n == "manifest" else d) for n, d in parts])   # a line twice
    for what, data, fleet, why in [("a changed payload", changed, "main", "is not what the manifest says"),
                                   ("signed already", signed, "main", "signed already"),
                                   ("no update", b"just some bytes to sign", "main", "not an update file"),
                                   ("nothing", b"", "main", "not an update file"),
                                   ("a manifest that is none", odd, "main", "is not what the manifest says"),
                                   ("a manifest with a part twice", twice, "main", "manifest"),
                                   ("a fleet without a spare", good, "second", "has no spare release key"),
                                   ("no such fleet", good, "third", "no fleet")]:
        r = host("spare-sign", fleet, stdin=data)
        assert r.returncode != 0 and r.stdout == b"" and why.encode() in r.stderr, (what, r.stderr)
    assert [r["result"] for r in _log()] == ["given"] + ["refused"] * 6
    assert [r["result"] for r in _log("second")] == ["refused"]
    # the wrong disk: no key for the fleet there; and a disk with another key under the fleet's name
    (host.spare / "main").rename(host.tmp / "put-away")
    r = host("spare-sign", "main", stdin=good)
    assert r.returncode != 0 and r.stdout == b"" and b"is the right disk mounted" in r.stderr
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    (host.spare / "main").mkdir(mode=0o700)
    (host.spare / "main" / "release-spare.key").write_bytes(ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    r = host("spare-sign", "main", stdin=good)
    assert r.returncode != 0 and r.stdout == b"" and b"is not the spare of the fleet" in r.stderr
    assert len([r for r in _log() if r["result"] == "given"]) == 1


def test_the_running_signer_has_no_way_to_the_spare(host):
    """No route of the signer signs with the spare: its routes are the ones before this branch, and with the
    spare's disk away a release is still signed, by the working key (vault/tests/test_spare.py)."""
    from gs_vault.app import app
    routes = sorted(r.path for r in app.routes if r.path.startswith("/v1/"))
    assert not [p for p in routes if "spare" in p], routes
    text = (REPO / "vault" / "gs_vault" / "app.py").read_text() + (REPO / "vault" / "gs_vault" / "signer.py").read_text()
    assert "spare.sign" not in text and "import spare" not in text and "update_file" not in text


def test_the_update_tool_accepts_an_update_signed_by_the_spare_alone(host, ma):  # noqa: F811
    w = ma.w
    r = host("spare-sign", "main", stdin=(w / "unsigned.mender").read_bytes())
    assert r.returncode == 0, r.stderr
    (w / "by-the-spare.mender").write_bytes(r.stdout)
    (w / "spare.pub").write_bytes((host.vault / "main/release/spare.pub").read_bytes())
    (w / "working.pub").write_bytes((host.vault / "main/release/release.pub").read_bytes())
    assert ma("validate", "--key", "/w/spare.pub", "/w/by-the-spare.mender").returncode == 0
    assert ma("validate", "--key", "/w/working.pub", "/w/by-the-spare.mender").returncode != 0
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as t:
        assert t.getnames()[:3] == ["version", "manifest", "manifest.sig"]
