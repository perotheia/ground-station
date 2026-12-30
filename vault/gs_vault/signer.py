"""What the signer gives, and to whom (security model, section 3: the table and rules A1 to A9).

A request that asks for a signature proves itself: a small JSON text with `purpose`, `fleet`, `time`, `nonce`
and the purpose's own fields, and a signature over exactly that text by the caller's own key. Who carried it
here (the API, the page, a tool) is not asked and not believed. The fleet owner's deeds are the functions that
vaultctl calls at the host; no route reaches them.
"""
from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from . import certs, mender, people, register, store
from .store import AT_THE_HOST, Refused

FRESH_S = 300          # a signed request is taken for five minutes
AHEAD_S = 60           # and from a clock that is up to a minute ahead
SERVICE_DAYS = 90      # a service's or a station's own certificate
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
HOST_ROLES = ("gs", "station")
KINDS = ("development", "production")             # a fleet's kind, fixed when it is made (Security-Model A4)
NO_KIND = ("this fleet has no kind: production's rules apply to it (no build tool). Set it once: "
           "vaultctl fleet-kind FLEET development|production")
PERSON_DAYS = {"operator": 7, "service": 1}      # a person's certificate, by its one role
PERSON_PURPOSE = "person-certificate"
MAX_TEXT = 8192                                  # a signed text is small: a request, not a file
RELEASE_PURPOSE = "release-signature"
MAX_MANIFEST = 65536                             # an update's manifest: a line for each of its parts
MAX_HEADER = 65536                               # an update's header.tar.gz (its info, type and state scripts)
MAX_VERSION = 4096                               # an update's version file (a line of JSON)
_MANIFEST_LINE = re.compile(r"[0-9a-f]{64}  [^\x00-\x1f\x7f]{1,512}")
_ARTIFACT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,199}")
OLD_CA_KEY, OLD_CA_CERT = "ca.key", "ca.crt"
OLD_RELEASE_KEY, OLD_RELEASE_PUB = "artifact-signing-key.pem", "artifact-verify-key.pem"
OLD_ISSUED = "issued.jsonl"            # the signer from before wrote a line per certificate here (public things)
MOVED_NOTE = "MOVED-TO-THE-SECURITY-VAULT.txt"
NO_PEOPLE = ("nobody is listed for this fleet, so nobody gets a certificate for the page: list the first "
             "person at the host (vaultctl person-add FLEET NAME --role operator < their-key.pub)")
TWO_PLACES = "this fleet's keys are in two places: finish the move (vaultctl move-in FLEET --finish)"


# ---- a request that proves itself ----------------------------------------------------------------------

def signed_text(text: bytes, purpose: str, fleet: str, fresh_s: int = FRESH_S) -> dict:
    """The fields of a signed text, after the checks that need no key: it is for this purpose and this
    fleet, and it is fresh. The nonce is taken by store.once() when the signature has been checked."""
    try:
        f = json.loads(text.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("the signed text is not JSON", 422) from None
    if not isinstance(f, dict):
        raise Refused("the signed text is not a JSON object", 422)
    if f.get("purpose") != purpose:
        raise Refused(f"this request was signed for another purpose, not for {purpose!r}")
    if f.get("fleet") != fleet:
        raise Refused("this request was signed for another fleet")
    t, nonce = f.get("time"), f.get("nonce")
    if not isinstance(t, int) or isinstance(t, bool):
        raise Refused("time: seconds since 1970, a whole number", 422)
    if not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
        raise Refused("nonce: 16 to 64 letters, digits, - or _", 422)
    now = time.time()
    if t > now + AHEAD_S or t < now - fresh_s:
        raise Refused(f"this request is not fresh (it is taken for {fresh_s} s after its time)")
    return f


def _b64(s: str, what: str) -> bytes:
    try:
        return base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError, TypeError):
        raise Refused(f"{what}: not base64", 422) from None


def struck(fleet: str) -> set[int]:
    """Serials of certificates that the fleet owner struck: one hexadecimal number a line, in any form that
    openssl or a person writes it (1a2b, 0x1A2B, 1A:2B, with noughts in front), then free words. They are
    compared as NUMBERS. A line that is no number is not passed over: nobody is let in until it is mended,
    because a strike that silently strikes nothing is the worse fault."""
    f = store.fleet_dir(fleet) / "register" / "struck"
    out: set[int] = set()
    for line in (f.read_text().splitlines() if f.exists() else []):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        word = line.split()[0].replace(":", "").lower().removeprefix("0x")
        if not re.fullmatch(r"[0-9a-f]+", word):
            raise Refused(f"the list of struck certificates of the fleet {fleet!r} has a line that is no serial "
                          f"number ({line.strip()[:20]!r}): nobody is let in until the fleet owner mends it", 503)
        out.add(int(word, 16))
    return out


def check_certificate(fleet: str, cert_pem: str) -> tuple[x509.Certificate, dict]:
    """Whose certificate this is: one that THIS fleet's CA signed, in its time, not struck. The fleet of a
    certificate is the CA that signed it, shown by the signature; nothing written in it is believed for that."""
    try:
        cert = x509.load_pem_x509_certificate(cert_pem.encode())
    except Exception:  # noqa: BLE001
        raise Refused("not a PEM certificate", 422) from None
    if not certs.signed_by(cert, certs.public_ca(fleet)):
        raise Refused(f"not a certificate of the fleet {fleet!r}")
    now = store.now()
    if not cert.not_valid_before_utc <= now <= cert.not_valid_after_utc:
        raise Refused("the certificate is not in its time")
    if cert.serial_number in struck(fleet):
        raise Refused("the certificate is struck")
    role, name = certs.role_of(cert)
    if not role or not name:
        raise Refused("the certificate names no role")
    if role == "rig":
        register.active(fleet, name)                # a board's certificate holds only while its unit is active
    return cert, {"fleet": fleet, "name": name, "role": role, "serial": certs.serial_hex(cert)}


def check(fleet: str, cert_pem: str, roles: tuple[str, ...] = ()) -> dict:
    """For the page, before every call it lets through: fleet, name and role that the caller's certificate
    proves. `roles`: the roles this place of the page is for; another role is refused here."""
    who = check_certificate(fleet, cert_pem)[1]
    if roles and who["role"] not in roles:
        raise Refused(f"this place is for the role(s) {', '.join(roles)}; the certificate's role is {who['role']!r}")
    return who


def _proved_by_certificate(fleet: str, purpose: str, text: bytes, signature_b64: str, cert_pem: str,
                           fresh_s: int = FRESH_S) -> tuple[x509.Certificate, dict, dict]:
    cert, who = check_certificate(fleet, cert_pem)
    fields = signed_text(text, purpose, fleet, fresh_s)
    if not certs.verify_signature(cert.public_key(), _b64(signature_b64, "signature"), text):
        raise Refused("the signature is not this certificate's over this text")
    store.once(fleet, fields["nonce"], fresh_s + AHEAD_S)
    return cert, who, fields


