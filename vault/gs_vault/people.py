"""The people of a fleet: who they are, what they may ask for, and the keys they prove themselves with.

`<vault>/<fleet>/people/<name>.json` holds, for one person: the name, the roles (of operator, release,
service) and the person's own public SSH keys. Only the fleet owner's command at the host changes it
(vaultctl person-add, person-roles, person-remove); no route does. Nothing here is secret.

A build tool's release identity (Security-Model A4, 0.9) is an entry of the same list with `"tool": true`: the
role release and nothing else, and only in a fleet of the kind development (vaultctl tool-add, tool-remove;
the signer checks the kind again at each release). It proves a release as a person does, with its SSH key, and
only for update names that match one of the patterns listed with it (`"names"`, globs; vaultctl tool-names).

A person proves a request with `ssh-keygen -Y sign -n theia-vault-<purpose>` (an agent or a hardware key
works); the signer checks it with `ssh-keygen -Y verify` against the keys listed for that name.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import store
from .store import Refused

ROLES = ("operator", "release", "service")
# What ssh-keygen may be asked to check. No DSA; RSA only from 3072 bits (below).
KEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
             "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com", "ssh-rsa")
MAX_KEYS = 4                 # a hardware key and its spare, and a little room
MAX_KEY_CHARS = 2048
MAX_SIGNATURE_CHARS = 8192
# A key of nobody (its private half was thrown away when it was made). A request for a name that is not
# listed is checked against it, so that the answer takes as long as for a listed name with a wrong key.
NOBODY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBAuIs3XBOb5LcGnoKiGAFpXyuSiQr8ai0PvJDdzyz44"
_SIG_RE = re.compile(r"-----BEGIN SSH SIGNATURE-----\n[A-Za-z0-9+/=\n]+\n-----END SSH SIGNATURE-----\n?")


def _ssh_keygen(*args: str, stdin: bytes = b"") -> subprocess.CompletedProcess:
    exe = shutil.which("ssh-keygen")
    if not exe:
        raise Refused("the signer has no ssh-keygen: a person's key cannot be checked here", 503)
    try:
        return subprocess.run([exe, *args], input=stdin, capture_output=True, timeout=20,
                              env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    except subprocess.TimeoutExpired:
        raise Refused("ssh-keygen did not answer", 503) from None


def people_dir(fleet: str) -> Path:
    return store.fleet_dir(fleet) / "people"


def fingerprint(key: str) -> str:
    """The SHA256 fingerprint as ssh prints it."""
    blob = base64.b64decode(key.split()[1])
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def parse_key(line: str) -> str:
    """One public SSH key as `type base64`, checked; the comment is dropped (it often is a mail address).
    Refused: options in front, more than one line, a type that is not taken, an RSA key below 3072 bits, and
    anything ssh-keygen does not read as a public key."""
    if not isinstance(line, str) or len(line) > MAX_KEY_CHARS:
        raise Refused("key: one public SSH key, as in a .pub file", 422)
    lines = [x for x in line.splitlines() if x.strip()]
    if len(lines) != 1:
        raise Refused("key: exactly one public SSH key, one line (a further key is a further command)", 422)
    words = lines[0].split()
    if len(words) < 2 or words[0] not in KEY_TYPES:
        raise Refused(f"key: the line starts with the key's type, one of {', '.join(KEY_TYPES)}", 422)
    kind, b64 = words[0], words[1]
    try:
        blob = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise Refused("key: the second word is not base64", 422) from None
    n = int.from_bytes(blob[:4], "big")
    if blob[4:4 + n] != kind.encode():
        raise Refused("key: the key's own type is not the one the line names", 422)
    key = f"{kind} {b64}"
    with tempfile.TemporaryDirectory(prefix="gs-vault-key-") as d:
        f = Path(d) / "key.pub"
        f.write_text(key + "\n")
        r = _ssh_keygen("-l", "-E", "sha256", "-f", str(f))
    out = r.stdout.decode(errors="replace").split()
    if r.returncode != 0 or len(out) < 2 or not out[0].isdigit() or out[1] != fingerprint(key):
        raise Refused("key: ssh-keygen does not read this as a public key", 422)
    if kind == "ssh-rsa" and int(out[0]) < 3072:
        raise Refused("key: an RSA key below 3072 bits is not taken; ssh-keygen -t ed25519 makes a good one", 422)
    return key


def get(fleet: str, name: str) -> dict | None:
    if not store.good_unit_name(name):
        return None
    f = people_dir(fleet) / f"{name}.json"
    return json.loads(f.read_text()) if f.exists() else None


def everyone(fleet: str) -> list[dict]:
    d = people_dir(fleet)
    return [json.loads(f.read_text()) for f in sorted(d.glob("*.json"))] if d.is_dir() else []


def named_like(fleet: str, name: str) -> str | None:
    """The listed person whose name is this one but for capitals: "Ada" and "ada" are not two people."""
    low = name.lower() if isinstance(name, str) else ""
    return next((p["name"] for p in everyone(fleet) if p["name"].lower() == low), None)


def unit_named_like(fleet: str, name: str) -> str | None:
    low = name.lower()
    return next((u["unit"] for u in store.units(fleet) if str(u.get("unit", "")).lower() == low), None)


def owner_of(fleet: str, key: str) -> str | None:
    """Whose key this is. One key is one person's."""
    fp = fingerprint(key)
    for p in everyone(fleet):
        if any(k["fingerprint"] == fp for k in p["keys"]):
            return p["name"]
    return None


