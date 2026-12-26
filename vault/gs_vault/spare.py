"""The spare release key (security model A7; step 2, lines 14 and 15).

A fleet has a second key that can sign its updates, for the day the working key is lost or no longer trusted.
It is made ONCE, by the fleet owner's command at the host, into the SPARE vault: a folder on another disk than
the security vault, which is mounted for that one run and then put away. Only the spare's public half comes
back: it goes into the vault, beside the working key's, and both are what a board is given to trust.

This file alone knows where the spare vault is. The signer (signer.py, app.py) never loads it and the running
signer's container never has that folder mounted: nothing that serves a request can open the spare.

    <spare>/<fleet>/release-spare.key, .pub     the spare key (0400) and its public half
    <spare>/<fleet>/made.json                   when, and whether on a disk of its own; written LAST
    <vault>/<fleet>/release/spare.pub           the public half, in the vault

On the day the spare is needed, the same hand signs an update with it (`sign`): the disk mounted for the one
run, no person's signature asked, because holding the disk is the proof. It signs an update's manifest and
nothing else, and the vault's log has a line for it.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from . import certs, mender, store, update_file
from .store import AT_THE_HOST, Refused

PEM = serialization.Encoding.PEM


def spare_root() -> Path:
    return Path(os.environ.get("GS_VAULT_SPARE_DIR", "/security-vault-spare"))


def _dev(path: Path) -> int:
    return os.stat(path).st_dev


NOT_A_DISK = re.compile(r"(ram|zram|nbd|rbd|drbd)\d+")    # in memory, or over a network: where it lies cannot be told
DEPTH = 8                                                 # a loop on a volume on a loop ...: followed so far


def _whole_disks(name: str, sys_root: Path, mountinfo: Path, depth: int = 0) -> set[str]:
    """The whole disks under a block device: a partition's disk, the disks under a volume or a mirror, and
    for a loop device (a file mounted as a disk) the disks its FILE lies on. Empty when it cannot be told:
    then the caller refuses. A device made of several is known only when each of them is."""
    link = sys_root / "class" / "block" / name
    if not link.exists() or depth > DEPTH or NOT_A_DISK.fullmatch(name):
        return set()
    real = link.resolve()
    if (real / "partition").exists():                    # a partition, also of a loop device: as its disk
        return _whole_disks(real.parent.name, sys_root, mountinfo, depth + 1)
    slaves = sorted(s.name for s in (real / "slaves").iterdir()) if (real / "slaves").is_dir() else []
    if slaves:
        under = [_whole_disks(s, sys_root, mountinfo, depth + 1) for s in slaves]
        return set().union(*under) if all(under) else set()
    if (real / "loop").is_dir() or re.fullmatch(r"loop\d+", name):
        # a file as a disk: it is lost with the disk the file lies on. No file to read (the loop is not set
        # up, or the file is outside what this run sees, as from inside a container): it cannot be told
        try:
            backing = Path((real / "loop" / "backing_file").read_text().strip().removesuffix(" (deleted)"))
            return disks_of(backing.parent, sys_root, mountinfo, depth + 1) if backing.is_file() else set()
        except OSError:
            return set()
    return {real.name}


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


def disks_of(path: Path, sys_root: Path = Path("/sys"), mountinfo: Path = Path("/proc/self/mountinfo"),
             depth: int = 0) -> set[str]:
    """The whole disks a folder lies on; empty when that cannot be told (a file system kept in memory, a
    network place, a system without these lists)."""
    dev = _dev(path)
    link = sys_root / "dev" / "block" / f"{os.major(dev)}:{os.minor(dev)}"
    if link.exists():
        return _whole_disks(link.resolve().name, sys_root, mountinfo, depth)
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
    return _whole_disks(name, sys_root, mountinfo, depth)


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


# What a run that stopped can have left in a fleet's folder. made.json is NOT among them: it is written last,
# so a folder that has it is whole and is never touched.
HALF_MADE = {"release-spare.key", "release-spare.pub", "release-spare.pub.new", "made.json.new"}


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
        if d.exists() and (not d.is_dir() or {p.name for p in d.iterdir()} - HALF_MADE):
            raise Refused(f"the spare vault holds a folder for {fleet!r} already ({d}), which the vault does not "
                          "know; nothing is written over. If it is from another vault, it is not this fleet's "
                          "spare: mount an empty spare vault", 409)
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
    if d.exists():
        # A run that stopped before its end left a key that was never the fleet's: its public half did not
        # reach the vault (checked above) and its folder has no made.json.
        # It is moved aside, not emptied: no key is ever destroyed by this command (theia).
        aside = d.with_name(f"{d.name}.stopped-{store.now().strftime('%Y%m%dT%H%M%S')}")
        d.rename(aside)
        store.sync_dir(d.parent)
        store.log(fleet, what + ": a half-made folder from a run that stopped is moved aside and made anew",
                  AT_THE_HOST, True, aside=aside.name)
    d.mkdir(mode=0o700)
    store.write_private(d / "release-spare.key", private)
    os.chmod(d / "release-spare.key", 0o400)
    store.write_atomic(d / "release-spare.pub", public, 0o644)
    store.sync_dir(d)
    store.sync_dir(d.parent)
    # only now the public half comes into the vault: a spare that is named there exists on its disk
    store.write_atomic(release / "spare.pub", public, 0o644)
    store.sync_dir(release)
    store.set_state(fleet, spare="emulated" if emulated else "made", spare_made=made)
    # and last of all the note that says this folder is whole: a folder without it is a run that stopped
    store.write_atomic(d / "made.json", (json.dumps({"fleet": fleet, "made": made, "key_sha256": checksum,
                                                     "emulated": emulated}, sort_keys=True) + "\n").encode(), 0o644)
    store.sync_dir(d)
    store.log(fleet, what, AT_THE_HOST, True, key_sha256=checksum, emulated=emulated)
    return {"fleet": fleet, "public_key_pem": public.decode(), "key_sha256": checksum, "emulated": emulated,
            "place": str(d)}


def sign(fleet: str, src: Path, out: Path) -> dict:
    """Sign an update with the fleet's SPARE release key: the fleet owner's command at the host, with the
    spare's disk mounted for this run. The file is checked against its manifest first, as the release tool
    does; the key signs the manifest and nothing else; the result is checked with the spare's public half in
    the vault before it is written. A line of the vault's log names the update, the checksum and the spare."""
    import hashlib
    from . import signer                          # (the host's command may load the signer; never the other way)
    what, more = "a release signature by the spare key", {}
    release = store.fleet_dir(fleet) / "release"
    try:
        if not (release / "spare.pub").exists():
            raise Refused(f"the fleet {fleet!r} has no spare release key (vaultctl spare-make)", 409)
        key_file = _place(fleet) / "release-spare.key"
        if not key_file.is_file():
            raise Refused(f"the spare vault holds no key for the fleet {fleet!r} ({key_file.parent}): is the "
                          "right disk mounted?", 409)
        key = serialization.load_pem_private_key(key_file.read_bytes(), password=None)      # read only to check it is the spare's pair
        public = serialization.load_pem_public_key((release / "spare.pub").read_bytes())
        checksum = certs.key_checksum(public)
        if certs.key_checksum(key.public_key()) != checksum:
            raise Refused(f"the key on this disk is not the spare of the fleet {fleet!r} that the vault knows "
                          f"(key sha256 {checksum[:16]}...): nothing is signed", 409)
        try:
            manifest, artifact = update_file.read_update(src)
        except update_file.NotAnUpdate as e:
            raise Refused(str(e).replace(str(src), "the file"), 422) from None
        signer.a_manifest(manifest)
        more = {"artifact": artifact, "manifest_sha256": hashlib.sha256(manifest).hexdigest(), "key_sha256": checksum}
        # the update tool signs the whole file, and checks it with the spare's public half before it is given out
        signing = out.with_name(out.name + ".signing")
        try:
            mender.sign_file(key_file, src, signing)
            ok, said = mender.validate(release / "spare.pub", signing)
            if not ok:
                raise Refused(f"the update tool's check refuses the signed file ({said}): nothing is written", 500)
            os.replace(signing, out)
        finally:
            signing.unlink(missing_ok=True)
    except Refused as e:
        store.log(fleet, what, AT_THE_HOST, False, e.reason, **more)
        raise
    store.log(fleet, what, AT_THE_HOST, True, spare=True, **more)
    return {"fleet": fleet, **more}
