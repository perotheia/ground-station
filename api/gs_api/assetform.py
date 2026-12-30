"""The form of an asset: what asset.json says, how an asset is named, and what kinds there are (docs/depot.md).

THE ONE DEFINITION. It is kept in theia-depot (gs_depot/form.py); the ground station's gs-api, which writes the assets, has
the same file as api/gs_api/assetform.py, byte for byte: change it here, copy it there. The tests of both repositories
compare the two. It needs nothing but Python's own library.

KINDS is one table: a new kind is a row and its `read`. A row says how the signed file of such an asset is called, of which
update type it is, for which machines it can be, and what of `about` (the kind's own words, which a car shows before it
loads anything) the station can hold against the signed file. What the station cannot check there is an operator's word;
the car reads what counts from the signed file itself.
"""
from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable
from dataclasses import dataclass


class Wrong(ValueError):
    """Not such an asset, with the reason for the operator."""


@dataclass(frozen=True)
class Signed:
    """What the signed file says of itself, the fleet's signature being checked already."""
    artifact: str
    type: str
    meta: dict                      # its meta-data
    small: dict[str, bytes]         # of its payload: the files a kind asked for


@dataclass(frozen=True)
class Kind:
    artifact: Callable[[str, str], str]         # (name, version) -> the name in the signed file's header
    type: str                                   # the update type, which is also the module that lays it in the car
    name: str
    version: str                                # numbers in an order (order_of), whatever stands between them
    machines: tuple[str, ...]
    wants: str                                  # the payload's file that `read` looks into
    source: bool                                # must it say from which commit it was built?
    # (what is stored, the signed file) -> what the blob must be ({file, size, sha256}), or None: there is no blob
    read: Callable[[dict, Signed], dict | None]


def order_of(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"[0-9]+", version))


def _fields(what: str, of: object, must: dict, may: dict = {}) -> dict:
    """Exactly these fields, each as its rule says."""
    if not isinstance(of, dict):
        raise Wrong(f"{what} is no JSON object")
    if left := sorted(set(must) - set(of)):
        raise Wrong(f"{what} has no {', '.join(left)}")
    for key, value in of.items():
        rule = must.get(key) or may.get(key)
        if rule is None:
            raise Wrong(f"{what}: {key!r} is not known there")
        if not rule(value):
            raise Wrong(f"{what}: {key} is not as it must be: {json.dumps(value)[:80]}")
    return of


def _is(pattern: str):
    return lambda v: isinstance(v, str) and re.fullmatch(pattern, v) is not None


def _words(most: int):
    """For a person: something, of so many bytes, and no control character."""
    return lambda v: isinstance(v, str) and 0 < len(v.encode()) <= most and not re.search(r"[\x00-\x1f\x7f]", v)


def _list(pattern: str, least: int = 0, most: int = 32):
    return lambda v: isinstance(v, list) and least <= len(v) <= most and all(_is(pattern)(x) for x in v)


def _bool(v) -> bool:
    return isinstance(v, bool)


def _count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 < v <= 1 << 40


def _picture(v) -> bool:
    """A WebP of at most 16 KiB, base64. That it is a still one of 128 x 128 the car looks at itself."""
    try:
        data = base64.b64decode(v, validate=True) if isinstance(v, str) and len(v) <= 24 << 10 else b""
    except ValueError:
        return False
    return 30 <= len(data) <= 16 << 10 and data[:4] + data[8:12] == b"RIFFWEBP"


# ---- plugin: the package as it is, ivx-plugin-NAME-VERSION ---------------------------------------------------------

