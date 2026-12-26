"""tools/release-sign.py: an update is signed with the fleet's release key for a person with the role release
(step 2, lines 12 and 13). The tool runs against the real gs-api at the host's door, with the signer behind it.

With docker and the pinned update tool (mender-artifact, the image tools/swp-publish.sh names): the tool's
result passes `mender-artifact validate --key`, and for an RSA key it is byte for byte what
`mender-artifact sign` writes. Without docker those cases are NOT RUN and the others use an update file that
this test packs itself.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

import pytest

from vaulthelp import REPO, a_vault, list_person, ssh_key

TOOL = REPO / "tools" / "release-sign.py"
NAME = "app-1.2.3-arm64"


def _tar(members: list[tuple[str, bytes]], gz: bool = False) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz" if gz else "w", format=tarfile.USTAR_FORMAT) as t:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = len(data), 1700000000, 0o644
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def an_update(path: Path, name: str = NAME, payload: bytes = b"the application\n") -> bytes:
    """An unsigned update file in the update format (version 3), packed here. Returns its manifest."""
    version = b'{"format":"mender","version":3}'
    header = _tar([("header-info", json.dumps({"payloads": [{"type": "theia-swp"}], "artifact_provides": {
        "artifact_name": name}, "artifact_depends": {"device_type": ["t"]}}).encode()),
        ("headers/0000/type-info", b'{"type":"theia-swp"}')], gz=True)
    files = [(f"{name}.tar.gz", payload), ("version.txt", name.encode() + b"\n")]
    data = _tar(files, gz=True)
    sha = lambda b: hashlib.sha256(b).hexdigest()  # noqa: E731
    manifest = "".join(f"{sha(d)}  data/0000/{n}\n" for n, d in files).encode() + (
        f"{sha(header)}  header.tar.gz\n{sha(version)}  version\n").encode()
    path.write_bytes(_tar([("version", version), ("manifest", manifest), ("header.tar.gz", header),
                           ("data/0000.tar.gz", data)]))
    return manifest


def _parts(path: Path) -> list[tuple[str, bytes]]:
    with tarfile.open(path, "r:") as t:
        return [(m.name, t.extractfile(m).read()) for m in t.getmembers()]


@pytest.fixture
def station(tmp_path, monkeypatch):
    """gs-api on a loopback port (the host's door) with the signer behind it; the fleet main, where rita is
    listed for release and ada as an operator; a second fleet."""
    import uvicorn
    from gs_api.app import create_app
    a_vault(tmp_path, monkeypatch, fleets=("main", "second"))
    home = tmp_path / "home"
    _, pub = ssh_key(home / ".ssh")
    list_person("main", "rita", pub, roles=("release",))
    _, adas = ssh_key(tmp_path / "ada-ssh")
    list_person("main", "ada", adas)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.time() + 20
    while not server.started:
        assert time.time() < deadline, "gs-api did not start"
        time.sleep(0.05)
    keyfile = tmp_path / "the-hosts-key"
    keyfile.write_text(os.environ["GS_API_KEY"] + "\n")
    yield {"tmp": tmp_path, "url": f"http://127.0.0.1:{port}", "vault": tmp_path / "security-vault",
           "env": {"PATH": os.environ["PATH"], "HOME": str(home), "GS_API": f"http://127.0.0.1:{port}",
                   "GS_API_KEY_FILE": str(keyfile), "THEIA_PERSON": "rita", "THEIA_FLEET": "main",
                   "MENDER_ARTIFACT": os.environ["MENDER_ARTIFACT"]}}
    server.should_exit = True
    t.join(timeout=10)


def _sign(station, *args: str, **env) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(TOOL), *args], env={**station["env"], **env}, capture_output=True,
                          text=True, timeout=120)


def _verifies(pub_pem: bytes, manifest: bytes, sig_b64: bytes) -> bool:
    import base64
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    pub, raw = serialization.load_pem_public_key(pub_pem), base64.b64decode(sig_b64)
    try:
        if isinstance(pub, rsa.RSAPublicKey):
            pub.verify(raw, manifest, padding.PKCS1v15(), hashes.SHA256())
        else:
            pub.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                       manifest, ec.ECDSA(hashes.SHA256()))
        return True
    except InvalidSignature:
        return False


def test_the_tool_adds_the_fleets_signature_and_changes_nothing_else(station):
    src = station["tmp"] / "app.mender"
    manifest = an_update(src)
    before = _parts(src)
    out, pub = station["tmp"] / "signed.mender", station["tmp"] / "release.pub"
    r = _sign(station, str(src), "--out", str(out), "--pubkey-out", str(pub))
    assert r.returncode == 0, r.stderr
    after = _parts(out)
    assert [n for n, _ in after] == ["version", "manifest", "manifest.sig", "header.tar.gz", "data/0000.tar.gz"]
    assert [p for p in after if p[0] != "manifest.sig"] == before and _parts(src) == before     # the given file is as it was
    sig = dict(after)["manifest.sig"]
    assert pub.read_bytes() == (station["vault"] / "main/release/release.pub").read_bytes()
    assert _verifies(pub.read_bytes(), manifest, sig)
    assert not _verifies((station["vault"] / "second/release/release.pub").read_bytes(), manifest, sig)   # line 13
    from gs_vault import store
    row = store.log_lines("main")[-1]
    assert (row["what"], row["for"], row["artifact"], row["result"]) == ("a release signature", "release rita", NAME, "given")
    assert os.environ["GS_API_KEY"] not in r.stdout + r.stderr and "PRIVATE" not in r.stdout + r.stderr
    # in place, when no other place is named
    assert _sign(station, str(src)).returncode == 0 and [n for n, _ in _parts(src)][2] == "manifest.sig"
    r = _sign(station, str(src))                                    # and a signed file is not signed again
    assert r.returncode != 0 and "signed already" in r.stderr


def test_without_a_person_with_the_role_release_the_file_stays_unsigned(station):
    src = station["tmp"] / "app.mender"
    an_update(src)
    before = src.read_bytes()
    ada = str(station["tmp"] / "ada-ssh" / "id_ed25519")
    cases = [({"THEIA_PERSON": "ada", "THEIA_SSH_KEY": ada}, "the role release is not listed for 'ada'"),   # an operator
             ({"THEIA_PERSON": "rita", "THEIA_SSH_KEY": ada}, "no key that is listed"),                      # not her key
             ({"THEIA_PERSON": "nobody"}, "no key that is listed"),
             ({"THEIA_FLEET": "second"}, "no key that is listed"),                                           # not of that fleet
             ({"THEIA_PERSON": ""}, "who signs?"),
             ({"HOME": str(station["tmp"] / "no-home")}, "no SSH key found")]
    for env, why in cases:
        r = _sign(station, str(src), **env)
        assert r.returncode != 0 and why in r.stderr, (env, r.stderr)
        assert src.read_bytes() == before and not list(station["tmp"].glob("*.signing"))
    from gs_vault import store
    assert not [r for f in ("main", "second") for r in store.log_lines(f)
                if r["what"] == "a release signature" and r["result"] == "given"]


def test_the_api_key_and_the_ground_stations_own_calls_obtain_no_release_signature(station):
    """Line 13: with the API key, at the host's door, nothing is signed without a person's signed request."""
    import base64
    import urllib.error
    import urllib.request
    manifest = an_update(station["tmp"] / "app.mender")
    key = os.environ["GS_API_KEY"]

    def post(body: dict, **headers) -> int:
        req = urllib.request.Request(station["url"] + "/api/pki/release-signature", data=json.dumps(body).encode(),
                                     method="POST", headers={"Content-Type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status
        except urllib.error.HTTPError as e:
            assert "public_key_pem" not in json.loads(e.read())          # an answer with a signature has it
            return e.code
    m = base64.b64encode(manifest).decode()
    assert post({"text": "{}", "signature": "", "manifest": m}) == 401                     # the API's gate
    for body in ({"text": "{}", "signature": "", "manifest": m}, {"manifest": m},
                 {"text": json.dumps({"purpose": "release-signature", "fleet": "main", "name": "rita", "artifact": NAME,
                                      "manifest_sha256": hashlib.sha256(manifest).hexdigest(), "time": int(time.time()),
                                      "nonce": "n" * 24}), "signature": "", "manifest": m},
                 {"text": "{}", "signature": "", "manifest": m, "role": "release", "name": "rita"}):
        for marks in ({}, {"X-GS-Door": "page", "X-GS-Caller": "rita", "X-GS-Fleet": "main"}):
            assert post(body, **{"X-GS-Key": key, **marks}) in (403, 422)
    from gs_vault import store
    assert not [r for r in store.log_lines("main") if r["what"] == "a release signature" and r["result"] == "given"]


def test_a_file_that_is_not_what_its_manifest_says_is_not_sent_for_signing(station):
    src = station["tmp"] / "app.mender"
    an_update(src)
    parts = _parts(src)
    bad = station["tmp"] / "bad.mender"
    cases = {"a changed payload": [(n, _tar([(f"{NAME}.tar.gz", b"something else\n"), ("version.txt", NAME.encode() + b"\n")], gz=True)
                                    if n == "data/0000.tar.gz" else d) for n, d in parts],
             "a part too many in the payload": [(n, _tar([(f"{NAME}.tar.gz", b"the application\n"), ("version.txt", NAME.encode() + b"\n"),
                                                          ("extra", b"x")], gz=True) if n == "data/0000.tar.gz" else d) for n, d in parts],
             "another version file": [(n, b'{"format":"mender","version":2}' if n == "version" else d) for n, d in parts],
             "no manifest": [(n, d) for n, d in parts if n != "manifest"],
             "not a tar": None}
    from gs_vault import store
    for what, members in cases.items():
        bad.write_bytes(_tar(members) if members else b"this is no update file")
        r = _sign(station, str(bad))
        assert r.returncode != 0 and "release-sign:" in r.stderr, (what, r.stderr)
    assert not [r for r in store.log_lines("main") if r["what"] == "a release signature"]    # the signer was not asked


def test_no_file_of_the_station_or_its_tools_opens_a_release_key():
    """Line 2 for the release key: the publishing tool read it from a folder of the host until this branch."""
    for f in [*(REPO / "tools").glob("*"), *(REPO / "api" / "gs_api").rglob("*.py"), REPO / "docker-compose.yml"]:
        if f.is_file():
            text = f.read_text(errors="replace")
            assert "artifact-signing-key" not in text, f"{f.relative_to(REPO)} names the release key's old file"
            assert not re.search(r"release[/.]key", text), f"{f.relative_to(REPO)} names the vault's release key"
    publish = (REPO / "tools" / "swp-publish.sh").read_text()
    assert "release-sign.py" in publish and "--key /w/.sign.pem" not in publish


# ── with the pinned update tool (docker) ───────────────────────────────────────────────────────────────────

def _image() -> str:
    m = re.search(r"^IMG=(\S+)", (REPO / "tools" / "swp-publish.sh").read_text(), re.M)
    assert m, "tools/swp-publish.sh no longer names the update tool's image"
    return m.group(1)


@pytest.fixture
def ma(tmp_path):
    """mender-artifact from the image the publishing tool uses, on a folder of this test."""
    if not shutil.which("docker") or subprocess.run(["docker", "image", "inspect", _image()], capture_output=True).returncode != 0:
        pytest.skip(f"NOT RUN: needs docker with the image {_image()}")
    w = tmp_path / "w"
    w.mkdir()
    w.chmod(0o777)
    tmp_path.chmod(0o755)

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["docker", "run", "--rm", "--network", "none", "--memory", "256m", "--user",
                               f"{os.getuid()}:{os.getgid()}", "--entrypoint", "mender-artifact", "-v", f"{w}:/w",
                               _image(), *args], capture_output=True, text=True, timeout=180)
    (w / f"{NAME}.tar.gz").write_bytes(_tar([("bin/app", b"#!/bin/sh\n")], gz=True))
    (w / "version.txt").write_text(NAME + "\n")
    r = run("write", "module-image", "--type", "theia-swp", "--artifact-name", NAME, "--device-type", "t",
            "--file", f"/w/{NAME}.tar.gz", "--file", "/w/version.txt", "--output-path", "/w/unsigned.mender")
    assert r.returncode == 0, r.stderr
    run.w = w
    return run


def test_the_update_tool_accepts_what_this_tool_signed_and_refuses_the_rest(station, ma):
    w = ma.w
    r = _sign(station, str(w / "unsigned.mender"), "--out", str(w / "signed.mender"), "--pubkey-out", str(w / "main.pub"))
    assert r.returncode == 0, r.stderr
    (w / "second.pub").write_bytes((station["vault"] / "second/release/release.pub").read_bytes())
    assert ma("validate", "--key", "/w/main.pub", "/w/signed.mender").returncode == 0
    assert ma("validate", "--key", "/w/second.pub", "/w/signed.mender").returncode != 0      # another fleet's key
    assert ma("validate", "--key", "/w/main.pub", "/w/unsigned.mender").returncode != 0      # no signature
    shown = ma("read", "-k", "/w/main.pub", "/w/signed.mender").stdout
    assert re.search(r"Signature:\s+signed and verified correctly", shown), shown
    # a signature over another manifest, put into this file, is refused
    parts = _parts(w / "signed.mender")
    other = station["tmp"] / "other.mender"
    an_update(other, payload=b"another application\n")
    assert _sign(station, str(other)).returncode == 0
    foreign = dict(_parts(other))["manifest.sig"]
    (w / "forged.mender").write_bytes(_tar([(n, foreign if n == "manifest.sig" else d) for n, d in parts]))
    assert ma("validate", "--key", "/w/main.pub", "/w/forged.mender").returncode != 0


def test_for_a_key_from_before_the_signature_is_byte_for_byte_the_update_tools_own(tmp_path, monkeypatch, ma):
    """A station's release key of today is RSA; PKCS#1 v1.5 has one value for a text and a key, so the file
    `mender-artifact sign` writes with that key must carry the same manifest.sig as ours."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from gs_vault import certs, signer
    PEM = serialization.Encoding.PEM
    old = tmp_path / "old"
    old.mkdir()
    ca_key, ca_crt = certs.new_ca_files("before")
    (old / "ca.key").write_bytes(ca_key), (old / "ca.crt").write_bytes(ca_crt)
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    priv = key.private_bytes(PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption())
    (old / "artifact-signing-key.pem").write_bytes(priv)
    (old / "artifact-verify-key.pem").write_bytes(key.public_key().public_bytes(PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    # the station of the fixture, with a third fleet moved in from those files
    import uvicorn
    from gs_api.app import create_app
    a_vault(tmp_path, monkeypatch, fleets=("main",))
    signer.move_in("before", old, old, [], yes=True)
    home = tmp_path / "home"
    _, pub = ssh_key(home / ".ssh")
    list_person("before", "rita", pub, roles=("release",))
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    while not server.started:
        time.sleep(0.05)
    try:
        keyfile = tmp_path / "k"
        keyfile.write_text(os.environ["GS_API_KEY"])
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "GS_API": f"http://127.0.0.1:{port}",
               "GS_API_KEY_FILE": str(keyfile), "THEIA_PERSON": "rita", "THEIA_FLEET": "before",
               "MENDER_ARTIFACT": os.environ["MENDER_ARTIFACT"]}
        w = ma.w
        r = subprocess.run([sys.executable, str(TOOL), str(w / "unsigned.mender"), "--out", str(w / "ours.mender"),
                            "--pubkey-out", str(w / "pub.pem")], env=env, capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stderr
    finally:
        server.should_exit = True
        t.join(timeout=10)
    (w / "test-key.pem").write_bytes(priv)                 # a key made in this test, for the update tool's own signing
    assert ma("sign", "--key", "/w/test-key.pem", "--output-path", "/w/theirs.mender", "/w/unsigned.mender").returncode == 0
    ours, theirs = _parts(w / "ours.mender"), _parts(w / "theirs.mender")
    assert dict(ours)["manifest.sig"] == dict(theirs)["manifest.sig"]
    assert [n for n, _ in ours] == [n for n, _ in theirs] and ours == theirs          # every part, in the same order
    assert ma("validate", "--key", "/w/pub.pem", "/w/ours.mender").returncode == 0


def _publish(station, out: Path, *args: str, **env) -> subprocess.CompletedProcess:
    e = {**station["env"], "SWP_DOCKER_OPTS": "--memory 256m", "SWP_VERIFY_KEY": str(station["tmp"] / "no-such-key"), **env}
    return subprocess.run(["bash", str(REPO / "tools" / "swp-publish.sh"), "--dry-run", "--out", str(out), *args], env=e,
                          capture_output=True, text=True, timeout=300)


def test_the_publishing_tool_builds_has_signed_and_validates_without_ever_holding_the_key(station, ma):
    """tools/swp-publish.sh --dry-run (everything but the upload): the update is built unsigned, signed by the
    signer for the person, and validated by the update tool with the fleet's public key."""
    w, out = ma.w, station["tmp"] / "out"
    r = _publish(station, out, str(w / "unsigned.mender"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "signed by the fleet's release key for rita + validated with its public half" in r.stdout
    assert re.search(r"Signature:\s+signed and verified correctly", r.stdout), r.stdout
    signed = out / f"{NAME}.mender"
    assert [n for n, _ in _parts(signed)][:3] == ["version", "manifest", "manifest.sig"]
    shutil.copy(signed, w / "published.mender")
    (w / "main.pub").write_bytes((station["vault"] / "main/release/release.pub").read_bytes())
    assert ma("validate", "--key", "/w/main.pub", "/w/published.mender").returncode == 0
    assert os.environ["GS_API_KEY"] not in r.stdout + r.stderr
    # the key the rigs hold is this fleet's: published; another key: refused, and nothing is left in the out folder
    assert _publish(station, station["tmp"] / "out2", str(w / "unsigned.mender"), SWP_VERIFY_KEY=str(w / "main.pub")).returncode == 0
    other = station["vault"] / "second/release/release.pub"
    r = _publish(station, station["tmp"] / "out3", str(w / "unsigned.mender"), SWP_VERIFY_KEY=str(other))
    assert r.returncode == 1 and "is not this fleet's release key" in r.stderr
    assert not list((station["tmp"] / "out3").glob("*.mender"))


def test_the_publishing_tool_publishes_nothing_that_was_not_signed_for_a_person(station, ma):
    w = ma.w
    ada = str(station["tmp"] / "ada-ssh" / "id_ed25519")
    for i, (env, why) in enumerate([({"THEIA_PERSON": ""}, "who signs?"),
                                    ({"THEIA_PERSON": "ada", "THEIA_SSH_KEY": ada}, "the role release is not listed for 'ada'"),
                                    ({"THEIA_PERSON": "rita", "THEIA_SSH_KEY": ada}, "no key that is listed"),
                                    ({"GS_API_KEY_FILE": "", "GS_API_KEY": "not-the-key"}, "401")]):
        out = station["tmp"] / f"refused{i}"
        r = _publish(station, out, str(w / "unsigned.mender"), **env)
        assert r.returncode != 0 and why in r.stderr, (env, r.stderr)
        assert not out.exists() or not list(out.glob("*.mender")), env
    # asked for as a negative test artifact, it is written unsigned and said so
    out = station["tmp"] / "unsigned-out"
    r = _publish(station, out, "--unsigned", str(w / "unsigned.mender"), THEIA_PERSON="")
    assert r.returncode == 0 and "UNSIGNED" in r.stdout
    assert "manifest.sig" not in [n for n, _ in _parts(out / f"{NAME}.unsigned.mender")]


def test_the_station_gives_both_public_halves_of_the_release_key(station, monkeypatch):
    """Step 2, line 15: the working key's and the spare's public halves are what a board is given to trust."""
    import urllib.request
    from gs_vault import spare

    def get() -> dict:
        req = urllib.request.Request(station["url"] + "/api/pki/release-key?fleet=main",
                                     headers={"X-GS-Key": os.environ["GS_API_KEY"]})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    before = get()
    assert before["spare"] == "none" and before["spare_public_key_pem"] == ""
    place = station["tmp"] / "security-vault-spare"
    place.mkdir(mode=0o700)
    monkeypatch.setenv("GS_VAULT_SPARE_DIR", str(place))
    made = spare.make("main", emulated=True)            # (one temporary folder: the same disk, and said so)
    both = get()
    assert both["public_key_pem"] == before["public_key_pem"] == (station["vault"] / "main/release/release.pub").read_text()
    assert both["spare_public_key_pem"] == made["public_key_pem"] == (place / "main" / "release-spare.pub").read_text()
    assert both["spare"] == "emulated" and "PRIVATE" not in json.dumps(both)
    from gs_api import vault_client
    assert [n for n in vault_client.notices() if n.startswith("fleet main: spare: emulated")]


def test_the_tool_writes_nothing_when_the_update_tools_check_of_the_whole_file_refuses(station):
    """release-sign.py lays the signature in and has the update tool check the WHOLE file before anything is written:
    a payload changed after the approval is caught there (vault/tests/test_mender_sign.py shows the update tool
    refusing such a file). Here the update tool changes the payload on its way, as a change after the approval
    would, and refuses; the output is not written and the source is as it was."""
    src = station["tmp"] / "app.mender"
    an_update(src)
    before = src.read_bytes()
    out = station["tmp"] / "signed.mender"
    changer = station["tmp"] / "changer.sh"
    changer.write_text(f"""#!/bin/sh
# the payload is changed after the approval, then the real update tool checks the file
[ "$1" = validate ] || exec {os.environ['MENDER_ARTIFACT']} "$@"
python3 - "$4" <<'PY'
import io, sys, tarfile
p = sys.argv[1]
with tarfile.open(p) as t:
    parts = [(m, t.extractfile(m).read()) for m in t.getmembers()]
buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as t:
    for m, d in parts:
        if m.name.startswith("data/"):
            d = d[:-40] + bytes(40)
        m.size = len(d)
        t.addfile(m, io.BytesIO(d))
open(p, "wb").write(buf.getvalue())
PY
exec {os.environ['MENDER_ARTIFACT']} "$@"
""")
    changer.chmod(0o755)
    r = _sign(station, str(src), "--out", str(out), MENDER_ARTIFACT=str(changer))
    assert r.returncode != 0 and "the update tool refuses the signed file" in r.stderr, r.stderr
    assert not out.exists() and src.read_bytes() == before
    assert not list(station["tmp"].glob("release-sign-*"))
    r = _sign(station, str(src), "--out", str(out))                                     # control: the real tool
    assert r.returncode == 0 and out.is_file(), r.stderr
