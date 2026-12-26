"""The people's door of the ground station (security model, rules N7 and H1).

The door is gs-web: nginx with web/nginx.conf.template. These tests start the REAL template in the pinned
nginx image, in front of a stand-in for gs-api that answers with the X-GS-Key it was given, and try each kind
of caller. The fleet CA, the door's certificate and every caller's certificate are made here, by the signer's
own code; nothing is a real fleet's.

What must hold:
  - no call and no page passes without a verified certificate of the fleet with the role operator;
  - a board's certificate (rig), the ground station's own role (gs), a certificate of another CA and no
    certificate at all are each refused, and gs-api is not reached;
  - a key that a caller sends changes nothing: without the certificate it is refused, with it the door's own
    key replaces it;
  - with an operator's certificate the page and the API work;
  - the door refuses to start on every interface, and without its certificate;
  - no published port of the compose files is on every interface, and the host's door is loopback, written out.

Needs docker and the nginx image of web/Dockerfile. Where they are missing the door's cases are skipped, by
name and with the reason; the compose file's cases always run.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import time
import uuid
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WEB = REPO / "web"
DOOR_KEY = "the-doors-own-key"
STUB_CONF = """
server {
    listen 8080;
    location / { default_type application/json; return 200 '{"key": "$http_x_gs_key", "uri": "$request_uri", "door": "$http_x_gs_door", "caller": "$http_x_gs_caller"}'; }
}
"""


def _nginx_image() -> str:
    m = re.search(r"^FROM (nginx:\S+)", (WEB / "Dockerfile").read_text(), re.M)
    assert m, "web/Dockerfile no longer starts its serving stage from an nginx image"
    return m.group(1).split("@")[0]


def _docker(*args: str, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=timeout)


def _have_docker() -> str:
    """'' when the door can be started here, else the reason it cannot."""
    if not shutil.which("docker"):
        return "docker is not installed"
    if _docker("info", check=False).returncode != 0:
        return "the docker daemon does not answer"
    if _docker("image", "inspect", _nginx_image(), check=False).returncode != 0:
        if _docker("pull", "-q", _nginx_image(), check=False, timeout=600).returncode != 0:
            return f"the image {_nginx_image()} is not here and cannot be pulled"
    return ""


def _key_and_csr(cn: str):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])).sign(key, hashes.SHA256()))
    return (key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode(),
            csr.public_bytes(serialization.Encoding.PEM).decode())


def _fleet(tmp: Path, monkeypatch, name: str) -> dict:
    """A fleet CA under tmp/<name>, the door's certificate, and one caller per role. Returns the file paths."""
    from gs_api import hostpki
    from gs_api.routers import pki
    monkeypatch.setenv("GS_PKI_DIR", str(tmp / name / "ca"))
    out = {"web": hostpki.make_web_cert(["localhost"], ["127.0.0.1"])}
    for role, who in (("operator", "alice"), ("rig", "unit-0001"), ("gs", "fleet-gs")):
        key, csr = _key_and_csr(who)
        d = tmp / name / role
        d.mkdir(parents=True)
        (d / "key.pem").write_text(key)
        (d / "crt.pem").write_text(pki.issue(pki.SignRequest(device_id=who, role=role, csr_pem=csr))["cert_pem"])
        out[role] = d
    return out