def _roles(roles) -> list[str]:
    roles = sorted(set(roles or ()))
    if not roles or any(r not in ROLES for r in roles):
        raise Refused(f"roles: at least one of {', '.join(ROLES)}", 422)
    return roles


def _write(fleet: str, person: dict) -> None:
    d = people_dir(fleet)
    d.mkdir(mode=0o700, exist_ok=True)
    store.write_atomic(d / f"{person['name']}.json", (json.dumps(person, indent=1, sort_keys=True) + "\n").encode())


TOOL_ROLES = ["release"]
MAX_NAMES = 8
_NAME_PATTERN = re.compile(r"(?:[A-Za-z0-9._+*?-]|\[[A-Za-z0-9-]{1,20}\])+")    # globs: * ? and [a-z0-9]


def name_patterns(names) -> list[str]:
    """The update names a build tool may sign, as globs (*, ? and a range such as [0-9]). Each begins with three
    characters that are no wildcard (a prefix, as 'ivx-*'), so that '*' or '*-*-*' cannot stand for nearly all."""
    names = sorted(set(names or ()))
    if not names or len(names) > MAX_NAMES:
        raise Refused(f"names: one to {MAX_NAMES} patterns of the update names the tool may sign, as 'ivx-*'", 422)
    for n in names:
        if not isinstance(n, str) or len(n) > 100 or not _NAME_PATTERN.fullmatch(n):
            raise Refused(f"names: {n!r} is no pattern of an update's name (letters, digits, . _ + - and * ? [0-9])", 422)
        if len(re.match(r"[^*?\[]*", n).group(0)) < 3:
            raise Refused(f"names: {n!r} would match too many names: begin with three characters that are no "
                          "wildcard, as 'ivx-*'", 422)
    return names


def may_sign(person: dict | None, artifact: str) -> bool:
    """Whether a build tool may sign an update of this name. A person may sign any name; a tool listed without
    patterns signs nothing."""
    import fnmatch
    if not is_tool(person):
        return True
    return any(fnmatch.fnmatchcase(artifact, p) for p in person.get("names") or ())


def is_tool(person: dict | None) -> bool:
    return bool(person and person.get("tool"))


