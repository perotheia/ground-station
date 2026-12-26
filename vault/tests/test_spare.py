"""The spare release key (step 2, lines 14 and 15): made once by the fleet owner's command into the spare
vault, on another disk; only its public half comes back; the signer never opens the spare vault."""
from __future__ import annotations

import base64
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from gs_vault import signer, spare, store, vaultctl
from gs_vault.store import Refused

VAULT_PKG = Path(spare.__file__).resolve().parent
REPO = VAULT_PKG.parents[1]


@pytest.fixture
def place(tmp_path, monkeypatch):
    """A fleet, and a spare vault that this test says lies on another disk (both are folders of one
    temporary directory; the two cases that need the truth say so)."""
    signer.fleet_new("a")
    d = tmp_path / "security-vault-spare"
    d.mkdir(mode=0o700)
    monkeypatch.setenv("GS_VAULT_SPARE_DIR", str(d))
    monkeypatch.setattr(spare, "_dev", lambda p: 2 if Path(p).resolve() == d.resolve() else 1)
    monkeypatch.setattr(spare, "disks_of", lambda p, *a: {"sdb"} if Path(p).resolve() == d.resolve() else {"sda"})
    return d


def _tree(d: Path) -> list[str]:
    return sorted(str(p.relative_to(d)) for p in d.rglob("*"))


def test_the_spare_is_made_into_the_spare_vault_and_only_its_public_half_comes_back(place, vault, capsys):
    before = signer.release_public_key("a")
    assert (before["spare"], before["spare_public_key_pem"]) == ("none", "") and signer.fleet_state("a")["spare"] == "none"
    assert vaultctl.main(["spare-make", "a"]) == 0
    out, err = capsys.readouterr()
    assert out.startswith("-----BEGIN PUBLIC KEY-----") and "PRIVATE" not in out + err
    assert _tree(place) == ["a", "a/made.json", "a/release-spare.key", "a/release-spare.pub"]
    key_file = place / "a" / "release-spare.key"
    assert key_file.stat().st_mode & 0o777 == 0o400 and (place / "a").stat().st_mode & 0o777 == 0o700
    key = serialization.load_pem_private_key(key_file.read_bytes(), None)
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    assert out == public == (place / "a" / "release-spare.pub").read_text()
    # line 15: both public halves are what the station gives a board to trust
    now = signer.release_public_key("a")
    assert now["public_key_pem"] == before["public_key_pem"] and now["spare_public_key_pem"] == public
    assert now["spare"] == "made" and now["spare_key_sha256"] != now["key_sha256"] and len(now["spare_key_sha256"]) == 64
    assert vaultctl.main(["release-key", "a", "--spare"]) == 0 and capsys.readouterr().out == public
    assert vaultctl.main(["release-key", "a"]) == 0 and capsys.readouterr().out == before["public_key_pem"]
    # the vault itself holds the public half only: no private file is new in it
    private = [p for p in vault.rglob("*") if p.is_file() and b"PRIVATE KEY" in p.read_bytes()]
    assert sorted(p.name for p in private) == ["ca.key", "release.key"]
    state = signer.fleet_state("a")
    assert state["spare"] == "made" and not [n for n in state["notices"] if "spare" in n]
    row = store.log_lines("a")[-1]
    assert (row["what"], row["for"], row["result"], row["emulated"]) == (
        "the spare release key", "at the host", "given", False)
    assert row["key_sha256"] == now["spare_key_sha256"] and "PRIVATE" not in str(row)
    # the spare is a key of its own that signs: an update signed by it verifies with the spare's public half
    sig = key.sign(b"a manifest", ec.ECDSA(hashes.SHA256()))
    serialization.load_pem_public_key(public.encode()).verify(sig, b"a manifest", ec.ECDSA(hashes.SHA256()))