def _logged(what: str):
    """Every signature given leaves a line, and every refusal one with its reason (when the fleet exists)."""
    def wrap(fn):
        def run(fleet: str, *a, **kw):
            try:
                return fn(fleet, *a, **kw)
            except Refused as e:
                try:
                    store.log(fleet, what, kw.get("_for", "unknown"), False, e.reason)
                except Refused:
                    pass                       # no such fleet: there is no log to write to
                raise
        run.__name__, run.__doc__ = fn.__name__, fn.__doc__
        return run
    return wrap


# ---- what a caller may receive -------------------------------------------------------------------------

@_logged("renew a service's or a station's own certificate")
def renew(fleet: str, text: bytes, signature_b64: str, cert_pem: str, **_kw) -> dict:
    """A service of the ground station (`gs`) or a station (`station`) gets its own certificate again for a
    request signed with its current one: same name, same role, not struck. The first is the fleet owner's."""
    cert, who, f = _proved_by_certificate(fleet, "renew", text, signature_b64, cert_pem)
    if who["role"] not in HOST_ROLES:
        raise Refused(f"a renewal is for a service's or a station's certificate, not for the role {who['role']!r}")
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    if x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH not in eku:
        raise Refused("a door's certificate is made at the host (vaultctl web-cert), not renewed by a request")
    csr = f.get("csr_pem")
    if not isinstance(csr, str):
        raise Refused("csr_pem: the certificate request, in the signed text", 422)
    out = certs.issue(fleet, who["name"], who["role"], csr, days=SERVICE_DAYS)
    store.log(fleet, "renew a service's or a station's own certificate", f"{who['role']} {who['name']}", True,
              device_id=who["name"], role=who["role"], serial=out["serial"], former=who["serial"],
              not_before=out["not_before"], not_after=out["not_after"])
    return out


def ssh_namespace(purpose: str) -> str:
    """A person signs for ONE purpose: it is in the signed text and in the SSH signature's namespace."""
    return f"theia-vault-{purpose}"


def _proved_by_a_listed_key(fleet: str, purpose: str, text: bytes, signature: str) -> tuple[dict, str, dict]:
    """A person's request: the text is for this purpose and fleet and fresh, a key listed for the name it
    gives signed exactly this text for this purpose, and it passes once. Answers the person, the key's
    fingerprint and the text's fields. A name that is not listed and a key that is not theirs get one and
    the same answer."""
    if len(text) > MAX_TEXT:
        raise Refused("the signed text is too long", 413)
    f = signed_text(text, purpose, fleet)
    name = f.get("name")
    if not isinstance(name, str) or not store.good_unit_name(name):
        raise Refused("name: the person's name as the fleet owner listed it", 422)
    person = people.get(fleet, name)
    key = people.signed_by(person, name, ssh_namespace(purpose), text, signature)
    if person is None or key is None:
        raise Refused("no key that is listed for this name in this fleet signed this request")
    store.once(fleet, f["nonce"], FRESH_S + AHEAD_S)
    return person, key, f


def person_certificate(fleet: str, text: bytes, signature: str) -> dict:
    """A person's own certificate, for a request signed with a key the fleet owner listed for them: their
    name, ONE role (the one asked for, operator when none is named, and only if it is listed for them),
    7 days as operator and 1 day as service, a caller's only. The role release gives no certificate."""
    what, who = "a person's certificate", "unknown"
    try:
        person, key, f = _proved_by_a_listed_key(fleet, PERSON_PURPOSE, text, signature)
        name, role, csr = person["name"], f.get("role", "operator"), f.get("csr_pem")
        who = name
        if not isinstance(role, str):
            raise Refused(f"role: one of {', '.join(PERSON_DAYS)} (operator when none is named)", 422)
        if people.is_tool(person):
            raise Refused(f"{name!r} is a build tool: a tool gets no certificate")
        if role == "release" or not set(person["roles"]) & set(PERSON_DAYS):
            raise Refused("the role release gives no certificate: it is proved for each release by the listed key")
        if role not in PERSON_DAYS:
            raise Refused(f"role: one of {', '.join(PERSON_DAYS)} (operator when none is named)", 422)
        if role not in person["roles"]:
            raise Refused(f"the role {role!r} is not listed for {name!r}")
        if certs.reserved_name(name) or people.unit_named_like(fleet, name) is not None:
            raise Refused(f"{name!r} is a name of the fleet's own or a unit's: no person's certificate carries it")
        if not isinstance(csr, str):
            raise Refused("csr_pem: the certificate request, in the signed text", 422)
        out = certs.issue(fleet, name, role, csr, days=PERSON_DAYS[role])
    except Refused as e:
        try:
            store.log(fleet, what, who, False, e.reason)
        except Refused:
            pass                                   # no such fleet: there is no log to write to
        raise
    store.log(fleet, what, f"{role} {name}", True, device_id=name, role=role, serial=out["serial"], ssh_key=key,
              not_before=out["not_before"], not_after=out["not_after"])
    return {**out, "name": name}


def a_manifest(manifest: bytes) -> None:
    """What the release key signs is an update's manifest and nothing else: lines of a SHA-256 and a part's
    name, as the update tool writes them, with the two parts every update has."""
    if not manifest or len(manifest) > MAX_MANIFEST:
        raise Refused("manifest: the update's manifest file, at most 64 KiB", 413 if manifest else 422)
    try:
        lines = manifest.decode("ascii").split("\n")
    except UnicodeDecodeError:
        raise Refused("manifest: not an update's manifest", 422) from None
    if lines[-1] != "" or not all(_MANIFEST_LINE.fullmatch(x) for x in lines[:-1]):
        raise Refused("manifest: not an update's manifest (a checksum and a name a line)", 422)
    names = [x[66:] for x in lines[:-1]]
    if len(set(names)) != len(names) or not {"version", "header.tar.gz"} <= set(names):
        raise Refused("manifest: not an update's manifest (version and header.tar.gz, each part once)", 422)


def release_public_key(fleet: str) -> dict:
    """The public half of the fleet's release key: what a board checks an update with."""
    f = store.fleet_dir(fleet) / "release" / "release.pub"
    if not f.exists():
        raise Refused(f"the fleet {fleet!r} has no release key", 404)
    pem = f.read_bytes()
    pub = serialization.load_pem_public_key(pem)
    out = {"fleet": fleet, "public_key_pem": pem.decode(), "key_sha256": certs.key_checksum(pub),
           "algorithm": "rsa-pkcs1v15-sha256" if isinstance(pub, rsa.RSAPublicKey) else "ecdsa-p256-sha256",
           "spare": store.state(fleet).get("spare", "none"), "spare_public_key_pem": "", "spare_key_sha256": ""}
    # The spare's PUBLIC half lies in the vault; its private half is in the spare vault, which the signer
    # never opens (gs_vault/spare.py). Both public halves are what a board is given to trust.
    s = f.with_name("spare.pub")
    if s.exists():
        out["spare_public_key_pem"] = s.read_text()
        out["spare_key_sha256"] = certs.key_checksum(serialization.load_pem_public_key(s.read_bytes()))
    return out


