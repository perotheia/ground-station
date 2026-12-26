"""The signer's check of an update file's head for a production fleet (revisor's ruling (a), 26 Dec): the head holds
with the fleet's release key (RSA from before, or EC) or its spare, as the update tool signed it; the version and
the header must be the manifest's own and the header must name the update the update server lists."""
from __future__ import annotations

import tarfile
from pathlib import Path

import pytest

from gs_vault import signer, store
from gs_vault.store import Refused
from test_mender_sign import fleet_of, tool, whole_update


def head(update: Path) -> tuple[bytes, bytes, bytes, bytes]:
    with tarfile.open(update, "r:") as t:
        names = t.getnames()
        get = lambda n: t.extractfile(n).read() if n in names else b""   # noqa: E731
        return get("version"), get("manifest"), get("manifest.sig"), get("header.tar.gz")


@pytest.mark.parametrize("kind", ["rsa", "ec"])
def test_a_head_signed_by_the_fleets_release_key_holds_and_another_does_not(vault, tmp_path, kind):
    fleet, _ = fleet_of(kind, tmp_path)
    u = whole_update(tmp_path / "u", "app-1")
    signed = tmp_path / "signed.mender"
    r = tool("sign", "-k", store.fleet_dir(fleet) / "release" / "release.key", u, "-o", signed)
    assert r.returncode == 0, r.stderr
    ans = signer.artifact_signed(fleet, "app-1", *head(signed))
    assert ans["holds"] and ans["by"] == "release" and ans["signed"], ans
    # unsigned: no signature, nothing holds
    ans = signer.artifact_signed(fleet, "app-1", *head(u))
    assert not ans["holds"] and not ans["signed"]
    # signed by another fleet's key
    signer.fleet_new("z")
    other = tmp_path / "other.mender"
    assert tool("sign", "-k", store.fleet_dir("z") / "release" / "release.key", u, "-o", other).returncode == 0
    ans = signer.artifact_signed(fleet, "app-1", *head(other))
    assert not ans["holds"] and ans["signed"] and ans["by"] == ""
    assert signer.artifact_signed("z", "app-1", *head(other))["holds"]                # control: its own fleet


def test_the_head_must_be_the_manifests_own_and_name_the_listed_update(vault, tmp_path):
    fleet, _ = fleet_of("ec", tmp_path)
    u = whole_update(tmp_path / "u", "app-2")
    signed = tmp_path / "signed.mender"
    assert tool("sign", "-k", store.fleet_dir(fleet) / "release" / "release.key", u, "-o", signed).returncode == 0
    version, manifest, sig, header = head(signed)
    with pytest.raises(Refused, match="names itself 'app-2'"):
        signer.artifact_signed(fleet, "app-3", version, manifest, sig, header)
    with pytest.raises(Refused, match="version is not the one the manifest lists"):
        signer.artifact_signed(fleet, "app-2", version + b" ", manifest, sig, header)
    with pytest.raises(Refused, match="header is not the one the manifest lists"):
        signer.artifact_signed(fleet, "app-2", version, manifest, sig, header + b"\0")
    with pytest.raises(Refused, match="manifest.sig: at most"):
        signer.artifact_signed(fleet, "app-2", version, manifest, b"A" * 5000, header)
    assert signer.artifact_signed(fleet, "app-2", version, manifest, sig, header)["holds"]