def test_a_spare_is_made_once_and_never_written_over(place, vault, capsys):
    assert vaultctl.main(["spare-make", "a"]) == 0
    first = (place / "a" / "release-spare.key").read_bytes()
    capsys.readouterr()
    assert vaultctl.main(["spare-make", "a"]) != 0 and "has a spare release key already" in capsys.readouterr().err
    # another disk is mounted as the spare vault, empty: still one spare per fleet
    (place / "a").rename(place.parent / "put-away")
    assert vaultctl.main(["spare-make", "a"]) != 0 and "already" in capsys.readouterr().err
    assert _tree(place) == []
    (place.parent / "put-away").rename(place / "a")
    # the vault forgot its half (a vault from a copy), the spare disk still has the key: nothing is written over
    (vault / "a" / "release" / "spare.pub").unlink()
    assert vaultctl.main(["spare-make", "a"]) != 0 and "nothing is written over" in capsys.readouterr().err
    assert (place / "a" / "release-spare.key").read_bytes() == first
    assert [r["result"] for r in store.log_lines("a") if r["what"] == "the spare release key"] == ["given"] + ["refused"] * 3


def test_a_spare_on_the_vaults_own_disk_is_refused_unless_it_is_said_to_be_emulated(tmp_path, monkeypatch, capsys):
    """The truth, no stand-in: both folders are in one temporary directory, so on one file system."""
    signer.fleet_new("a")
    d = tmp_path / "security-vault-spare"
    d.mkdir(mode=0o700)
    monkeypatch.setenv("GS_VAULT_SPARE_DIR", str(d))
    assert vaultctl.main(["spare-make", "a"]) != 0
    err = capsys.readouterr().err
    assert "same file system as the security vault" in err and "--emulated" in err
    assert _tree(d) == [] and signer.release_public_key("a")["spare"] == "none"
    row = store.log_lines("a")[-1]
    assert (row["what"], row["result"]) == ("the spare release key", "refused") and "same file system" in row["reason"]
    # told so, it is made, and the fleet says "spare: emulated" wherever its state is shown
    assert vaultctl.main(["spare-make", "a", "--emulated"]) == 0
    out, err = capsys.readouterr()
    assert out.startswith("-----BEGIN PUBLIC KEY-----") and 'marked "spare: emulated"' in err
    state = signer.fleet_state("a")
    assert state["spare"] == "emulated" and [n for n in state["notices"] if n.startswith("spare: emulated")]
    assert signer.release_public_key("a")["spare"] == "emulated"
    assert vaultctl.main(["fleets"]) == 0
    out, err = capsys.readouterr()
    assert '"spare": "emulated"' in out and "NOTICE a: spare: emulated" in err
    from fastapi.testclient import TestClient
    from gs_vault.app import app
    with TestClient(app) as c:
        assert [f["spare"] for f in c.get("/v1/fleets").json()["fleets"]] == ["emulated"]
        k = c.get("/v1/release-key", params={"fleet": "a"}).json()
        assert k["spare"] == "emulated" and k["spare_public_key_pem"].startswith("-----BEGIN PUBLIC KEY-----")
    assert store.log_lines("a")[-1]["emulated"] is True


def test_the_same_disk_is_found_through_partitions_and_volumes(place, monkeypatch, capsys):
    """Two file systems are not two disks: two partitions of one disk, or a volume on it, are refused too."""
    for mine, theirs, why in [({"sda"}, {"sda"}, "same disk as the security vault (sda)"),
                              ({"sda", "sdb"}, {"sdb", "sdc"}, "same disk as the security vault (sdb)"),
                              ({"sda"}, set(), "it cannot be told which disk it lies on"),
                              (set(), {"sdb"}, "it cannot be told which disk the security vault lies on")]:
        monkeypatch.setattr(spare, "disks_of", lambda p, *a, m=mine, t=theirs: t if Path(p).resolve() == place.resolve() else m)
        assert vaultctl.main(["spare-make", "a"]) != 0
        assert why in capsys.readouterr().err, why
        assert _tree(place) == []
    # and --emulated is not a word for a spare that IS on another disk
    monkeypatch.setattr(spare, "disks_of", lambda p, *a: {"sdb"} if Path(p).resolve() == place.resolve() else {"sda"})
    assert vaultctl.main(["spare-make", "a", "--emulated"]) != 0 and "run the command without it" in capsys.readouterr().err
    assert _tree(place) == [] and signer.fleet_state("a")["spare"] == "none"