def the_headers_name(manifest: bytes, header: bytes) -> str:
    """The update's real name: from its header.tar.gz, which must be the one the manifest lists."""
    import hashlib
    import io
    import tarfile
    if not header or len(header) > MAX_HEADER:
        raise Refused("header: the update's header.tar.gz, at most 64 KiB", 413 if header else 422)
    want = next((x[:64] for x in manifest.decode("ascii").split("\n") if x[66:] == "header.tar.gz"), "")
    if hashlib.sha256(header).hexdigest() != want:
        raise Refused("the header is not the one the manifest lists")
    # read here: the signer has no part of the module that reads or writes whole update files
    try:
        with tarfile.open(fileobj=io.BytesIO(header), mode="r:gz") as h:
            m = h.getmember("header-info")
            if not m.isfile() or m.size > MAX_HEADER:
                raise ValueError("header-info")
            info = json.load(h.extractfile(m))
        name = (info.get("artifact_provides") or {}).get("artifact_name") or info.get("artifact_name") or ""
    except (tarfile.TarError, OSError, EOFError, KeyError, AttributeError, TypeError, ValueError):
        raise Refused("header: not an update's header (header-info in header.tar.gz)", 422) from None
    if not isinstance(name, str) or not name:
        raise Refused("header: it names no update (artifact_name)", 422)
    return name


def the_listed_part(manifest: bytes, name: str, blob: bytes, limit: int) -> None:
    """A part of the update that the signer is given (version, header.tar.gz) must be the one the manifest lists."""
    if not blob or len(blob) > limit:
        raise Refused(f"{name}: the update's {name}, at most {limit // 1024} KiB", 413 if blob else 422)
    want = next((x[:64] for x in manifest.decode("ascii").split("\n") if x[66:] == name), "")
    if hashlib.sha256(blob).hexdigest() != want:
        raise Refused(f"the {name} is not the one the manifest lists")


def release_signature(fleet: str, text: bytes, signature: str, manifest: bytes, header: bytes = b"",
                      version: bytes = b"") -> dict:
    """The fleet's release key signs an update's manifest, for a person with the role release who signed
    exactly this manifest's checksum, for this fleet and this update's name, with their listed SSH key.
    For nobody else: no key of the ground station, no service's or station's certificate, no door.
    The update tool signs it (mender-artifact, on the update's skeleton: its version, manifest and header, which
    must be the manifest's own), openssl checks it with the public half, and the answer is the file manifest.sig."""
    what, who = "a release signature", "unknown"
    try:
        person, key, f = _proved_by_a_listed_key(fleet, RELEASE_PURPOSE, text, signature)
        who = ("tool " if people.is_tool(person) else "") + person["name"]
        if "release" not in person["roles"]:
            raise Refused(f"the role release is not listed for {who!r}")
        if people.is_tool(person) and fleet_kind(fleet) != "development":
            raise Refused(f"a build tool signs a release only in a development fleet; {fleet!r} is "
                          f"{fleet_kind(fleet) or 'of no kind (production rules)'}")
        artifact, want = f.get("artifact"), f.get("manifest_sha256")
        if not isinstance(artifact, str) or not _ARTIFACT_NAME.fullmatch(artifact):
            raise Refused("artifact: the update's name, in the signed text", 422)
        a_manifest(manifest)
        import hashlib
        if not isinstance(want, str) or hashlib.sha256(manifest).hexdigest() != want:
            raise Refused("the manifest is not the one whose checksum this person signed")
        # The name a board installs is the header's: its patterns are checked against that name and not only
        # against the name written. The header and the version file are the update's own (the manifest's lines).
        real = the_headers_name(manifest, header)
        if real != artifact:
            raise Refused(f"the update's header names it {real!r}, the signed text {artifact!r}")
        the_listed_part(manifest, "version", version, MAX_VERSION)
        if not people.may_sign(person, artifact):
            pats = person.get("names") or []
            raise Refused(f"the build tool {person['name']!r} may sign only updates named "
                          + (" or ".join(repr(x) for x in pats) if pats else "by patterns listed with it, and it has "
                             "none (vaultctl tool-names)") + f"; {artifact!r} is not one")
        kf = store.fleet_dir(fleet) / "release" / "release.key"
        if not kf.exists():
            raise Refused(f"the fleet {fleet!r} has no release key", 409)
        public = release_public_key(fleet)
        sig = mender.sign_manifest(kf, version, manifest, header)
        if not mender.holds(public["public_key_pem"].encode(), manifest, sig, public["algorithm"].startswith("ecdsa")):
            raise Refused("the update tool's signature does not verify with the fleet's public release key: "
                          "nothing is given", 500)
    except Refused as e:
        try:
            store.log(fleet, what, who, False, e.reason)
        except Refused:
            pass
        raise
    store.log(fleet, what, f"release {who}", True, artifact=artifact, manifest_sha256=want, ssh_key=key)
    return {**public, "artifact": artifact, "manifest_sha256": want, "signature": sig.decode().strip()}


# ---- an asset of the depot, stored or offered ------------------------------------------------------------
#
# Who holds the role release may, with their listed key and no certificate, also have what they signed stored in the
# fleet's depot and say who is offered it (the ground station's /asset-deed/*). The signer checks the request and answers WHO;
# it signs nothing and stores nothing. That the request is the one for what is then done (the files' checksums, the units, the
# version, the source) the API checks, which has the files (api/gs_api/routers/assetdeeds.py).
#
#   {"purpose": "asset-deed", "fleet", "time", "nonce", "name",
#    "deed": "store" | "state", "place": "KIND/NAME/VERSION/MACHINE", "artifact": the signed file's name,
#    "state", "units": [..],
#    and to store: "about_sha256", "signed": {"size", "sha256"}, "blob": {"size", "sha256"} or null, "older": bool}
DEED_PURPOSE = "asset-deed"
DEEDS = {  # what each deed may end in: for a person, and for a build tool
    "store": (("stored", "trial", "released"), ("stored", "trial")),
    "state": (("trial", "released", "withdrawn"), ("trial",))}
DEED_FIELDS = {"purpose", "fleet", "time", "nonce", "name", "deed", "place", "artifact", "state", "units"}
STORE_FIELDS = {"about_sha256", "signed", "blob", "older"}
DEED_UNITS = 64
_PLACE = re.compile(r"[a-z0-9]+/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/[A-Za-z0-9_]+")