@pytest.fixture(scope="module")
def door(tmp_path_factory):
    why = _have_docker()
    if why:
        pytest.skip(f"NOT RUN: the web door's cases need docker with {_nginx_image()}: {why}")
    tmp = tmp_path_factory.mktemp("door")
    mp = pytest.MonkeyPatch()
    try:
        ours = _fleet(tmp, mp, "ours")
        theirs = _fleet(tmp, mp, "another-fleet")
    finally:
        mp.undo()
    (tmp / "stub.conf").write_text(STUB_CONF)
    for p in tmp.rglob("*"):                       # the containers' users must read them
        p.chmod(0o755 if p.is_dir() else 0o644)
    tmp.chmod(0o755)
    tag = "gsdoor-" + uuid.uuid4().hex[:8]
    net, stub, web = tag + "-net", tag + "-api", tag + "-web"
    image = _nginx_image()
    _docker("network", "create", net)
    try:
        _docker("run", "-d", "--rm", "--name", stub, "--network", net, "--network-alias", "gs-api",
                "--memory", "64m", "-v", f"{tmp / 'stub.conf'}:/etc/nginx/conf.d/default.conf:ro", image)
        _docker("run", "-d", "--name", web, "--network", net, "--memory", "64m",
                "-p", "127.0.0.1::8443", "-e", f"GS_API_KEY={DOOR_KEY}", "-e", "GS_BIND=127.0.0.1",
                "-v", f"{WEB / 'nginx.conf.template'}:/etc/nginx/templates/default.conf.template:ro",
                "-v", f"{WEB / '10-door-guard.sh'}:/docker-entrypoint.d/10-door-guard.sh:ro",
                "-v", f"{ours['web']}:/run/gs-web-tls:ro", image)
        port = int(_docker("port", web, "8443/tcp").stdout.strip().rsplit(":", 1)[1])
        ready = {"port": port, "ours": ours, "theirs": theirs, "image": image, "tmp": tmp, "web": web}
        deadline = time.time() + 30
        while True:                                   # the published port accepts before nginx listens behind it
            try:
                _call(ready, None)
                break
            except (OSError, ssl.SSLError):
                if time.time() > deadline:
                    raise AssertionError("the door did not start:\n" + _docker("logs", web, check=False).stderr)
                time.sleep(0.3)
        yield ready
    finally:
        _docker("rm", "-f", web, stub, check=False)
        _docker("network", "rm", net, check=False)


def _call(door, who: Path | None, path: str = "/api/fleet", headers: dict | None = None, ca: Path | None = None):
    """One GET through the door as `who` (a directory with key.pem and crt.pem, or None for no certificate).
    Returns (status, body)."""
    ctx = ssl.create_default_context(cafile=str((ca or door["ours"]["web"]) / "ca.crt"))
    ctx.verify_flags |= ssl.VERIFY_X509_STRICT              # as Python checks by itself from 3.13 on
    if who is not None:
        ctx.load_cert_chain(str(who / "crt.pem"), str(who / "key.pem"))
    c = http.client.HTTPSConnection("127.0.0.1", door["port"], context=ctx, timeout=20)
    try:
        c.request("GET", path, headers=headers or {})
        r = c.getresponse()
        return r.status, r.read().decode(errors="replace")
    finally:
        c.close()


def _refused(status: int, body: str) -> None:
    assert status == 403, (status, body)
    assert '"key"' not in body, "the call reached gs-api: " + body
    assert "role operator" in json.loads(body)["detail"]


def test_an_operator_passes_and_the_door_adds_its_own_key(door):
    status, body = _call(door, door["ours"]["operator"], "/api/deployments?x=1")
    assert status == 200 and json.loads(body) == {"key": DOOR_KEY, "uri": "/api/deployments?x=1",
                                                  "door": "page", "caller": "alice"}


def test_an_operator_gets_the_page(door):
    status, body = _call(door, door["ours"]["operator"], "/")
    assert status == 200 and "<html" in body.lower()


def test_the_doors_certificate_is_of_the_fleet_and_a_servers_only(door):
    """The tools check the door against the fleet CA they hold (the calls above did, by name and address);
    the door's key is no caller's key: its certificate cannot authenticate a client."""
    from cryptography import x509
    from cryptography.x509.oid import ExtendedKeyUsageOID
    crt = x509.load_pem_x509_certificate((door["ours"]["web"] / "web.crt").read_bytes())
    eku = crt.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(eku) == [ExtendedKeyUsageOID.SERVER_AUTH]
    with pytest.raises(ssl.SSLError):                    # and a client that trusts another CA does not accept it
        _call(door, door["ours"]["operator"], ca=door["theirs"]["web"])


def test_no_certificate_no_call_and_no_page(door):
    for path in ("/api/fleet", "/api/health", "/", "/index.html"):
        _refused(*_call(door, None, path))