def add(fleet: str, name: str, roles, key_line: str, *, another_key: bool = False, tool: bool = False,
        names=None) -> dict:
    """A new person with their first key; or, with `another_key`, a further key of a person who is listed
    (a hardware key and its spare), which changes nothing else of theirs. With `tool`, a build tool's release
    identity: the role release only (the caller has checked the fleet's kind)."""
    from . import certs                      # (certs imports nothing of this module)
    if not certs.well_formed(name):
        raise Refused("name: letters, digits, . _ - (max 63), no dot at the end and no empty label", 422)
    if certs.reserved_name(name):
        raise Refused("name: a reserved name of the fleet is no person's")
    if unit_named_like(fleet, name) is not None:
        raise Refused(f"name: {unit_named_like(fleet, name)!r} is a unit in this fleet's register; a person has "
                      "a name of their own")
    if named_like(fleet, name) not in (None, name):
        raise Refused(f"name: {named_like(fleet, name)!r} is listed, and differs from this one only by capitals")
    key = parse_key(key_line)
    whose = owner_of(fleet, key)
    if whose is not None:
        raise Refused(f"this key is listed already, for {whose!r}: one key is one person's")
    person = get(fleet, name)
    entry = {"key": key, "fingerprint": fingerprint(key), "added": store.now().isoformat()}
    if tool and (another_key or sorted(set(roles or ())) != TOOL_ROLES):
        raise Refused("a build tool holds the role release and nothing else, with one key", 422)
    patterns = name_patterns(names) if tool else None
    if names and not tool:
        raise Refused("names: only a build tool is limited to update names; a person signs what they approve", 422)
    if another_key:
        if person is None:
            raise Refused(f"{name!r} is not listed: a further key is for a person who is", 404)
        if is_tool(person):
            raise Refused(f"{name!r} is a build tool: it has one key (tool-remove, then tool-add with the new one)")
        if roles:
            raise Refused("a further key changes no roles: leave --role out (vaultctl person-roles sets them)", 422)
        if len(person["keys"]) >= MAX_KEYS:
            raise Refused(f"{name!r} has {MAX_KEYS} keys already: remove one first")
        person["keys"].append(entry)
    else:
        if person is not None:
            raise Refused(f"{name!r} is listed already: a further key is --another-key, other roles "
                          "vaultctl person-roles", 409)
        person = {"name": name, "roles": _roles(roles), "keys": [entry], "added": entry["added"]}
        if tool:
            person["tool"] = True
            person["names"] = patterns
    _write(fleet, person)
    return person


def set_roles(fleet: str, name: str, roles) -> dict:
    person = get(fleet, name)
    if person is None:
        raise Refused(f"{name!r} is not listed", 404)
    if is_tool(person):
        raise Refused(f"{name!r} is a build tool: it holds the role release and nothing else")
    person["roles"] = _roles(roles)
    _write(fleet, person)
    return person


def set_names(fleet: str, name: str, names) -> dict:
    person = get(fleet, name)
    if person is None:
        raise Refused(f"{name!r} is not listed", 404)
    if not is_tool(person):
        raise Refused(f"{name!r} is a person: only a build tool is limited to update names", 422)
    person["names"] = name_patterns(names)
    _write(fleet, person)
    return person


def remove(fleet: str, name: str, key_fingerprint: str = "", *, tool: bool = False) -> dict:
    """The person, or one of their keys. From then on that key obtains nothing; a certificate given before
    lasts until it ends (at most 7 days) unless it is struck. With `tool`: a build tool, whole."""
    person = get(fleet, name)
    if person is None:
        raise Refused(f"{name!r} is not listed", 404)
    if is_tool(person) != tool:
        raise Refused(f"{name!r} is a build tool: vaultctl tool-remove" if is_tool(person) else
                      f"{name!r} is a person, not a build tool: vaultctl person-remove")
    f = people_dir(fleet) / f"{name}.json"
    if key_fingerprint:
        keys = [k for k in person["keys"] if k["fingerprint"] != key_fingerprint]
        if len(keys) == len(person["keys"]):
            raise Refused(f"{name!r} has no key with that fingerprint", 404)
        if not keys:
            raise Refused(f"that is the last key of {name!r}: remove the person (no --key)")
        person["keys"] = keys
        _write(fleet, person)
        return person
    f.unlink()
    store.sync_dir(f.parent)
    return person


def signed_by(person: dict | None, name: str, namespace: str, text: bytes, signature: str) -> str | None:
    """The fingerprint of the listed key of `person` that signed exactly `text` for `namespace`, or None.
    For nobody (a name that is not listed) the same work is done against a key of nobody."""
    if not isinstance(signature, str) or len(signature) > MAX_SIGNATURE_CHARS or not _SIG_RE.fullmatch(signature):
        raise Refused("signature: the armoured text that ssh-keygen -Y sign writes", 422)
    keys = [k["key"] for k in person["keys"]] if person else [NOBODY]
    good = None
    with tempfile.TemporaryDirectory(prefix="gs-vault-sig-") as d:
        sig = Path(d) / "request.sig"
        sig.write_text(signature if signature.endswith("\n") else signature + "\n")
        for i, key in enumerate(keys):
            allowed = Path(d) / f"allowed-{i}"
            allowed.write_text(f'{name} namespaces="{namespace}" {key}\n')
            r = _ssh_keygen("-Y", "verify", "-f", str(allowed), "-I", name, "-n", namespace, "-s", str(sig), stdin=text)
            if r.returncode == 0 and person and good is None:
                good = fingerprint(key)
    return good