def asset_deed(fleet: str, text: bytes, signature: str) -> dict:
    """Who asks for this deed at the depot, if they may do it. A build tool: in a development fleet, for the names listed
    with it, never further than a trial for units that are named, and never an older version. To take an asset out of the cars
    or to delete one is an operator's deed, with their certificate."""
    what, who = "a deed at the depot", "unknown"
    try:
        person, key, f = _proved_by_a_listed_key(fleet, DEED_PURPOSE, text, signature)
        tool = people.is_tool(person)
        who = ("tool " if tool else "") + person["name"]
        if "release" not in person["roles"]:
            raise Refused(f"the role release is not listed for {who!r}")
        if tool and fleet_kind(fleet) != "development":
            raise Refused(f"a build tool brings assets only to a development fleet; {fleet!r} is "
                          f"{fleet_kind(fleet) or 'of no kind (production rules)'}")
        deed, state, units, artifact, place = (f.get(k) for k in ("deed", "state", "units", "artifact", "place"))
        if deed not in DEEDS or set(f) != DEED_FIELDS | (STORE_FIELDS if deed == "store" else set()):
            raise Refused("deed: store or state, with exactly the fields that it has", 422)
        if not isinstance(artifact, str) or not _ARTIFACT_NAME.fullmatch(artifact) or not isinstance(place, str) \
                or not _PLACE.fullmatch(place):
            raise Refused("place, artifact: which asset, and its signed file's name", 422)
        if state not in DEEDS[deed][1 if tool else 0]:
            raise Refused(f"{'a build tool' if tool else 'the role release'} may {'store an asset as' if deed == 'store' else 'set an asset to'} "
                          f"{' or '.join(DEEDS[deed][1 if tool else 0])}, not {str(state)[:20]!r}")
        if not isinstance(units, list) or len(units) > DEED_UNITS or not all(store.good_unit_name(u) for u in units) \
                or bool(units) != (state == "trial"):
            raise Refused(f"units: for a trial the units by name, at most {DEED_UNITS}, and for nothing else", 422)
        if not isinstance(f.get("older", False), bool) or (tool and f.get("older")):
            raise Refused("older: true or false, and a build tool brings no older version")
        if not people.may_sign(person, artifact):
            raise Refused(f"the build tool {person['name']!r} may bring only what it may sign (vaultctl tool-names); "
                          f"{artifact!r} is not that")
    except Refused as e:
        try:
            store.log(fleet, what, who, False, e.reason)
        except Refused:
            pass
        raise
    store.log(fleet, what, f"release {who}", True, deed=deed, asset=place, state=state, ssh_key=key,
              **({"signed_sha256": str((f["signed"] or {}).get("sha256"))[:64]} if deed == "store" and isinstance(f["signed"], dict) else {}))
    return {"fleet": fleet, "name": person["name"], "role": "tool" if tool else "release"}


MAX_SIGNATURE = 4096                            # manifest.sig: base64 of an RSA-4096 or ECDSA signature


def artifact_signed(fleet: str, artifact: str, version: bytes, manifest: bytes, manifest_sig: bytes,
                    header: bytes) -> dict:
    """Is this update file signed by the fleet's release key, or by its spare? Asked by the station before it
    creates a deployment for a unit of a fleet that is not of kind development (revisor's ruling (a), 26 Dec).
    Given the head of the file only (version, manifest, manifest.sig, header.tar.gz): the signature covers the
    manifest, the manifest lists the checksum of every other part, and the unit checks its payload against it.
    The version and the header must be the manifest's own, and the header must name the update the update
    server lists (`artifact`). The answer says so; nothing is signed, written or logged here."""
    a_manifest(manifest)
    the_listed_part(manifest, "version", version, MAX_VERSION)
    real = the_headers_name(manifest, header)
    if real != artifact:
        raise Refused(f"the update file names itself {real!r}; the update server lists it as {artifact!r}", 422)
    if len(manifest_sig) > MAX_SIGNATURE:
        raise Refused(f"manifest.sig: at most {MAX_SIGNATURE} bytes", 413)
    public = release_public_key(fleet)
    by = ""
    if manifest_sig:
        for who, pem in (("release", public["public_key_pem"]), ("spare", public["spare_public_key_pem"])):
            if not pem:
                continue
            ecdsa = isinstance(serialization.load_pem_public_key(pem.encode()), ec.EllipticCurvePublicKey)
            if mender.holds(pem.encode(), manifest, manifest_sig, ecdsa):
                by = who
                break
    return {"fleet": fleet, "kind": fleet_kind(fleet), "artifact": artifact, "signed": bool(manifest_sig),
            "holds": bool(by), "by": by, "manifest_sha256": hashlib.sha256(manifest).hexdigest()}


# ---- provisioning is a station's deed --------------------------------------------------------------------
#
# A board gets its certificate for a STATION's signed run and for nothing else: no key, no door and no
# person's certificate buys one. The run is a text the station signs with its certificate's key:
#   {"purpose": "provision-run", "fleet": F, "time": T, "nonce": N, "units": [names], "worker": name}
# It is good for an hour and for the units it names. Unlike every other signed request it comes more than
# once (once for each unit, and again when a play that failed after the signing is repeated), so its nonce
# is not taken at the door. What "once" means for it is written into the unit's entry, in the register:
# the run gives a unit ONE key, and after a run was used for a unit, one that is not newer gives it nothing.
# Who carries the run here adds nothing to it; while the hour lasts the text is as good as the station's
# word for those units, so it travels as a secret and is never written into a log.

RUN_PURPOSE = "provision-run"
RUN_S = 3600                    # a run is taken for an hour after its time
RUN_UNITS = 64                  # and names so many units at most
BOARD = "a board's certificate for a station's run"
_WORKER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,62}")


def run_fleet(text: bytes) -> str:
    """The fleet a run names, read before anything is checked: only to know whose CA is asked. The text is
    believed for nothing here; signed_text() compares it again with the fleet that was asked."""
    try:
        fleet = json.loads(text.decode("utf-8")).get("fleet")
    except (UnicodeDecodeError, ValueError, AttributeError):
        raise Refused("the signed text is not a JSON object", 422) from None
    if not isinstance(fleet, str):
        raise Refused("the run names no fleet", 422)
    return store.good_fleet_name(fleet)


def a_run(fleet: str, text: bytes, signature_b64: str, cert_pem: str) -> tuple[dict, dict]:
    """Whose run this is and what it says: a certificate of this fleet with the role station, in its time
    and not struck; its signature over exactly this text; the text for this purpose and fleet, within its
    hour; the units and the worker well formed. Nothing is given and nothing is written here."""
    if len(text) > MAX_TEXT:
        raise Refused("the signed text is too long for a run", 422)
    cert, who = check_certificate(fleet, cert_pem)
    if who["role"] != "station":
        raise Refused(f"a board is provisioned by a station: the run is signed with a station's certificate, "
                      f"made at the host by the fleet owner; this certificate's role is {who['role']!r}")
    f = signed_text(text, RUN_PURPOSE, fleet, RUN_S)
    if not certs.verify_signature(cert.public_key(), _b64(signature_b64, "signature"), text):
        raise Refused("the signature is not this certificate's over this text")
    units, worker = f.get("units"), f.get("worker")
    if (not isinstance(units, list) or not 1 <= len(units) <= RUN_UNITS or len(set(map(str, units))) != len(units)
            or not all(isinstance(u, str) and store.good_unit_name(u) for u in units)):
        raise Refused(f"units: the names of the units of this run, 1 to {RUN_UNITS}, each once", 422)
    if not isinstance(worker, str) or not _WORKER.fullmatch(worker):
        raise Refused("worker: the name of who stands at the station, for the record", 422)
    return who, f


def _the_unit_of_a_run(fleet: str, f: dict, unit: str, key_sha256: str = "") -> dict | None:
    """May this run give this unit a certificate (for this key)? The unit's entry, or None for a new unit."""
    if unit not in f["units"]:
        raise Refused(f"the unit {unit!r} is not named in this run")
    if certs.reserved_name(unit):
        raise Refused("the unit's name is a reserved name of the fleet, made at the host only")
    if people.named_like(fleet, unit) is not None:
        raise Refused("the unit's name is a listed person's name; a unit has a name of its own")
    register.may_enter(fleet, unit)                  # not a unit of another fleet, and not a revoked one
    entry = store.unit(fleet, unit)
    used = (entry or {}).get("run") or {}
    if used.get("nonce") == f["nonce"]:
        if key_sha256 and used.get("key_sha256") != key_sha256:
            raise Refused("this run gave the unit a certificate already, for another key: a run gives a unit "
                          "one key; the station signs a new run")
    elif used and not f["time"] > int(used.get("time") or 0):
        raise Refused("a run of a station that is not older than this one was used for this unit already: "
                      "this one gives it nothing; the station signs a new run")
    return entry