@pytest.mark.parametrize("role", ["rig", "gs"])
def test_a_certificate_of_the_fleet_that_is_not_an_operators_is_refused(door, role):
    """A board is no person, and the ground station's own services do not come in by the page."""
    for path in ("/api/fleet", "/"):
        _refused(*_call(door, door["ours"][role], path))


def test_an_operator_of_another_fleet_is_refused(door):
    try:
        status, body = _call(door, door["theirs"]["operator"])
    except (ssl.SSLError, ConnectionError):
        return                                           # refused in the handshake
    _refused(status, body)


def test_a_key_in_a_callers_hand_changes_nothing(door):
    # the right key, no certificate: refused
    _refused(*_call(door, None, headers={"X-GS-Key": DOOR_KEY}))
    # the right key, a board's certificate: refused
    _refused(*_call(door, door["ours"]["rig"], headers={"X-GS-Key": DOOR_KEY}))
    # an operator who sends a key of their own: the door's key replaces it
    status, body = _call(door, door["ours"]["operator"], headers={"X-GS-Key": "a-callers-own-key"})
    assert status == 200 and json.loads(body) == {"key": DOOR_KEY, "uri": "/api/fleet", "door": "page", "caller": "alice"}


def test_the_page_tells_gs_api_who_asks_and_a_caller_cannot_say_otherwise(door):
    """The page's mark and the verified name are the page's own: what a caller sends in their place is dropped."""
    for sent in ({"X-GS-Door": "", "X-GS-Caller": "bob"}, {"X-GS-Door": "host", "X-GS-Caller": "fleet-gs"},
                 {"X-GS-Caller": ""}):
        status, body = _call(door, door["ours"]["operator"], headers=sent)
        got = json.loads(body)
        assert status == 200 and (got["door"], got["caller"]) == ("page", "alice"), (sent, got)