def _sys(tmp_path: Path) -> Path:
    """A stand-in for the kernel's lists: disk sda with partitions 1 and 2, disk sdb with partition 1, disk
    nvme0n1 whole, a volume dm-0 ("vg-data") on sda2, a mirror md0 on sda1 and sdb1."""
    sysr = tmp_path / "sys"
    devs = {"sda": (8, 0, None), "sda1": (8, 1, "sda"), "sda2": (8, 2, "sda"), "sdb": (8, 16, None),
            "sdb1": (8, 17, "sdb"), "nvme0n1": (259, 0, None), "dm-0": (253, 0, None), "md0": (9, 0, None)}
    (sysr / "class" / "block").mkdir(parents=True)
    (sysr / "dev" / "block").mkdir(parents=True)
    for name, (major, minor, disk) in devs.items():
        real = sysr / "devices" / "block" / (f"{disk}/{name}" if disk else name)
        real.mkdir(parents=True, exist_ok=True)
        if disk:
            (real / "partition").write_text("1\n")
        (sysr / "class" / "block" / name).symlink_to(real)
        (sysr / "dev" / "block" / f"{major}:{minor}").symlink_to(real)
    for volume, under in (("dm-0", ["sda2"]), ("md0", ["sda1", "sdb1"])):
        (sysr / "devices" / "block" / volume / "slaves").mkdir()
        for u in under:
            (sysr / "devices" / "block" / volume / "slaves" / u).symlink_to(sysr / "class" / "block" / u)
    (sysr / "devices" / "block" / "dm-0" / "dm").mkdir()
    (sysr / "devices" / "block" / "dm-0" / "dm" / "name").write_text("vg-data\n")
    return sysr


def test_the_disks_a_folder_lies_on_are_read_from_the_kernels_lists(tmp_path, monkeypatch):
    sysr = _sys(tmp_path)
    here = tmp_path / "folder"
    here.mkdir()
    for device, disks in [((8, 1), {"sda"}), ((8, 2), {"sda"}), ((8, 17), {"sdb"}), ((259, 0), {"nvme0n1"}),
                          ((253, 0), {"sda"}), ((9, 0), {"sda", "sdb"}), ((8, 99), set())]:
        monkeypatch.setattr(spare, "_dev", lambda p, d=device: os.makedev(*d))
        assert spare.disks_of(here, sysr, tmp_path / "no-mounts") == disks, device
    # a file system without a device number of its own: by the list of mounts, the longest mount point wins
    monkeypatch.setattr(spare, "_dev", lambda p: os.makedev(0, 55))
    mounts = tmp_path / "mountinfo"
    for source, disks in [("/dev/sdb1", {"sdb"}), ("/dev/mapper/vg-data", {"sda"}), ("tmpfs", set()), ("//server/share", set())]:
        mounts.write_text(f"30 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
                          f"41 30 0:55 / {here} rw,relatime shared:1 - btrfs {source} rw\n"
                          f"42 30 259:0 / {here}-other rw - ext4 /dev/nvme0n1 rw\n")
        assert spare.disks_of(here, sysr, mounts) == disks, source
        assert spare.disks_of(here / "deeper" / "still", sysr, mounts) == disks
    # two partitions of one disk: two file systems, one disk
    monkeypatch.setattr(spare, "_dev", lambda p: os.makedev(8, 1) if "vault" in str(p) else os.makedev(8, 2))
    monkeypatch.setattr(spare, "disks_of", lambda p, s=sysr, d=spare.disks_of: d(p, s, mounts))
    assert "same disk as the security vault (sda)" in spare.same_disk(Path("/the/vault"), Path("/the/spare"))
    monkeypatch.setattr(spare, "_dev", lambda p: os.makedev(8, 1) if "vault" in str(p) else os.makedev(8, 17))
    assert spare.same_disk(Path("/the/vault"), Path("/the/spare")) == ""