@_logged("a station's run is asked about")
def run_check(fleet: str, text: bytes, signature_b64: str, cert_pem: str, unit: str = "", **_kw) -> dict:
    """For the API, before it starts a play: is this a station's run of this fleet, and (when a unit is
    named) would it give that unit a certificate now? It gives nothing; a refusal is a line of the log."""
    who, f = a_run(fleet, text, signature_b64, cert_pem)
    entry = _the_unit_of_a_run(fleet, f, unit) if unit else None
    return {"fleet": fleet, "station": who["name"], "worker": f["worker"], "units": f["units"],
            "until": f["time"] + RUN_S, **({"unit": unit, "known": entry is not None} if unit else {})}


@_logged(BOARD)
def board_certificate(fleet: str, text: bytes, signature_b64: str, cert_pem: str, unit: str, csr_pem: str,
                      **_kw) -> dict:
    """A board's certificate, for a unit named in a station's run. Two cases: ENROLMENT, a unit that is in
    no register; and RENEWAL AT A STATION, a unit that is active in this fleet's: the register takes the new
    key and the former certificate is struck. The certificate has no end; what puts a board out is the
    register (vaultctl unit-revoke). Station and worker are written with the use into the unit's entry."""
    who, f = a_run(fleet, text, signature_b64, cert_pem)
    if not isinstance(unit, str) or not store.good_unit_name(unit):
        raise Refused("device_id: the unit's name", 422)
    key = certs.key_checksum(certs.load_request(csr_pem, unit).public_key())
    entry = _the_unit_of_a_run(fleet, f, unit, key)
    out = certs.issue(fleet, unit, "rig", csr_pem, days=None)
    former = (entry or {}).get("certificate_serial")
    register.enter(fleet, unit, (entry or {}).get("lifecycle") or "enrolled", key_sha256=key, serial=out["serial"],
                   not_after=out["not_after"], renewal=entry is not None,
                   run={"station": who["name"], "worker": f["worker"], "nonce": f["nonce"], "time": f["time"],
                        "key_sha256": key, "used": store.now().isoformat(timespec="seconds")})
    by = f"station {who['name']}"
    store.log(fleet, BOARD, by, True, device_id=unit, role="rig", serial=out["serial"], key_sha256=key,
              worker=f["worker"], run=hashlib.sha256(f["nonce"].encode()).hexdigest()[:16],
              case="renewal at a station" if entry else "enrolment", not_before=out["not_before"],
              not_after=out["not_after"], **({"former": former} if former else {}))
    if former and former != out["serial"]:
        register.strike(fleet, former, f"replaced by a station's run for the unit {unit}", by=by)
    return {**out, "station": who["name"], "worker": f["worker"], "case": "renewal" if entry else "enrolment"}


UPDATE_KEY = "a unit's update key for a station's run"


@_logged(UPDATE_KEY)
def update_key(fleet: str, text: bytes, signature_b64: str, cert_pem: str, unit: str, pubkey_pem: str, **_kw) -> dict:
    """The unit's key at the update server, entered into its register entry as a checksum, for a station's run
    that names the unit: the station read it from the unit (over the shell, or from the unit's first start).
    The unit is in this fleet's register and active already (its board certificate made the entry). Only
    with this key is the unit told to the update server (preauthorize) or accepted there."""
    who, f = a_run(fleet, text, signature_b64, cert_pem)
    if not isinstance(unit, str) or not store.good_unit_name(unit):
        raise Refused("device_id: the unit's name", 422)
    if unit not in f["units"]:
        raise Refused(f"the unit {unit!r} is not named in this run")
    key = certs.key_checksum(certs.load_public_key(pubkey_pem))
    entry, now = register.enter_update_key(fleet, unit, key, {
        "station": who["name"], "worker": f["worker"], "nonce": f["nonce"], "time": f["time"],
        "used": store.now().isoformat(timespec="seconds")})
    if now:
        store.log(fleet, UPDATE_KEY, f"station {who['name']}", True, device_id=unit, update_key_sha256=key,
                  worker=f["worker"], run=hashlib.sha256(f["nonce"].encode()).hexdigest()[:16])
    return {"unit": unit, "fleet": fleet, "update_key_sha256": key, "entered": now, "station": who["name"]}


FOLLOWED_PURPOSE = "unit-followed"
UPDATE_SERVER_SAYS = ("rejected", "not known there", "failed")


def unit_followed(fleet: str, text: bytes, signature_b64: str, cert_pem: str) -> dict:
    """The ground station's API says what it did at the update server about a REVOKED unit (it has it
    rejected there). The word is the API's own, proved by its certificate of the role gs for this fleet; it
    is a note in the unit's entry and changes no state: `vaultctl unit-revoke` waits for it and prints it."""
    cert, who, f = _proved_by_certificate(fleet, FOLLOWED_PURPOSE, text, signature_b64, cert_pem)
    if who["role"] != "gs":
        raise Refused("only the ground station's own certificate (role gs) says this")
    unit, says = f.get("unit"), f.get("update_server")
    if not isinstance(unit, str) or not store.good_unit_name(unit) or says not in UPDATE_SERVER_SAYS:
        raise Refused(f"unit, and update_server: one of {', '.join(UPDATE_SERVER_SAYS)}", 422)
    entry = store.unit(fleet, unit)
    if entry is None or entry.get("state") != "revoked":
        raise Refused("this is said of a revoked unit only")
    detail = f.get("detail") if isinstance(f.get("detail"), str) else ""
    entry["update_server"] = {"says": says, "time": store.now().isoformat(timespec="seconds"),
                              **({"detail": " ".join(detail.split())[:200]} if detail else {})}
    store.write_unit(fleet, entry)
    return {"unit": unit, "update_server": entry["update_server"]}


def issued(fleet: str, last: int = 500) -> list[dict]:
    """The certificates this fleet's CA gave, newest last (from the log)."""
    before = store.fleet_dir(fleet) / "issued-before.jsonl"        # a moved-in station's list from before
    rows = [json.loads(x) for x in before.read_text().splitlines() if x.strip()] if before.exists() else []
    rows += [r for r in store.log_lines(fleet, 100000) if r.get("result") == "given" and r.get("serial")]
    return rows[-last:]


SPARE_EMULATED = ("spare: emulated. The spare release key of FLEET lies on the same disk as the vault: it is lost "
                  "together with the working key. Right for a station to try things on, not for a fleet")


