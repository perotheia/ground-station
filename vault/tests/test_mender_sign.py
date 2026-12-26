"""The release signature is made by the update tool (step 4): mender-artifact signs the update's skeleton in the
signer, openssl checks it there, and mender-artifact validates the whole file where it is.

The updates here are written by mender-artifact itself (the pinned one, conftest.UPDATE_TOOL) from a payload made
in the test; every key is made in the test. Each guard has its control: the same deed without the fault passes."""
from __future__ import annotations

import re
import subprocess
import tarfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from conftest import PEM, old_station, ssh_key
from gs_vault import mender, signer, store, update_file
from gs_vault.store import Refused
from test_release import release_request

HERE = Path(__file__).resolve().parents[1] / "gs_vault"


def tool(*args) -> subprocess.CompletedProcess:
    return subprocess.run([mender.tool(), *map(str, args)], capture_output=True, text=True)


def whole_update(at: Path, name: str, payload: bytes = b"the application\n") -> Path:
    """An unsigned update as the update tool writes it."""
    at.mkdir(parents=True, exist_ok=True)
    (at / "payload.bin").write_bytes(payload)
    out = at / f"{name}.mender"
    r = tool("write", "module-image", "-T", "ivx-test", "-n", name, "-t", "emu", "-f", at / "payload.bin", "-o", out)
    assert r.returncode == 0, r.stderr
    return out


def skeleton_of(update: Path) -> tuple[bytes, bytes, bytes]:
    with tarfile.open(update, "r:") as t:
        return tuple(t.extractfile(n).read() for n in ("manifest", "header.tar.gz", "version"))