def test_the_spare_vault_must_be_a_folder_of_its_own_and_nobody_elses(place, vault, monkeypatch, capsys):
    place.chmod(0o750)
    assert vaultctl.main(["spare-make", "a"]) != 0 and "mode 0700" in capsys.readouterr().err
    place.chmod(0o700)
    for bad, why in [(vault, "a folder of its own"), (vault / "a", "a folder of its own"), (vault.parent, "a folder of its own"),
                     (place / "not-there", "the spare vault is not there")]:
        monkeypatch.setenv("GS_VAULT_SPARE_DIR", str(bad))
        assert vaultctl.main(["spare-make", "a"]) != 0
        assert why in capsys.readouterr().err, bad
    monkeypatch.setenv("GS_VAULT_SPARE_DIR", str(place))
    assert vaultctl.main(["spare-make", "no-such-fleet"]) != 0 and "no fleet" in capsys.readouterr().err
    assert vaultctl.main(["release-key", "a", "--spare"]) != 0 and "no spare release key" in capsys.readouterr().err
    assert _tree(place) == [] and not (vault / "a" / "release" / "spare.pub").exists()


def test_a_fleet_from_before_gets_a_spare_of_the_kind_its_boards_check(place, tmp_path, capsys):
    """A moved-in fleet's working key is RSA; so is its spare."""
    from gs_vault import certs
    old = tmp_path / "old"
    old.mkdir()
    ca_key, ca_crt = certs.new_ca_files("before")
    (old / "ca.key").write_bytes(ca_key), (old / "ca.crt").write_bytes(ca_crt)
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    (old / "artifact-signing-key.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
    (old / "artifact-verify-key.pem").write_bytes(key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    signer.move_in("before", old, old, [], yes=True)
    assert vaultctl.main(["spare-make", "before"]) == 0
    spare_key = serialization.load_pem_private_key((place / "before" / "release-spare.key").read_bytes(), None)
    assert isinstance(spare_key, rsa.RSAPrivateKey) and spare_key.key_size == 3072
    sig = spare_key.sign(b"a manifest", padding.PKCS1v15(), hashes.SHA256())
    pub = serialization.load_pem_public_key(signer.release_public_key("before")["spare_public_key_pem"].encode())
    pub.verify(sig, b"a manifest", padding.PKCS1v15(), hashes.SHA256())


def test_the_signer_never_opens_the_spare_vault(place, vault):
    """Line 14's last sentence, three ways: the running signer does not load the one file that knows the
    spare vault; no other file of the signer names it; and the release signature comes from the working key
    with the spare's folder gone."""
    words = ("security-vault-spare", "GS_VAULT_SPARE_DIR", "release-spare", "spare_root")
    for f in VAULT_PKG.glob("*.py"):
        text = f.read_text()
        if f.name == "spare.py":
            continue
        if f.name == "vaultctl.py":       # the host command: names the spare vault in its help, loads spare.py in one place
            uses = text.split("from . import spare")          # each time inside one of the two spare commands
            assert len(uses) == 3 and all('a.cmd == "spare-' in u.rsplit("elif", 1)[1] for u in uses[:-1])
            assert "GS_VAULT_SPARE_DIR" not in text and "release-spare" not in text
            continue
        assert not [w for w in words if w in text], f"{f.name} names the spare vault"
        assert not re.search(r"import[^\n]*\bspare\b|from \.spare|\bspare\.[a-z_]+\(", text), f"{f.name} uses spare.py"
    loaded = subprocess.run([sys.executable, "-c", "import sys, gs_vault.app, gs_vault.signer; "
                             "print('gs_vault.spare' in sys.modules)"], cwd=VAULT_PKG.parent, capture_output=True, text=True,
                            env={**os.environ, "GS_VAULT_DIR": str(vault)})
    assert loaded.stdout.strip() == "False", loaded.stderr
    assert vaultctl.main(["spare-make", "a"]) == 0
    import shutil
    shutil.rmtree(place)                       # the disk is put away
    from test_release import a_manifest, release_request, verifies
    from conftest import parts, ssh_key
    from gs_vault import people
    key, pub = ssh_key(vault.parent / "ssh")
    people.add("a", "rita", ["release"], pub)
    m = a_manifest()
    text, sig = release_request(key, "a", "rita", m)
    out = signer.release_signature("a", text, sig, m, *parts(m))
    assert verifies("a", m, out)                                   # the working key's signature
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    raw = base64.b64decode(out["signature"])
    spare_pub = serialization.load_pem_public_key(signer.release_public_key("a")["spare_public_key_pem"].encode())
    with pytest.raises(InvalidSignature):                          # and not the spare's
        spare_pub.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")), m,
                         ec.ECDSA(hashes.SHA256()))


def test_no_service_of_the_station_has_the_spare_vault():
    """Read from the compose file: no service mounts the spare vault or is told where it is."""
    compose = (REPO / "docker-compose.yml").read_text()
    lines = [x for x in compose.splitlines() if "spare" in x.lower() and not x.strip().startswith("#")]
    assert not lines, lines
    env = [x for x in (REPO / ".env.example").read_text().splitlines() if "spare" in x.lower() and not x.startswith("#")]
    assert not env, env


def test_a_file_mounted_as_a_disk_lies_on_its_files_disk_and_memory_or_a_network_is_no_disk(tmp_path, monkeypatch):
    """theia's finding: a disk-image file on the vault's own disk, mounted through a loop device, is not
    another disk. A loop device is followed to the disks its file lies on; what is kept in memory or comes
    over a network cannot be told and is refused by the caller."""
    sysr = _sys(tmp_path)

    def device(name: str, major: int, minor: int, disk: str | None = None, backing: str | None = None, under=()):
        real = sysr / "devices" / "block" / (f"{disk}/{name}" if disk else name)
        real.mkdir(parents=True)
        if disk:
            (real / "partition").write_text("1\n")
        (sysr / "class" / "block" / name).symlink_to(real)
        (sysr / "dev" / "block" / f"{major}:{minor}").symlink_to(real)
        if backing is not None:
            (real / "loop").mkdir()
            (real / "loop" / "backing_file").write_text(backing + "\n")
        if under:
            (real / "slaves").mkdir()
            for u in under:
                (real / "slaves" / u).symlink_to(sysr / "class" / "block" / u)
        return os.makedev(major, minor)

    folders = {}

    def folder(name: str, dev: int) -> Path:
        d = tmp_path / name
        d.mkdir()
        (d / "disk.img").write_bytes(b"")
        folders[str(d)] = dev
        return d
    on_sda = folder("on-sda", os.makedev(8, 2))
    loop0 = device("loop0", 7, 0, backing=str(on_sda / "disk.img"))
    on_loop0 = folder("on-loop0", loop0)
    loop3 = device("loop3", 7, 3, backing=str(on_loop0 / "disk.img"))                  # a loop on a loop
    loop1 = device("loop1", 7, 1)                                                      # not set up: no file
    loop2 = device("loop2", 7, 2, backing=str(tmp_path / "not-in-this-run" / "disk.img"))  # as from inside a container
    loop5 = device("loop5", 7, 5, backing=str(on_sda / "disk.img") + " (deleted)")
    part = device("loop0p1", 259, 5, disk="loop0")
    volume = device("dm-1", 253, 1, under=["loop0"])
    mixed = device("dm-2", 253, 2, under=["sdb1", "ram0"]) if device("ram0", 1, 0) is not None else None
    on_loop4 = folder("on-loop4", os.makedev(7, 4))
    loop4 = device("loop4", 7, 4, backing=str(on_loop4 / "disk.img"))                  # a ring: its file lies on itself
    memory = [device("zram0", 252, 0), os.makedev(1, 0), device("nbd0", 43, 0), device("rbd0", 251, 0)]
    here = tmp_path / "the-spare-vault"
    here.mkdir()
    monkeypatch.setattr(spare, "_dev", lambda p: folders[str(p)])
    for dev, disks in [(loop0, {"sda"}), (loop3, {"sda"}), (part, {"sda"}), (volume, {"sda"}), (loop5, {"sda"}),
                       (loop1, set()), (loop2, set()), (loop4, set()), (mixed, set()), *[(m, set()) for m in memory]]:
        folders[str(here)] = dev
        assert spare.disks_of(here, sysr, tmp_path / "no-mounts") == disks, (os.major(dev), os.minor(dev))
    # and so the command: a spare vault in a file on the vault's own disk is refused, by the disk's name
    vault_dir = tmp_path / "the-vault"
    vault_dir.mkdir()
    folders[str(vault_dir)], folders[str(here)] = os.makedev(8, 1), loop0
    monkeypatch.setattr(spare, "disks_of", lambda p, *a, d=spare.disks_of: d(p, sysr, tmp_path / "no-mounts", *a[2:]))
    assert "same disk as the security vault (sda)" in spare.same_disk(vault_dir, here)
    folders[str(here)] = loop2
    assert "cannot be told which disk it lies on" in spare.same_disk(vault_dir, here)
    folders[str(here)] = os.makedev(8, 17)
    assert spare.same_disk(vault_dir, here) == ""


def test_a_run_that_stopped_half_way_is_made_anew_and_a_whole_folder_is_never_touched(place, vault, capsys, monkeypatch):
    """theia: made.json is written last. A folder without it, when the vault has no spare for the fleet, is
    a run that stopped; its key was never the fleet's."""
    real = store.write_atomic

    def stops(path, data, mode=0o600):
        if Path(path).name == "spare.pub":
            raise OSError("the run stops here")
        return real(path, data, mode)
    monkeypatch.setattr(store, "write_atomic", stops)
    with pytest.raises(OSError):
        spare.make("a")
    monkeypatch.setattr(store, "write_atomic", real)
    assert _tree(place) == ["a", "a/release-spare.key", "a/release-spare.pub"]       # no made.json
    assert signer.release_public_key("a")["spare"] == "none" and not (vault / "a" / "release" / "spare.pub").exists()
    left = (place / "a" / "release-spare.key").read_bytes()
    assert vaultctl.main(["spare-make", "a"]) == 0
    out = capsys.readouterr().out
    aside = [p for p in place.iterdir() if p.name.startswith("a.stopped-")]
    assert len(aside) == 1 and (aside[0] / "release-spare.key").read_bytes() == left       # moved aside, not destroyed
    assert _tree(place / "a") == ["made.json", "release-spare.key", "release-spare.pub"]
    assert (place / "a" / "release-spare.key").read_bytes() != left
    assert out == (place / "a" / "release-spare.pub").read_text() == signer.release_public_key("a")["spare_public_key_pem"]
    assert [r["what"] for r in store.log_lines("a")][-2:] == [
        "the spare release key: a half-made folder from a run that stopped is moved aside and made anew",
        "the spare release key"]
    # a folder without the note but with something else in it is not ours to remove
    signer.fleet_new("b")
    (place / "b").mkdir(mode=0o700)
    (place / "b" / "release-spare.key").write_text("x")
    (place / "b" / "notes.txt").write_text("someone's")
    assert vaultctl.main(["spare-make", "b"]) != 0 and "nothing is written over" in capsys.readouterr().err
    assert _tree(place / "b") == ["notes.txt", "release-spare.key"]