def fleet_state(fleet: str) -> dict:
    """What is shown of a fleet: public things only."""
    ca = certs.public_ca(fleet)
    s = store.state(fleet)
    rel = store.fleet_dir(fleet) / "release" / "release.pub"
    out = {"fleet": fleet, "default": store.default_fleet() == fleet, "ca_name": certs.ca_common_name(ca),
           "ca_not_after": ca.not_valid_after_utc.isoformat(), "ca_names_its_key": certs.ca_names_its_key(fleet),
           "release_key": rel.exists(), "units": len(store.units(fleet)),
           "people": len(people.everyone(fleet)),
           "keys_in_two_places": bool(s.get("keys_in_two_places")), "spare": s.get("spare", "none"),
           "kind": s.get("kind", ""), "tools": sum(1 for p in people.everyone(fleet) if people.is_tool(p)),
           "notices": []}
    if out["keys_in_two_places"]:
        out["notices"].append(TWO_PLACES.replace("FLEET", fleet))
    if out["spare"] == "emulated":
        out["notices"].append(SPARE_EMULATED.replace("FLEET", fleet))
    if not out["people"]:
        out["notices"].append(NO_PEOPLE.replace("FLEET", fleet))
    if not out["ca_names_its_key"]:
        out["notices"].append(certs.CA_KEY_ID_NOTICE.replace("FLEET", fleet))
    if not out["kind"]:
        out["notices"].append(NO_KIND.replace("FLEET", fleet))
    return out


def fleets_state() -> list[dict]:
    return [fleet_state(f) for f in store.fleets()]


# ---- the fleet owner's deeds, at the host (vaultctl) ---------------------------------------------------

def _own(path: Path) -> None:
    """A deed run as root (to read the old places) leaves the vault's files to the vault's own user."""
    if os.geteuid() != 0:
        return
    st = store.root().stat()
    for p in [path, *path.rglob("*")] if path.is_dir() else [path]:
        os.chown(p, st.st_uid, st.st_gid)


def _lay_out(d: Path, ca_key: bytes, ca_crt: bytes, rel_key: bytes | None, rel_pub: bytes | None) -> None:
    d.mkdir(mode=0o700)
    for sub in ("ca", "release", "register"):
        (d / sub).mkdir(mode=0o700)
    (d / "register" / "units").mkdir(mode=0o700)
    store.write_private(d / "ca" / "ca.key", ca_key)
    store.write_private(d / "ca" / "ca.crt", ca_crt)
    if rel_key is not None:
        store.write_private(d / "release" / "release.key", rel_key)
        store.write_private(d / "release" / "release.pub", rel_pub)


def _no_such_fleet_yet(fleet: str) -> Path:
    store.good_fleet_name(fleet)
    d = store.root() / fleet
    if d.exists():
        raise Refused(f"the fleet {fleet!r} is in the vault already; nothing was changed", 409)
    incoming = store.root() / (fleet + ".incoming")
    if incoming.exists():
        shutil.rmtree(incoming)        # a deed that was cut off before its last step: start anew
    return incoming


def fleet_kind(fleet: str) -> str:
    """development, production, or "" for a fleet made before kinds (production's rules apply to it)."""
    k = store.state(fleet).get("kind", "")
    return k if k in KINDS else ""


def _good_kind(kind: str) -> str:
    if kind not in KINDS:
        raise Refused(f"kind: {' or '.join(KINDS)}", 422)
    return kind


def set_fleet_kind(fleet: str, kind: str) -> dict:
    """The kind of a fleet made before kinds, once. A kind once set never changes: a production fleet is
    not made a development one to let a tool in, nor the other way."""
    what = "the fleet's kind"
    try:
        _good_kind(kind)
        if fleet_kind(fleet):
            raise Refused(f"the fleet {fleet!r} is {fleet_kind(fleet)} already: a fleet's kind never changes", 409)
        store.set_state(fleet, kind=kind)
    except Refused as e:
        try:
            store.log(fleet, what, AT_THE_HOST, False, e.reason)
        except Refused:
            pass
        raise
    store.log(fleet, what, AT_THE_HOST, True, kind=kind)
    return fleet_state(fleet)


def fleet_new(fleet: str, kind: str = "production") -> dict:
    """A new fleet of a kind: its CA, with a name of its own, and its release key, made in the vault."""
    _good_kind(kind)
    incoming = _no_such_fleet_yet(fleet)
    ca_key, ca_crt = certs.new_ca_files(fleet)
    name = certs.ca_common_name(x509.load_pem_x509_certificate(ca_crt))
    if name in certs.ca_names_in_the_vault():
        raise Refused(f"a CA of the name {name!r} is in the vault already", 409)
    _lay_out(incoming, ca_key, ca_crt, *certs.new_release_key_files())
    store.write_atomic(incoming / "state.json", (json.dumps({"kind": kind}, indent=1) + "\n").encode())
    _own(incoming)
    store.sync_tree(incoming)
    os.rename(incoming, store.root() / fleet)      # from here the signer has the fleet
    store.sync_dir(store.root())
    store.set_default_fleet_if_none(fleet)
    store.log(fleet, "a new fleet: its CA and its release key", AT_THE_HOST, True, ca_name=name, kind=kind)
    _own(store.root() / fleet)
    _own(store.root() / ".default-fleet")
    return fleet_state(fleet)


def host_cert(fleet: str, name: str, role: str, csr_pem: str) -> dict:
    """The ground station's own certificate (`gs`) or a station's (`station`): the first is always made here."""
    what = f"a {role} certificate"
    if role not in HOST_ROLES:
        raise Refused(f"at the host: the roles {HOST_ROLES}; a unit or a person asks the signer by a request", 422)
    if certs.reserved_name(name) and not (role == "gs" and name.lower() == certs.GS_NAME):
        store.log(fleet, what, AT_THE_HOST, False, "a name of a server of the ground station", device_id=name)
        raise Refused(f"{name!r} is a name of a server of the ground station: not a caller's; the page's "
                      "certificate is made by web-cert")
    if role == "station" and (register.fleet_of(name) is not None or people.named_like(fleet, name) is not None):
        store.log(fleet, what, AT_THE_HOST, False, "a unit's or a listed person's name", device_id=name)
        raise Refused(f"{name!r} is a unit's or a listed person's name; a station has a name of its own")
    out = certs.issue(fleet, name, role, csr_pem, days=SERVICE_DAYS)
    store.log(fleet, what, AT_THE_HOST, True, device_id=name, role=role, serial=out["serial"],
              not_before=out["not_before"], not_after=out["not_after"])
    _own(store.fleet_dir(fleet) / "log")
    return out


