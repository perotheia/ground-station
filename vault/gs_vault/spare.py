"""The spare release key (security model A7; step 2, lines 14 and 15).

A fleet has a second key that can sign its updates, for the day the working key is lost or no longer trusted.
It is made ONCE, by the fleet owner's command at the host, into the SPARE vault: a folder on another disk than
the security vault, which is mounted for that one run and then put away. Only the spare's public half comes
back: it goes into the vault, beside the working key's, and both are what a board is given to trust.

This file alone knows where the spare vault is. The signer (signer.py, app.py) never loads it and the running
signer's container never has that folder mounted: nothing that serves a request can open the spare.

    <spare>/<fleet>/release-spare.key, .pub     the spare key (0400) and its public half
    <spare>/<fleet>/made.json                   when, and whether on a disk of its own
    <vault>/<fleet>/release/spare.pub           the public half, in the vault
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from . import certs, store
from .store import Refused

PEM = serialization.Encoding.PEM
AT_THE_HOST = "the fleet owner's command at the host"


def spare_root() -> Path:
    return Path(os.environ.get("GS_VAULT_SPARE_DIR", "/security-vault-spare"))


def _dev(path: Path) -> int:
    return os.stat(path).st_dev


def _whole_disks(name: str, sys_root: Path) -> set[str]:
    """The whole disks under a block device: a partition's disk, the disks under a volume or a mirror."""
    link = sys_root / "class" / "block" / name
    if not link.exists():
        return set()
    real = link.resolve()
    slaves = sorted(s.name for s in (real / "slaves").iterdir()) if (real / "slaves").is_dir() else []
    if slaves:
        return set().union(*(_whole_disks(s, sys_root) for s in slaves))
    return {real.parent.name if (real / "partition").exists() else real.name}


def _mount_source(path: Path, mountinfo: Path) -> str:
    """The device a folder's file system is mounted from, as the kernel's list of mounts names it."""
    here, best, source = os.path.realpath(path), "", ""
    for line in mountinfo.read_text().splitlines():
        left, _, right = line.partition(" - ")
        fields, tail = left.split(), right.split()
        if len(fields) < 5 or len(tail) < 2:
            continue
        point = fields[4].replace("\\040", " ")
        if (here == point or here.startswith(point.rstrip("/") + "/")) and len(point) >= len(best):
            best, source = point, tail[1]
    return source


def disks_of(path: Path, sys_root: Path = Path("/sys"), mountinfo: Path = Path("/proc/self/mountinfo")) -> set[str]:
    """The whole disks a folder lies on; empty when that cannot be told (a file system kept in memory, a
    network place, a system without these lists)."""
    dev = _dev(path)
    link = sys_root / "dev" / "block" / f"{os.major(dev)}:{os.minor(dev)}"
    if link.exists():
        return _whole_disks(link.resolve().name, sys_root)
    try:                    # a file system that shows no device number of its own (btrfs): by its mount
        source = _mount_source(path, mountinfo)
    except OSError:
        return set()
    if not source.startswith("/dev/"):
        return set()
    name = os.path.basename(os.path.realpath(source)) if os.path.exists(source) else os.path.basename(source)
    if not (sys_root / "class" / "block" / name).exists():          # a volume by its name: /dev/mapper/<name>
        for dm in sorted((sys_root / "class" / "block").glob("dm-*")):
            f = dm / "dm" / "name"
            if f.is_file() and f.read_text().strip() == os.path.basename(source):
                name = dm.name
    return _whole_disks(name, sys_root)


def same_disk(vault: Path, spare: Path) -> str:
    """Empty when the two folders are on different disks; else why they are not, or why it cannot be told."""
    if _dev(vault) == _dev(spare):
        return "it is on the same file system as the security vault"
    a, b = disks_of(vault), disks_of(spare)
    if not a or not b:
        return "it cannot be told which disk " + ("the security vault" if not a else "it") + " lies on"
    if a & b:
        return f"it is on the same disk as the security vault ({', '.join(sorted(a & b))})"
    return ""