def _plugin(asset: dict, signed: Signed) -> None:
    about = _fields("about", asset["about"], {
        "description": _words(199), "category": _is(r"(?=.{1,47}\Z)[a-z][a-z0-9-]*(/[a-z][a-z0-9-]*)?"), "removable": _bool,
        "needs": _list(r"[a-z][a-z0-9-]{0,63}/[0-9]{1,4}"), "services": _list(r"[a-z][a-z0-9-]{0,63}"),
    }, {
        "title": _words(63), "preinstalled": _bool, "avatar": _picture, "interface": _is(r"[0-9a-f]{16}"),
        "qt": _is(r"[0-9]{1,3}(\.[0-9]{1,3}){1,2}"), "keys": _list(r"[a-z][a-z0-9_]{0,30}(\.[a-z][a-z0-9_]{0,30}){0,3}", 1),
    })
    if (asset["machine"] == "any") != ("interface" not in about) or (asset["machine"] == "any") != ("qt" not in about):
        raise Wrong("about: a plugin for one machine says its interface and its qt, one for any machine (files alone) says neither")
    for key, said in (("machine", asset["machine"]), ("interface", about.get("interface")), ("qt", about.get("qt"))):
        if signed.meta.get(key) != said:
            raise Wrong(f"{key}: the signed file says {signed.meta.get(key)!r}, and here it is {said!r}")
    first = signed.small.get("bundle", b"").decode(errors="replace").split("\n")[0]
    if first != f"plugin {asset['name']} {asset['version']}":
        raise Wrong(f"the package's own list begins with {first[:80]!r}, not with this plugin and version")


# ---- map: a small signed file that names one package of a map, or of a search for maps, which is the blob -----------