def web_cert(fleet: str, names: list[str], ips: list[str], out_dir: Path) -> Path:
    """The page's own key and certificate for this fleet: a server's only, written where the page reads it."""
    import ipaddress
    for n in names:
        if not certs.well_formed(n):
            raise Refused(f"not a name: {n!r}", 422)
    for a in ips:
        try:
            ipaddress.ip_address(a)
        except ValueError:
            raise Refused(f"not an address: {a!r}", 422) from None
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, certs.WEB_NAME)]))
           .sign(key, hashes.SHA256()))
    dns = ("gs." + certs.FLEET_DNS, f"{fleet}.gs.{certs.FLEET_DNS}", "localhost", *names)
    out = certs.issue(fleet, certs.WEB_NAME, "gs", csr.public_bytes(certs.PEM).decode(), days=SERVICE_DAYS,
                      extra_dns=dns, extra_ips=("127.0.0.1", *ips), server_only=True)
    d = out_dir / fleet
    d.mkdir(mode=0o755, parents=True, exist_ok=True)
    store.write_atomic(d / "web.key", key.private_bytes(certs.PEM, serialization.PrivateFormat.PKCS8,
                                                         serialization.NoEncryption()), mode=0o600)
    store.write_atomic(d / "web.crt", out["cert_pem"].encode(), mode=0o644)
    store.write_atomic(d / "ca.crt", out["ca_pem"].encode(), mode=0o644)
    # the fleet that a caller by the address means: the page gives that fleet's block the default place
    store.write_atomic(out_dir / "default-fleet", ((store.default_fleet() or fleet) + "\n").encode(), mode=0o644)
    store.log(fleet, "the page's certificate", AT_THE_HOST, True, device_id=certs.WEB_NAME, role="gs",
              serial=out["serial"], not_before=out["not_before"], not_after=out["not_after"], names=sorted(set(dns)), addresses=sorted({"127.0.0.1", *ips}))
    _own(store.fleet_dir(fleet) / "log")
    return d


def person_add(fleet: str, name: str, roles, key_line: str, another_key: bool = False) -> dict:
    what = "a further key of a person" if another_key else "a person is listed"
    try:
        p = people.add(fleet, name, roles, key_line, another_key=another_key)
    except Refused as e:
        store.log(fleet, what, AT_THE_HOST, False, e.reason, person=name if store.good_unit_name(name) else "")
        raise
    store.log(fleet, what, AT_THE_HOST, True, person=name, roles=p["roles"], ssh_key=p["keys"][-1]["fingerprint"])
    return p


def person_roles(fleet: str, name: str, roles) -> dict:
    try:
        p = people.set_roles(fleet, name, roles)
    except Refused as e:
        store.log(fleet, "a person's roles", AT_THE_HOST, False, e.reason, person=name if store.good_unit_name(name) else "")
        raise
    store.log(fleet, "a person's roles", AT_THE_HOST, True, person=name, roles=p["roles"])
    return p


def tool_add(fleet: str, name: str, key_line: str, names=None) -> dict:
    """A build tool's release identity (Security-Model A4): in a development fleet only."""
    what = "a build tool is listed"
    try:
        if fleet_kind(fleet) != "development":
            raise Refused(f"a build tool may hold the role release in a development fleet only; {fleet!r} is "
                          f"{fleet_kind(fleet) or 'of no kind (production rules)'}")
        p = people.add(fleet, name, ["release"], key_line, tool=True, names=names)
    except Refused as e:
        try:
            store.log(fleet, what, AT_THE_HOST, False, e.reason, tool=name if store.good_unit_name(name) else "")
        except Refused:
            pass
        raise
    store.log(fleet, what, AT_THE_HOST, True, tool=name, roles=p["roles"], names=p["names"],
              ssh_key=p["keys"][-1]["fingerprint"])
    return p


def tool_names(fleet: str, name: str, names) -> dict:
    """The update names a build tool may sign, set anew (a tool listed before patterns has none and signs nothing)."""
    what = "a build tool's update names"
    try:
        p = people.set_names(fleet, name, names)
    except Refused as e:
        try:
            store.log(fleet, what, AT_THE_HOST, False, e.reason, tool=name if store.good_unit_name(name) else "")
        except Refused:
            pass
        raise
    store.log(fleet, what, AT_THE_HOST, True, tool=name, names=p["names"])
    return p


def tool_remove(fleet: str, name: str) -> dict:
    what = "a build tool is taken off the list"
    try:
        p = people.remove(fleet, name, tool=True)
    except Refused as e:
        try:
            store.log(fleet, what, AT_THE_HOST, False, e.reason, tool=name if store.good_unit_name(name) else "")
        except Refused:
            pass                                   # no such fleet: the refusal's own reason is what is said
        raise
    store.log(fleet, what, AT_THE_HOST, True, tool=name)
    return p


def person_remove(fleet: str, name: str, key_fingerprint: str = "") -> dict:
    what = "a person's key is taken off the list" if key_fingerprint else "a person is taken off the list"
    try:
        p = people.remove(fleet, name, key_fingerprint)
    except Refused as e:
        store.log(fleet, what, AT_THE_HOST, False, e.reason, person=name if store.good_unit_name(name) else "")
        raise
    store.log(fleet, what, AT_THE_HOST, True, person=name, **({"ssh_key": key_fingerprint} if key_fingerprint else {}))
    return p


def ca_key_id(fleet: str) -> str:
    if certs.ca_names_its_key(fleet):
        return "the fleet CA's certificate names its key already: nothing to do"
    try:
        new, former = certs.rewrite_ca_certificate(fleet)
    except ValueError as e:
        store.log(fleet, "write the CA's certificate anew, naming its key", AT_THE_HOST, False, str(e))
        raise Refused(str(e), 409) from None
    _own(new), _own(former)
    store.log(fleet, "write the CA's certificate anew, naming its key", AT_THE_HOST, True)
    return f"wrote {new.name} anew for the same key, name and dates; the former file is {former.name}"


# ---- the move of a station's keys from before into the vault -------------------------------------------

def _trial(private_key, public_key) -> bool:
    """A signature made with the private key verifies with the public one: they are one pair."""
    text = os.urandom(32)
    if isinstance(private_key, ec.EllipticCurvePrivateKey):
        sig = private_key.sign(text, ec.ECDSA(hashes.SHA256()))
    elif isinstance(private_key, rsa.RSAPrivateKey):
        sig = private_key.sign(text, padding.PKCS1v15(), hashes.SHA256())
    else:
        return False
    return certs.verify_signature(public_key, sig, text)


def _read_old(ca_from: Path, release_from: Path | None) -> dict:
    """The old places' files, checked: each private key is its public file's, shown by a trial signature."""
    try:
        ca_key_pem, ca_crt_pem = (ca_from / OLD_CA_KEY).read_bytes(), (ca_from / OLD_CA_CERT).read_bytes()
    except OSError as e:
        raise Refused(f"the CA's files are not at {ca_from}: {e.strerror}", 409) from None
    ca_key = serialization.load_pem_private_key(ca_key_pem, password=None)
    ca_crt = x509.load_pem_x509_certificate(ca_crt_pem)
    if not _trial(ca_key, ca_crt.public_key()):
        raise Refused(f"{OLD_CA_CERT} is not the certificate of {OLD_CA_KEY}; nothing was moved", 409)
    if ca_crt.issuer != ca_crt.subject or not certs.signed_by(ca_crt, ca_crt):
        raise Refused("this CA was signed by another authority: not a fleet's own CA; nothing was moved", 409)
    old = {"ca_key": ca_key_pem, "ca_crt": ca_crt_pem, "ca": ca_crt, "rel_key": None, "rel_pub": None,
           "issued": []}
    try:
        old["issued"] = [json.loads(x) for x in (ca_from / OLD_ISSUED).read_text().splitlines() if x.strip()]
    except (OSError, ValueError):
        pass                           # no list from before, or not readable: the boards' entries say less
    if release_from is not None:
        try:
            rk, rp = (release_from / OLD_RELEASE_KEY).read_bytes(), (release_from / OLD_RELEASE_PUB).read_bytes()
        except OSError as e:
            raise Refused(f"the release key's files are not at {release_from}: {e.strerror}", 409) from None
        if not _trial(serialization.load_pem_private_key(rk, password=None), serialization.load_pem_public_key(rp)):
            raise Refused(f"{OLD_RELEASE_PUB} is not the public half of {OLD_RELEASE_KEY}; nothing was moved", 409)
        old["rel_key"], old["rel_pub"] = rk, rp
    return old