def fleet_of(kind: str, at: Path) -> tuple[str, object]:
    """A fleet whose release key is RSA (a key from before, as the station's is today) or EC (a new fleet's)."""
    if kind == "rsa":
        old = old_station(at / "old")
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        (old["rel_dir"] / "artifact-signing-key.pem").write_bytes(
            key.private_bytes(PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        (old["rel_dir"] / "artifact-verify-key.pem").write_bytes(
            key.public_key().public_bytes(PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
        signer.move_in("main", old["ca_dir"], old["rel_dir"], [], yes=True)
        fleet = "main"
    else:
        signer.fleet_new("a")
        fleet = "a"
    ssh, pub = ssh_key(at / "rita")
    signer.person_add(fleet, "rita", ["release"], pub)
    return fleet, ssh


def ask(fleet: str, ssh, update: Path, name: str, manifest=None, header=None, version=None) -> dict:
    m, h, v = skeleton_of(update)
    m, h, v = manifest or m, header or h, version or v
    text, sig = release_request(ssh, fleet, "rita", m, artifact=name)
    return signer.release_signature(fleet, text, sig, m, h, v)


def release_pub(fleet: str) -> Path:
    return store.fleet_dir(fleet) / "release" / "release.pub"


def test_the_update_tool_is_the_pinned_one():
    assert re.search(r"\b4\.4\.2\b", mender.version()), mender.version()


@pytest.mark.parametrize("kind", ["rsa", "ec"])
def test_the_signers_signature_laid_into_the_whole_file_passes_the_update_tools_check(kind, tmp_path):
    fleet, ssh = fleet_of(kind, tmp_path)
    u = whole_update(tmp_path / "u", "app-1.0")
    out = ask(fleet, ssh, u, "app-1.0")
    assert out["algorithm"] == ("rsa-pkcs1v15-sha256" if kind == "rsa" else "ecdsa-p256-sha256")
    signed = tmp_path / "signed.mender"
    update_file.write_signed(u, signed, out["signature"].encode())
    assert tool("validate", "-k", release_pub(fleet), signed).returncode == 0
    # control: the same file with no signature, and with another key's public half, is refused by the same check
    other = tmp_path / "other.pem"
    other.write_bytes(ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    assert tool("validate", "-k", other, signed).returncode != 0
    assert tool("validate", "-k", release_pub(fleet), u).returncode != 0


def test_rsa_the_signers_signature_is_the_update_tools_own_on_the_whole_file(tmp_path):
    """RSA PKCS#1 v1.5 has one value: the signer's manifest.sig is what `mender-artifact sign` writes on the whole
    file with the same key."""
    fleet, ssh = fleet_of("rsa", tmp_path)
    u = whole_update(tmp_path / "u", "app-1.0")
    out = ask(fleet, ssh, u, "app-1.0")
    by_tool = tmp_path / "by-tool.mender"
    assert tool("sign", "-k", store.fleet_dir(fleet) / "release" / "release.key", u, "-o", by_tool).returncode == 0
    with tarfile.open(by_tool, "r:") as t:
        assert t.extractfile("manifest.sig").read().strip() == out["signature"].encode()


def test_a_payload_changed_after_the_approval_is_signed_but_the_whole_files_check_refuses_it(tmp_path):
    """The signer never sees a payload: it signs the manifest that was approved. The whole file's check (as
    release-sign.py and a board make it) is where a changed payload is caught."""
    fleet, ssh = fleet_of("ec", tmp_path)
    u = whole_update(tmp_path / "u", "app-1.0")
    out = ask(fleet, ssh, u, "app-1.0")
    # the payload changed after the manifest was written and approved; the manifest, header and version stay
    changed = tmp_path / "changed.mender"
    other = whole_update(tmp_path / "v", "app-1.0", payload=b"something else\n")
    with tarfile.open(u, "r:") as a, tarfile.open(other, "r:") as b, tarfile.open(changed, "w", format=tarfile.USTAR_FORMAT) as c:
        for m in a.getmembers():
            src = b if m.name.startswith("data/") else a
            mm = src.getmember(m.name)
            c.addfile(mm, src.extractfile(mm))
    signed_ok, signed_bad = tmp_path / "ok.mender", tmp_path / "bad.mender"
    update_file.write_signed(u, signed_ok, out["signature"].encode())
    update_file.write_signed(changed, signed_bad, out["signature"].encode())
    assert tool("validate", "-k", release_pub(fleet), signed_ok).returncode == 0          # control
    r = tool("validate", "-k", release_pub(fleet), signed_bad)
    assert r.returncode != 0 and "checksum" in (r.stdout + r.stderr)


def test_a_version_or_header_that_is_not_the_manifests_is_refused_and_nothing_is_signed(tmp_path):
    fleet, ssh = fleet_of("ec", tmp_path)
    u = whole_update(tmp_path / "u", "app-1.0")
    _m, h, v = skeleton_of(u)
    with pytest.raises(Refused, match="the version is not the one the manifest lists"):
        ask(fleet, ssh, u, "app-1.0", version=v.replace(b"3", b"2"))
    with pytest.raises(Refused, match="the header is not the one the manifest lists"):
        ask(fleet, ssh, u, "app-1.0", header=h + b"\0")
    rows = [r for r in store.log_lines(fleet) if r["what"] == "a release signature"]
    assert rows and not any(r["result"] == "given" for r in rows)
    assert ask(fleet, ssh, u, "app-1.0")["signature"]                                     # control


def test_a_signature_that_does_not_verify_with_the_public_half_leaves_the_signer_not(tmp_path):
    """The signer's own check (openssl): with a public half in the vault that is not the release key's, the update
    tool's signature does not verify, and nothing is given."""
    fleet, ssh = fleet_of("ec", tmp_path)
    u = whole_update(tmp_path / "u", "app-1.0")
    pub = release_pub(fleet)
    right = pub.read_bytes()
    pub.write_bytes(ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    with pytest.raises(Refused, match="does not verify with the fleet's public release key"):
        ask(fleet, ssh, u, "app-1.0")
    pub.write_bytes(right)
    assert ask(fleet, ssh, u, "app-1.0")["signature"]                                     # control


def test_the_skeleton_is_always_the_same_three_parts_in_the_same_order():
    raw = mender._skeleton({"version": b"v", "manifest": b"m", "header.tar.gz": b"h", "data/0000.tar": b"x"})
    import io
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as t:
        assert t.getnames() == ["version", "manifest", "header.tar.gz"]
        assert all(m.mode == 0o644 and m.mtime == 0 for m in t.getmembers())


SIGNING_CALL = re.compile(r"\.sign\(|manifest_signature|PKCS1v15\(\)|ECDSA\(")


def _signs_in_our_own_code(source: str) -> list[str]:
    return [line.strip() for line in source.splitlines() if SIGNING_CALL.search(line) and not line.lstrip().startswith("#")]


def test_no_update_is_signed_by_code_of_ours():
    """The signer and the spare path sign updates only through the update tool: no signing call of a crypto
    library is left in what signs an update (release_signature, spare.sign, all of mender.py), and certs.py has
    no update-signing helper. (Certificates are another matter: X.509 issuance, the page's request and move-in's
    pair trial still sign with the library; step 3a lists them.)"""
    import inspect
    from gs_vault import spare
    for name, src in (("signer.release_signature", inspect.getsource(signer.release_signature)),
                      ("spare.sign", inspect.getsource(spare.sign)), ("mender.py", (HERE / "mender.py").read_text())):
        assert _signs_in_our_own_code(src) == [], name
    assert "manifest_signature" not in (HERE / "certs.py").read_text()
    # control: the check sees such a call
    assert _signs_in_our_own_code("    raw = rel.sign(manifest, padding.PKCS1v15(), hashes.SHA256())\n")


def _a_tool_that(tmp_path, change: str, real: str) -> Path:
    """A stand-in for the update tool: the real one signs, then `change` alters what it wrote (-o FILE)."""
    script = tmp_path / "fake-mender-artifact"
    script.write_text(f"""#!/bin/sh
{real} "$@" || exit $?
out=""; prev=""
for a in "$@"; do [ "$prev" = "-o" ] && out="$a"; prev="$a"; done
[ -n "$out" ] || exit 0
python3 - "$out" <<'PY'
import io, sys, tarfile
p = sys.argv[1]
with tarfile.open(p) as t:
    parts = [(m.name, t.extractfile(m).read()) for m in t.getmembers()]
{change}
buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as t:
    for n, d in parts:
        i = tarfile.TarInfo(n); i.size = len(d); t.addfile(i, io.BytesIO(d))
open(p, "wb").write(buf.getvalue())
PY
""")
    script.chmod(0o755)
    return script


@pytest.mark.parametrize("what, change", [
    ("an extra member", 'parts.append(("data/0000.tar.gz", b"what the signer never saw"))'),
    ("a changed manifest", 'parts = [(n, d + b"0" * 64 + b"  data/0001.tar.gz\\n" if n == "manifest" else d) for n, d in parts]'),
])
def test_what_the_update_tool_writes_beyond_manifest_sig_is_refused_and_nothing_is_given(what, change, tmp_path,
                                                                                       monkeypatch, update_tool):
    """theia's review: the signer takes from the update tool's output exactly version, manifest, manifest.sig and
    header.tar.gz, with the manifest it gave. A tool that adds a part or changes the manifest gives nothing."""
    fleet, ssh = fleet_of("ec", tmp_path)
    u = whole_update(tmp_path / "u", "app-1.0")
    monkeypatch.setenv("GS_MENDER_ARTIFACT", str(_a_tool_that(tmp_path, change, update_tool)))
    with pytest.raises(Refused, match="not the skeleton with manifest.sig|changed the manifest"):
        ask(fleet, ssh, u, "app-1.0")
    assert not any(r["result"] == "given" for r in store.log_lines(fleet) if r["what"] == "a release signature"), what
    monkeypatch.setenv("GS_MENDER_ARTIFACT", str(_a_tool_that(tmp_path, "pass", update_tool)))      # control
    assert ask(fleet, ssh, u, "app-1.0")["signature"]