MAP_ENTRY = {
    "region": _is(r"(?=.{1,31}\Z)[a-z][a-z0-9_]*(-[a-z0-9_]+)*"), "name": _words(47), "version": _is(r"[0-9][0-9-.]{0,22}"),
    "size": _count, "unpacked": _count, "sha256": _is(r"[0-9a-f]{64}"), "file": _is(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"),
    "attribution": _words(95)}
FITS = {"fits": _list(r"[0-9][0-9A-Za-z.-]{0,22}", 1, 16)}


def map_about(maps_json: bytes) -> tuple[str, dict, dict]:
    """(the asset's name, its `about`, the one entry) of a small signed file's maps.json: {"schema": 2, "maps": [..],
    "searches": [..]}, one entry in all, with the fields that today's list has for it."""
    try:
        said = json.loads(maps_json)
    except ValueError:
        raise Wrong("maps.json is no JSON") from None
    _fields("maps.json", said, {"schema": lambda v: v == 2 and _count(v), "maps": lambda v: isinstance(v, list),
                                "searches": lambda v: isinstance(v, list)})
    if len(said["maps"]) + len(said["searches"]) != 1:
        raise Wrong("maps.json names ONE map or ONE search")
    if said["maps"]:
        part, entry = "map", _fields("the map", said["maps"][0], MAP_ENTRY)
    else:
        part, entry = "search", _fields("the search", said["searches"][0], {**MAP_ENTRY, **FITS})
    if entry["region"].endswith("-search"):
        raise Wrong("a region's name does not end with -search: that is what its search is called")
    about = {"part": part, **{k: v for k, v in entry.items() if k not in ("version", "size", "sha256", "file")}}
    return entry["region"] + ("-search" if part == "search" else ""), about, entry


def _map(asset: dict, signed: Signed) -> dict:
    name, about, entry = map_about(signed.small.get("maps.json", b""))
    if (name, entry["version"]) != (asset["name"], asset["version"]):
        raise Wrong(f"the signed file is of {name} {entry['version']}, and here it is {asset['name']} {asset['version']}")
    if asset["about"] != about:
        raise Wrong("about is not what the signed file says of this map")
    return {k: entry[k] for k in ("file", "size", "sha256")}


KINDS: dict[str, Kind] = {
    "plugin": Kind(artifact=lambda name, version: f"ivx-plugin-{name}-{version}", type="ivx-plugin",
                   name=r"[a-z][a-z0-9-]{0,47}", version=r"[0-9]{1,6}(\.[0-9]{1,6}){2}", machines=("x86_64", "aarch64", "any"),
                   wants="bundle", source=True, read=_plugin),
    # the digits of its date, then its name: a car from before the depot takes a list of maps-20<digits> alone, so not this
    "map": Kind(artifact=lambda name, version: f"maps-{re.sub('[^0-9]', '', version)}-{name}", type="ivx-maps",
                name=r"[a-z][a-z0-9_-]{0,47}", version=r"20[0-9]{2}-[0-9]{2}-[0-9]{2}(\.[0-9]{1,2})?", machines=("any",),
                wants="maps.json", source=False, read=_map),
}


# ---- the asset ----------------------------------------------------------------------------------------------------------

SCHEMA = 1
PLACE = ("kind", "name", "version", "machine")          # in this order: the asset's place under its fleet, in the store too
STATES = ("stored", "trial", "released", "withdrawn")   # it begins as `stored`, and is never that again
NOT_THE_CARS = ("units", "by", "history")               # who else tries it, and who decided: not a car's business
REPOSITORY = r"(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}"
COMMIT = r"[0-9a-f]{40}([0-9a-f]{24})?"


def kind_of(kind: object) -> Kind:
    if not isinstance(kind, str) or kind not in KINDS:
        raise Wrong(f"the depot has no kind {str(kind)[:40]!r}, only {', '.join(KINDS)}")
    return KINDS[kind]


def named(kind: object, name: object, version: object, machine: object) -> Kind:
    """Each word as its kind has it: to be asked before a word is a part of any key."""
    k = kind_of(kind)
    for what, word, rule in (("name", name, k.name), ("version", version, k.version)):
        if not isinstance(word, str) or not re.fullmatch(rule, word):
            raise Wrong(f"{str(word)[:80]!r} is no {what} of a {kind}")
    if machine not in k.machines:
        raise Wrong(f"a {kind} is for {' or '.join(k.machines)}, not for {str(machine)[:40]!r}")
    return k


def place(asset: dict) -> str:
    return "/".join(asset[k] for k in PLACE)


def said(of: object) -> dict:
    """What somebody says of an asset to be stored: its place, its `about` (`read` holds that against the signed file) and
    its source."""
    if not isinstance(of, dict) or (set(of) - {*PLACE, "about", "source"}):
        raise Wrong(f"an asset is said with {', '.join(PLACE)}, about and source, and nothing else")
    kind, source = named(*(of.get(k) for k in PLACE)), of.get("source")
    if source is None and kind.source:
        raise Wrong(f"from which commit is it? A {of['kind']} says its source: {{repository, commit}}")
    if source is not None:
        _fields("source", source, {"repository": _is(REPOSITORY), "commit": _is(COMMIT)})
    return {**{k: of[k] for k in PLACE}, "about": of.get("about"), "source": source}


def signed_file(asset: dict) -> str:
    """The name under which the signed file lies in the depot."""
    kind = KINDS[asset["kind"]]
    return kind.artifact(asset["name"], asset["version"]) + ("" if kind.machines == ("any",) else f".{asset['machine']}") + ".mender"


def new(fleet: str, of: dict, signed: dict, blob: dict | None, at: str, by: dict, older: bool = False) -> dict:
    """asset.json, as it begins. `of`: from said(). `signed`: {file, artifact, size, sha256, manifest_sha256} and `blob`:
    {file, size, sha256}, by the station's own count. `by`: {name, role}."""
    return {"schema": SCHEMA, "fleet": fleet, **of, "signed": signed, "blob": blob, "state": "stored", "units": [], "remove": False,
            "stored_at": at, "by": by, "history": [{"at": at, "by": by, "state": "stored", **({"older": True} if older else {})}]}


def with_state(asset: dict, state: str, units: list[str], remove: bool, at: str, by: dict) -> dict:
    if state not in STATES[1:]:
        raise Wrong(f"a state is {', '.join(STATES[1:])}")
    if (state == "trial") != bool(units):
        raise Wrong("trial: for which units?" if state == "trial" else "units belong to the state trial alone")
    if remove and state != "withdrawn":
        raise Wrong("remove takes an asset out of the cars: only with the state withdrawn")
    if remove and asset["about"].get("removable") is False:
        raise Wrong(f"{asset['name']} is a part of the car (removable: false): it is taken out of no car")
    return {**asset, "state": state, "units": sorted(set(units)), "remove": remove,
            "history": [*asset["history"], {"at": at, "by": by, "state": state, **({"remove": True} if remove else {})}]}


def offered(asset: dict, unit: str) -> bool:
    return asset.get("state") == "released" or (asset.get("state") == "trial" and unit in (asset.get("units") or []))


def to_be_removed(asset: dict) -> bool:
    """Not offered, but said: the only word on which a car takes a thing out (that it is missing means nothing)."""
    return asset.get("state") == "withdrawn" and asset.get("remove") is True


def for_a_car(asset: dict) -> dict:
    return {k: v for k, v in asset.items() if k not in NOT_THE_CARS}