def unit_entry(fleet: str, u: dict, lifecycle: str) -> dict:
    """A register entry, in the one form every writer uses."""
    return {"unit": u["unit"], "fleet": fleet,
            "public_keys": {"certificate": u.get("key_sha256") or None},
            "certificate_serial": u.get("cert_serial") or None,
            "certificate_not_after": u.get("cert_not_after") or None,
            "vehicle": u.get("vehicle") or None, "lifecycle": lifecycle, "state": "active",
            "since": store.now().isoformat(timespec="seconds")}


def read_units(units_file: Path) -> list[dict]:
    """The list of the boards the station knows, as the API writes it at the host (hostpki units)."""
    try:
        rows = json.loads(units_file.read_text())["units"]
        assert isinstance(rows, list) and all(isinstance(r, dict) and isinstance(r.get("unit"), str) for r in rows)
    except Exception:  # noqa: BLE001
        raise Refused(f"{units_file}: not a list of units ({{\"units\": [{{\"unit\": ...}}]}})", 422) from None
    names = [r["unit"] for r in rows]
    if len(set(names)) != len(names):
        raise Refused("the list names a unit twice", 422)
    for n in names:
        if not certs.well_formed(n):
            raise Refused(f"not a unit's name: {n!r}", 422)
    return rows


def move_in(fleet: str, ca_from: Path, release_from: Path | None, units: list[dict], yes: bool) -> dict:
    """The first deed of the move: the station's CA and release key from before become the fleet `fleet` in
    the vault, and the boards the station knows are written into its register as active. The old private
    files STAY where they are; `move_finish` removes them. Without `yes` nothing is changed."""
    if (store.root() / store.good_fleet_name(fleet)).exists() and store.state(fleet).get("keys_in_two_places"):
        raise Refused(f"the fleet {fleet!r} was moved in already; its keys are in two places: run "
                      "move-in --finish", 409)
    incoming = _no_such_fleet_yet(fleet)
    old = _read_old(ca_from, release_from)
    name = certs.ca_common_name(old["ca"])
    if name in certs.ca_names_in_the_vault():
        raise Refused(f"a CA of the name {name!r} is in the vault already: one station's CA from before can "
                      "be moved in, once", 409)
    # what the signer from before wrote of each board's last certificate goes into its entry
    last = {r.get("device_id"): r for r in old["issued"] if isinstance(r, dict) and r.get("role") == "rig"}
    units = [{**u, "cert_serial": u.get("cert_serial") or last.get(u["unit"], {}).get("serial"),
              "cert_not_after": u.get("cert_not_after") or last.get(u["unit"], {}).get("not_after")} for u in units]
    listed = {u["unit"] for u in units}
    plan = {"fleet": fleet, "ca_name": name, "ca_not_after": old["ca"].not_valid_after_utc.isoformat(),
            "release_key": old["rel_key"] is not None, "units": [u["unit"] for u in units],
            # boards that got a certificate once and are not on the list: shown to the owner, not written
            "certified_but_not_listed": sorted(k for k in last if isinstance(k, str) and k not in listed),
            "moved": False}
    if not yes:
        return plan
    _lay_out(incoming, old["ca_key"], old["ca_crt"], old["rel_key"], old["rel_pub"])
    for u in units:
        (incoming / "register" / "units" / (u["unit"] + ".json")).write_text(
            json.dumps(unit_entry(fleet, u, "from before the vault"), indent=1, sort_keys=True) + "\n")
    if old["issued"]:
        (incoming / "issued-before.jsonl").write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in old["issued"]))
    (incoming / "state.json").write_text(json.dumps({"keys_in_two_places": True, "moved_in": store.now().isoformat(
        timespec="seconds")}, indent=1, sort_keys=True) + "\n")
    _own(incoming)
    store.sync_tree(incoming)      # every key is on the disk before the fleet exists
    os.rename(incoming, store.root() / fleet)      # one step: from here the signer has the fleet
    store.sync_dir(store.root())
    store.set_default_fleet_if_none(fleet)
    store.log(fleet, "the move into the vault: the CA and the release key from before", AT_THE_HOST, True,
              ca_name=name, units=len(units), release_key=plan["release_key"])
    _own(store.root() / fleet)
    _own(store.root() / ".default-fleet")      # written by this deed when it made the first fleet
    return {**plan, "moved": True}


def move_finish(fleet: str, ca_from: Path, release_from: Path | None) -> list[str]:
    """The second deed: the old private files are removed. Only files that hold THIS fleet's keys are touched;
    after it the way back to the code from before is gone."""
    what = "the move's finish: the old private files are removed"
    if not store.state(fleet).get("keys_in_two_places"):
        raise Refused(f"the fleet {fleet!r} has its keys in one place: nothing to finish", 409)
    d = store.fleet_dir(fleet)
    pairs = [(ca_from / OLD_CA_KEY, d / "ca" / "ca.key")]
    if release_from is not None:
        pairs.append((release_from / OLD_RELEASE_KEY, d / "release" / "release.key"))
    elif (d / "release" / "release.key").exists():
        raise Refused("this fleet has a release key from before: name its old place too (--release-from)", 422)
    for old, mine in pairs:        # check all before removing any
        if old.exists():
            a = serialization.load_pem_private_key(old.read_bytes(), password=None).public_key()
            b = serialization.load_pem_private_key(mine.read_bytes(), password=None).public_key()
            if not certs.same_public_key(a, b):
                store.log(fleet, what, AT_THE_HOST, False, f"{old.name} at the old place is another key")
                raise Refused(f"{old} is not this fleet's key; nothing was removed", 409)
        elif not (old.parent / MOVED_NOTE).exists():
            # not there, and no note of an earlier finish beside it: this is not the old place, and the key
            # still lies where it was
            store.log(fleet, what, AT_THE_HOST, False, f"{old.name} is not at the place named")
            raise Refused(f"{old} is not there, and no finish was begun at that place: it is not this fleet's "
                          "old place. Nothing was removed and the move is not finished", 409)
    store.sync_tree(d)             # the vault's copy is on the disk before the other one goes
    gone = []
    for old, _ in pairs:
        # the note first: a finish that is cut off after it is known as begun at this place
        (old.parent / MOVED_NOTE).write_text(
            f"The private key that lay here is in the ground station's security vault, fleet {fleet!r}, "
            f"since {store.now().date().isoformat()}. The public files beside this note are as they were.\n")
        store.sync_dir(old.parent)
        if old.exists():
            old.unlink()
            store.sync_dir(old.parent)
            gone.append(str(old))
    store.set_state(fleet, keys_in_two_places=False, move_finished=store.now().isoformat(timespec="seconds"))
    store.log(fleet, what, AT_THE_HOST, True, removed=len(gone))
    _own(d)
    return gone