def test_the_scriptable_tool_passes_with_the_operators_files_and_sends_no_key(door, monkeypatch):
    """tools/gs.py through the real door: the three files operator-cert.sh writes, and the host's key, which
    the tool holds back and the door would drop anyway."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("gs_tool_at_the_door", REPO / "tools" / "gs.py")
    gs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gs)
    op = door["ours"]["operator"]
    monkeypatch.setenv("THEIA_GS_CA", str(door["ours"]["web"] / "ca.crt"))
    monkeypatch.setenv("THEIA_GS_CERT", str(op / "crt.pem"))
    monkeypatch.setenv("THEIA_GS_CERT_KEY", str(op / "key.pem"))
    base = f"https://localhost:{door['port']}"
    assert gs.GS(base, "a-callers-own-key")._req("GET", "/devices") == {"key": DOOR_KEY, "uri": "/api/devices",
                                                                        "door": "page", "caller": "alice"}
    monkeypatch.setenv("THEIA_GS_CERT", str(door["ours"]["rig"] / "crt.pem"))          # a board's certificate
    monkeypatch.setenv("THEIA_GS_CERT_KEY", str(door["ours"]["rig"] / "key.pem"))
    with pytest.raises(SystemExit) as e:
        gs.GS(base, "a-callers-own-key")._req("GET", "/devices")
    assert "403" in str(e.value) and "role operator" in str(e.value)


def test_the_door_speaks_tls_only(door):
    c = http.client.HTTPConnection("127.0.0.1", door["port"], timeout=20)
    try:
        c.request("GET", "/api/fleet", headers={"X-GS-Key": DOOR_KEY})
        r = c.getresponse()
        body = r.read().decode(errors="replace")
    finally:
        c.close()
    assert r.status == 400 and '"key"' not in body


def _starts(door, *extra: str, tls: bool = True) -> subprocess.CompletedProcess:
    """Start the door once with other settings and wait for it to end (nginx -t in place of serving)."""
    args = ["run", "--rm", "--memory", "64m", "-e", f"GS_API_KEY={DOOR_KEY}", *extra,
            "-v", f"{WEB / 'nginx.conf.template'}:/etc/nginx/templates/default.conf.template:ro",
            "-v", f"{WEB / '10-door-guard.sh'}:/docker-entrypoint.d/10-door-guard.sh:ro",
            "--add-host", "gs-api:127.0.0.1"]
    if tls:
        args += ["-v", f"{door['ours']['web']}:/run/gs-web-tls:ro"]
    return _docker(*args, door["image"], "nginx", "-t", check=False)


@pytest.mark.parametrize("bind", ["0.0.0.0", "::", "[::]", "*", ""])
def test_the_door_refuses_to_start_on_every_interface(door, bind):
    r = _starts(door, "-e", f"GS_BIND={bind}")
    assert r.returncode != 0 and "every interface" in r.stderr, r.stderr


def test_the_door_refuses_to_start_without_a_bind_address(door):
    r = _starts(door)
    assert r.returncode != 0 and "every interface" in r.stderr, r.stderr


def test_the_door_refuses_to_start_without_its_certificate(door):
    r = _starts(door, "-e", "GS_BIND=127.0.0.1", tls=False)
    assert r.returncode != 0 and "no certificate of the fleet" in r.stderr, r.stderr


def test_the_door_starts_on_an_address(door):
    r = _starts(door, "-e", "GS_BIND=192.0.2.10")
    assert r.returncode == 0, r.stderr


# ── the compose files: no door on every interface (these need no docker) ──────────────────────────────────

def _published(compose: Path) -> list[tuple[str, str]]:
    doc = yaml.safe_load(compose.read_text())
    return [(name, str(p)) for name, svc in (doc.get("services") or {}).items() for p in (svc.get("ports") or [])]


@pytest.mark.parametrize("compose", ["docker-compose.yml", "docker-compose.override.yml"])
def test_no_published_port_is_on_every_interface(compose):
    """Every published port names its host address: 127.0.0.1 written out, or a variable whose default is
    127.0.0.1. A bare "port:port" would be every interface."""
    ports = _published(REPO / compose)
    assert ports, f"{compose} publishes nothing?"
    for svc, p in ports:
        assert re.match(r"^(127\.0\.0\.1|\$\{[A-Z0-9_]+:-127\.0\.0\.1\}):", p), f"{compose}: {svc} publishes {p!r}"


def test_the_hosts_door_is_loopback_written_out_and_the_peoples_door_is_tls():
    ports = dict(_published(REPO / "docker-compose.yml"))
    assert re.match(r"^127\.0\.0\.1:\$\{GS_HOST_PORT:-\d+\}:8080$", ports["gs-api"]), ports["gs-api"]
    assert ports["gs-web"].endswith(":8443") and ports["gs-web"].startswith("${GS_BIND:-127.0.0.1}:")
    template = (WEB / "nginx.conf.template").read_text()
    listens = re.findall(r"^\s*listen\s+([^;]+);", template, re.M)
    assert listens == ["8443 ssl"], f"the door listens on {listens}"
    assert "ssl_verify_client       on;" in template
    web = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]["gs-web"]
    assert web["environment"]["GS_BIND"] == "${GS_BIND:-127.0.0.1}"     # what the guard reads is what is published


def test_the_station_comes_back_after_a_reboot():
    services = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]
    assert sorted(services) == ["colony-api", "gs-api", "gs-s3", "gs-web"]
    assert {n: s.get("restart") for n, s in services.items()} == dict.fromkeys(services, "unless-stopped")


def test_the_host_door_refuses_without_the_key(tmp_path, monkeypatch):
    """gs-api itself, which the host's door publishes: no key, no answer (health apart)."""
    monkeypatch.setenv("GS_PKI_DIR", str(tmp_path / "fleet-ca"))
    from fastapi.testclient import TestClient
    from gs_api.app import create_app
    c = TestClient(create_app())
    assert c.get("/api/pki/ca").status_code == 401
    assert c.get("/api/pki/ca", headers={"X-GS-Key": "not-the-key"}).status_code == 401
    assert c.get("/api/pki/ca", headers={"X-GS-Key": os.environ["GS_API_KEY"]}).status_code == 200