def _place(fleet: str) -> Path:
    """The spare vault, checked: there, another folder than the vault, and nobody else's to read."""
    vault, spare = store.root().resolve(), spare_root()
    if not spare.is_dir():
        raise Refused(f"the spare vault is not there ({spare}): mount its disk and make the folder (0700, the "
                      "signer's user) for this one run", 409)
    spare = spare.resolve()
    if spare == vault or vault in spare.parents or spare in vault.parents:
        raise Refused("the spare vault is a folder of its own, not the security vault nor a part of it", 409)
    st = spare.stat()
    if st.st_mode & 0o077 or (os.geteuid() != 0 and st.st_uid != os.geteuid()):
        raise Refused(f"the spare vault ({spare}) must be the signer's user's alone: mode 0700, owned by it", 409)
    return spare / store.good_fleet_name(fleet)


def make(fleet: str, emulated: bool = False) -> dict:
    """Make the fleet's spare release key into the spare vault. Gives back its PUBLIC half only.
    Once: a spare that exists is never written over. Refused when the spare vault is on the same disk as the
    security vault (a spare that is lost together with the working key is none), unless `emulated` says that
    this is a station for trying things; then the fleet is marked so wherever its state is shown."""
    what = "the spare release key"
    release = store.fleet_dir(fleet) / "release"          # (no such fleet: no log to write the refusal into)
    try:
        if not (release / "release.pub").exists():
            raise Refused(f"the fleet {fleet!r} has no release key; a spare is a second one", 409)
        if (release / "spare.pub").exists():
            raise Refused(f"the fleet {fleet!r} has a spare release key already (vaultctl release-key {fleet} "
                          "--spare shows its public half); a second spare is not made", 409)
        d = _place(fleet)
        if d.exists():
            raise Refused(f"the spare vault holds a folder for {fleet!r} already ({d}); nothing is written over", 409)
        why = same_disk(store.root(), spare_root())
        if why and not emulated:
            raise Refused(f"the spare vault is no spare: {why}. A spare lies on another disk, which is put away "
                          "after this run. On a station for trying things only: --emulated", 409)
        if emulated and not why:
            raise Refused("--emulated is for a spare vault on the vault's own disk; this one is on another disk: "
                          "run the command without it", 409)
    except Refused as e:
        store.log(fleet, what, AT_THE_HOST, False, e.reason)
        raise
    working = serialization.load_pem_public_key((release / "release.pub").read_bytes())
    if isinstance(working, rsa.RSAPublicKey):          # the kind the fleet's boards check today
        key = rsa.generate_private_key(public_exponent=65537, key_size=max(3072, working.key_size))
        private = key.private_bytes(PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        public = key.public_key().public_bytes(PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    else:
        private, public = certs.new_release_key_files()
    checksum = certs.key_checksum(serialization.load_pem_public_key(public))
    made = store.now().isoformat(timespec="seconds")
    d.mkdir(mode=0o700)
    store.write_private(d / "release-spare.key", private)
    os.chmod(d / "release-spare.key", 0o400)
    store.write_atomic(d / "release-spare.pub", public, 0o644)
    store.write_atomic(d / "made.json", (json.dumps({"fleet": fleet, "made": made, "key_sha256": checksum,
                                                     "emulated": emulated}, sort_keys=True) + "\n").encode(), 0o644)
    store.sync_dir(d)
    store.sync_dir(d.parent)
    # only now the public half comes into the vault: a spare that is named there exists on its disk
    store.write_atomic(release / "spare.pub", public, 0o644)
    store.sync_dir(release)
    store.set_state(fleet, spare="emulated" if emulated else "made", spare_made=made)
    store.log(fleet, what, AT_THE_HOST, True, key_sha256=checksum, emulated=emulated)
    return {"fleet": fleet, "public_key_pem": public.decode(), "key_sha256": checksum, "emulated": emulated,
            "place": str(d)}
