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
    client_max_body_size 0;
    # an API that reads what it is sent to the end, and then answers
    location / { proxy_pass http://127.0.0.1:8081; proxy_pass_request_body off; proxy_set_header Content-Length ""; }
}
server {
    listen 127.0.0.1:8081;
    location / { default_type application/json; return 200 '{"key": "$http_x_gs_key", "uri": "$request_uri", "door": "$http_x_gs_door", "caller": "$http_x_gs_caller", "fleet": "$http_x_gs_fleet", "role": "$http_x_gs_role"}'; }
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


def _fleet(tmp: Path, monkeypatch, name: str, kind: str = "production") -> dict:
    """A fleet of the vault under tmp, the door's certificate, and one caller per role. Returns the file paths."""
    from vaulthelp import a_vault, any_cert, web_cert
    a_vault(tmp, monkeypatch, fleets=(name,), kind=kind)
    out = {"web": web_cert(["localhost"], ["127.0.0.1"], fleet=name)}
    for role, who in (("operator", "alice"), ("rig", "unit-0001"), ("gs", "fleet-gs"), ("station", "station-01")):
        key, csr = _key_and_csr(who)
        d = tmp / name / role
        d.mkdir(parents=True)
        (d / "key.pem").write_text(key)
        (d / "crt.pem").write_text(any_cert(who, role, csr, fleet=name)["cert_pem"])
        out[role] = d
    return out


@pytest.fixture(scope="module")
def door(tmp_path_factory):
    why = _have_docker()
    if why:
        pytest.skip(f"NOT RUN: the web door's cases need docker with {_nginx_image()}: {why}")
    tmp = tmp_path_factory.mktemp("door")
    mp = pytest.MonkeyPatch()
    ours = _fleet(tmp, mp, "ours")                 # the station's first fleet: who comes by the address means it
    theirs = _fleet(tmp, mp, "another-fleet", "development")   # a second fleet of the same station, with a page of its own
    (tmp / "stub.conf").write_text(STUB_CONF)
    # a person of each fleet, listed by the fleet owner with their SSH key (kept outside the folders that the
    # containers read: ssh-keygen does not sign with a private key that others can read)
    from vaulthelp import list_person, ssh_key
    people = tmp_path_factory.mktemp("ssh")
    for fleet_name, who in (("ours", ours), ("another-fleet", theirs)):
        who["ssh"], pub = ssh_key(people / fleet_name)
        list_person(fleet_name, "pat", pub)
    for p in tmp.rglob("*"):                       # the containers' users must read them
        p.chmod(0o755 if p.is_dir() else 0o644)
    tmp.chmod(0o755)
    tag = "gsdoor-" + uuid.uuid4().hex[:8]
    net, stub, web, shut = tag + "-net", tag + "-api", tag + "-web", tag + "-shut"
    image = _nginx_image()
    _docker("network", "create", net)
    server = None
    try:
        # the signer itself, on this test network's own address of the host: the door asks it by name
        gateway = _docker("network", "inspect", "-f", "{{(index .IPAM.Config 0).Gateway}}", net).stdout.strip()
        import threading
        import uvicorn
        from gs_vault.app import app as signer_app
        server = uvicorn.Server(uvicorn.Config(signer_app, host=gateway, port=8080, log_level="error"))
        threading.Thread(target=server.run, daemon=True).start()
        _docker("run", "-d", "--rm", "--name", stub, "--network", net, "--network-alias", "gs-api",
                "--memory", "64m", "-v", f"{tmp / 'stub.conf'}:/etc/nginx/conf.d/default.conf:ro", image)
        _docker("run", "-d", "--name", web, "--network", net, "--memory", "64m", "--add-host", f"gs-vault:{gateway}",
                "-p", "127.0.0.1::8443", *_door_args(tmp / "web-tls", rate="6000r/m"), image)
        # a second door whose signer does not answer (nothing listens there); it has the rate of the image
        _docker("run", "-d", "--name", shut, "--network", net, "--memory", "64m", "--add-host", "gs-vault:127.0.0.1",
                "-p", "127.0.0.1::8443", *_door_args(tmp / "web-tls"), image)
        ready = {"port": _port(web), "shut_port": _port(shut), "ours": ours, "theirs": theirs, "image": image,
                 "tmp": tmp, "web": web, "tls": tmp / "web-tls", "vault": tmp / "security-vault"}
        deadline = time.time() + 30
        while True:                                   # the published port accepts before nginx listens behind it
            try:
                if _call(ready, ours["operator"])[0] == 200:      # and the signer answers behind the door
                    break
            except (OSError, ssl.SSLError):
                pass
            if time.time() > deadline:
                raise AssertionError("the door did not start:\n" + _docker("logs", web, check=False).stderr)
            time.sleep(0.3)
        yield ready
    finally:
        if server is not None:
            server.should_exit = True
        _docker("rm", "-f", web, shut, stub, check=False)
        _docker("network", "rm", net, check=False)
        mp.undo()


def _default_rate() -> str:
    """The rate of the open place as web/Dockerfile sets it."""
    m = re.search(r"^ENV GS_PERSON_RATE=(\S+)", (WEB / "Dockerfile").read_text(), re.M)
    assert m, "web/Dockerfile no longer sets GS_PERSON_RATE"
    return m.group(1)


def _door_args(tls: Path | None, bind: str | None = "127.0.0.1", rate: str = "") -> list[str]:
    """The door as web/Dockerfile builds it, from the files of this tree."""
    args = ["-e", f"GS_API_KEY={DOOR_KEY}", "-e", f"GS_PERSON_RATE={rate or _default_rate()}",
            "-v", f"{WEB / 'nginx.conf.template'}:/etc/nginx/templates/default.conf.template:ro",
            "-v", f"{WEB / 'fleet-server.conf.in'}:/etc/nginx/fleet-server.conf.in:ro",
            "-v", f"{WEB / 'gs-ask-the-signer.conf'}:/etc/nginx/gs-ask-the-signer.conf:ro",
            "-v", f"{WEB / 'gs-ask-the-signer-station.conf'}:/etc/nginx/gs-ask-the-signer-station.conf:ro",
            "-v", f"{WEB / 'gs-ask-the-signer-deed.conf'}:/etc/nginx/gs-ask-the-signer-deed.conf:ro",
            "-v", f"{WEB / '10-door-guard.sh'}:/docker-entrypoint.d/10-door-guard.sh:ro"]
    if bind is not None:
        args += ["-e", f"GS_BIND={bind}"]
    if tls is not None:
        args += ["-v", f"{tls}:/run/gs-web-tls:ro"]
    return args


def _port(container: str) -> int:
    return int(_docker("port", container, "8443/tcp").stdout.strip().rsplit(":", 1)[1])


def _attacker(who: Path | None, tls: ssl.TLSVersion | None = None) -> ssl.SSLContext:
    """A TLS client that does not care whose page answers, with `who`'s certificate in hand."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    if tls is not None:
        ctx.minimum_version = ctx.maximum_version = tls
    if who is not None:
        ctx.load_cert_chain(str(who / "crt.pem"), str(who / "key.pem"))
    return ctx


def _raw(door, who: Path | None, sni: str | None, host: str, path: str = "/api/fleet", session=None,
         tls: ssl.TLSVersion | None = None, ctx: ssl.SSLContext | None = None, seen: dict | None = None):
    """One GET as somebody who picks the server name of the TLS connection and the Host line apart.
    Returns (status, body, the TLS session); `seen` gets whether the server took the offered session up."""
    import socket
    ctx = ctx or _attacker(who, tls)
    with socket.create_connection(("127.0.0.1", door["port"]), timeout=20) as sock:
        with ctx.wrap_socket(sock, server_hostname=sni, session=session) as t:
            t.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
            data = b""
            while chunk := t.recv(65536):
                data += chunk
            if seen is not None:
                seen["reused"] = t.session_reused
            head, _, body = data.partition(b"\r\n\r\n")
            return int(head.split()[1]), body.decode(errors="replace"), t.session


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


OURS = {"key": DOOR_KEY, "door": "page", "caller": "alice", "fleet": "ours", "role": "operator"}


def test_an_operator_passes_and_the_door_adds_its_own_key(door):
    status, body = _call(door, door["ours"]["operator"], "/api/deployments?x=1")
    assert status == 200 and json.loads(body) == {**OURS, "uri": "/api/deployments?x=1"}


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
    assert status == 200 and json.loads(body) == {**OURS, "uri": "/api/fleet"}


def test_the_page_tells_gs_api_who_asks_and_a_caller_cannot_say_otherwise(door):
    """The page's mark and the verified name are the page's own: what a caller sends in their place is dropped."""
    for sent in ({"X-GS-Door": "", "X-GS-Caller": "bob"}, {"X-GS-Door": "host", "X-GS-Caller": "fleet-gs"},
                 {"X-GS-Caller": ""}, {"X-GS-Fleet": "another-fleet"}, {"X-Client-Cert": "x", "X-GS-Fleet": ""}):
        status, body = _call(door, door["ours"]["operator"], headers=sent)
        got = json.loads(body)
        assert status == 200 and (got["door"], got["caller"], got["fleet"]) == ("page", "alice", "ours"), (sent, got)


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
    assert gs.GS(base, "a-callers-own-key")._req("GET", "/devices") == {**OURS, "uri": "/api/devices"}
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


def _starts(door, *extra: str, tls: bool | Path = True) -> subprocess.CompletedProcess:
    """Start the door once with other settings and wait for it to end (nginx -t in place of serving)."""
    args = ["run", "--rm", "--memory", "64m", *extra, *_door_args(tls if isinstance(tls, Path) else door["tls"] if tls else None, bind=None),
            "--add-host", "gs-api:127.0.0.1", "--add-host", "gs-vault:127.0.0.1"]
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
    assert r.returncode != 0 and "no fleet has a page certificate" in r.stderr, r.stderr


def test_the_door_starts_on_an_address(door):
    r = _starts(door, "-e", "GS_BIND=192.0.2.10")
    assert r.returncode == 0 and "2 fleet(s) served; by the address: 'ours'" in r.stdout + r.stderr, r.stderr


def test_the_door_does_not_start_when_a_fleets_files_are_not_whole_or_the_first_fleet_has_none(door, tmp_path):
    import shutil as sh
    half = tmp_path / "half"
    sh.copytree(door["tls"], half)
    (half / "another-fleet" / "web.key").unlink()
    r = _starts(door, "-e", "GS_BIND=127.0.0.1", tls=half)
    assert r.returncode != 0 and "no certificate of the fleet 'another-fleet'" in r.stderr, r.stderr
    alone = tmp_path / "alone"                           # only the second fleet has a page: nobody's default
    sh.copytree(door["tls"], alone)
    sh.rmtree(alone / "ours")
    r = _starts(door, "-e", "GS_BIND=127.0.0.1", tls=alone)
    assert r.returncode != 0 and "the station's first fleet ('ours') has no page certificate" in r.stderr, r.stderr
    for p in (half, alone):
        for q in [p, *p.rglob("*")]:
            q.chmod(0o755 if q.is_dir() else 0o644)


# ── two fleets on one page: the fleet is the certificate's, never the block's (security model, A1) ────────

B = "another-fleet.gs.fleet.theia"
A = "ours.gs.fleet.theia"


def test_each_fleets_person_passes_in_their_own_fleets_block(door):
    status, body, _ = _raw(door, door["theirs"]["operator"], B, B)
    got = json.loads(body)
    assert status == 200 and (got["fleet"], got["caller"]) == ("another-fleet", "alice")
    status, body, _ = _raw(door, door["ours"]["operator"], A, A)
    assert status == 200 and json.loads(body)["fleet"] == "ours"


@pytest.mark.parametrize("path", ["/api/fleet", "/", "/index.html"])
def test_a_person_of_one_fleet_who_comes_by_the_address_and_names_the_other_fleets_host_is_refused(door, path):
    """theia's trial: with no server name the TLS connection is the first fleet's, the certificate verifies,
    and the Host line takes the request into the other fleet's block. The signer is asked with that block's
    fleet and says no."""
    status, body, _ = _raw(door, door["ours"]["operator"], None, B, path)
    assert status == 403 and '"key"' not in body, (status, body)
    status, body, _ = _raw(door, door["ours"]["operator"], None, A, path)      # their own block: let in
    assert status == 200


@pytest.mark.parametrize("who, sni, host", [("ours", B, B), ("ours", B, A), ("ours", A, B),
                                            ("theirs", A, A), ("theirs", A, B), ("theirs", None, B),
                                            ("theirs", None, A), ("theirs", None, "127.0.0.1")])
def test_no_crossing_of_server_name_and_host_line_lets_a_person_into_the_other_fleet(door, who, sni, host):
    try:
        status, body, _ = _raw(door, door[who]["operator"], sni, host)
    except (ssl.SSLError, ConnectionError):
        return                                           # refused in the handshake
    assert status in (400, 403, 421) and '"key"' not in body, (who, sni, host, status, body)


@pytest.mark.parametrize("tls", [ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3])
def test_a_tls_session_made_in_one_fleet_is_not_taken_up_in_the_other(door, tls):
    """theia's trial: a session made by the address with our person's certificate, offered again under the
    other fleet's server name, would carry that certificate into the other fleet's block without a new proof.
    The door takes no session up: every connection is a new handshake under the server name it came with."""
    ctx, seen = _attacker(door["ours"]["operator"], tls), {}
    status, _, session = _raw(door, None, None, A, ctx=ctx)
    assert status == 200
    for sni, host in ((B, B), (B, A), (None, A)):
        try:
            status, body, _ = _raw(door, None, sni, host, session=session, ctx=ctx, seen=seen)
        except (ssl.SSLError, ConnectionError):
            continue
        assert seen["reused"] is False, (sni, host)
        if sni == B:
            assert status in (400, 403, 421) and '"key"' not in body, (host, status, body)


def test_a_struck_certificate_is_refused_at_the_next_call(door):
    from cryptography import x509
    crt = x509.load_pem_x509_certificate((door["theirs"]["operator"] / "crt.pem").read_bytes())
    struck = door["vault"] / "another-fleet" / "register" / "struck"
    assert _raw(door, door["theirs"]["operator"], B, B)[0] == 200
    struck.write_text(format(crt.serial_number, "x") + "\n")
    try:
        assert _raw(door, door["theirs"]["operator"], B, B)[0] == 403
        assert _raw(door, door["theirs"]["operator"], B, B, "/")[0] == 403
    finally:
        struck.unlink()
    assert _raw(door, door["theirs"]["operator"], B, B)[0] == 200


def test_when_the_signer_does_not_answer_the_door_is_shut_and_says_so(door):
    shut = {**door, "port": door["shut_port"]}
    for path in ("/api/fleet", "/"):
        status, body = _call(shut, door["ours"]["operator"], path)
        assert status == 503 and "signer" in json.loads(body)["detail"] and '"key"' not in body
    _refused(*_call(shut, None))                         # and without a certificate it is a plain no, as ever


def test_every_place_of_the_page_that_serves_something_asks_the_signer_first():
    """Read from the configuration as it is written: a location that serves and does not ask would be open."""
    block = (WEB / "fleet-server.conf.in").read_text()
    places = re.findall(r"^    location\s+([^{]+?)\s*\{(.*?)^    \}", block, re.M | re.S)
    serving = {name: body for name, body in places if not name.startswith("@")}
    assert sorted(serving) == ["/", "/api/", "= /_deed", "= /_who", "= /_who_station", "= /api/assets", "= /api/pki/board-certificate",
                               "= /api/pki/update-key", "= /api/rigs", "= /asset-deed/state", "= /asset-deed/store",
                               "= /vault/person-certificate", "= /vault/release-signature"]
    assert "internal;" in serving.pop("= /_who") and "roles=operator;" in block
    station = serving.pop("= /_who_station")
    assert "internal;" in station and re.findall(r"proxy_pass\s+(\S+);", station) == ["http://gs-vault:8080/v1/check?roles=operator,station"]
    # the station's one call: POST only, its own question to the signer, and the file it includes is the
    # common one with that question and nothing else changed
    rigs = serving.pop("= /api/rigs")
    board = serving.pop("= /api/pki/board-certificate")                 # its second call: a unit's certificate for a pack
    ukey = serving.pop("= /api/pki/update-key")                         # its third: the unit's update key
    for loc, path in ((rigs, "/api/rigs"), (board, "/api/pki/board-certificate"), (ukey, "/api/pki/update-key")):
        assert "if ($request_method != POST) { return 405; }" in loc and "include /etc/nginx/gs-ask-the-signer-station.conf;" in loc
        assert "gs-ask-the-signer.conf" not in loc and re.findall(r"proxy_pass\s+(\S+);", loc) == [f"http://gs-api:8080{path}"]
        for header in ("X-GS-Door \"page\"", "X-GS-Fleet $gs_fleet", "X-GS-Caller $gs_caller", "X-GS-Role $gs_role"):
            assert f"proxy_set_header {header};" in loc and f"proxy_set_header {header};" in serving["/api/"], header
    def lines(f):
        return [x.strip() for x in (WEB / f).read_text().splitlines() if x.strip() and not x.lstrip().startswith("#")]
    assert lines("gs-ask-the-signer-station.conf") == [x.replace("/_who;", "/_who_station;") for x in lines("gs-ask-the-signer.conf")]
    assert "gs-ask-the-signer-station.conf" in (WEB / "Dockerfile").read_text()
    # the one open place: it hands the request to the signer's route of that name and does nothing else
    opened = serving.pop("= /vault/person-certificate")
    assert "gs-ask-the-signer.conf" not in opened and "GS_API_KEY" not in opened and "gs-api" not in opened
    assert re.findall(r"proxy_pass\s+(\S+);", opened) == ["http://gs-vault:8080/v1/person-certificate"]
    for line in ("if ($request_method != POST) { return 405; }", "limit_req zone=gs_person", "client_max_body_size 16k;",
                 'proxy_set_header X-GS-Fleet "@FLEET@";', 'proxy_set_header X-GS-Key "";'):
        assert line in opened, line
    # the second open place: the same shape, for the signer's release route, with room for a manifest
    released = serving.pop("= /vault/release-signature")
    assert "gs-ask-the-signer.conf" not in released and "GS_API_KEY" not in released and "gs-api" not in released
    assert re.findall(r"proxy_pass\s+(\S+);", released) == ["http://gs-vault:8080/v1/release-signature"]
    for line in ("if ($request_method != POST) { return 405; }", "limit_req zone=gs_person", "client_max_body_size 256k;",
                 'proxy_set_header X-GS-Fleet "@FLEET@";', 'proxy_set_header X-GS-Key "";', 'proxy_set_header X-Client-Cert "";'):
        assert line in released, line
    # the third and the fourth: the signer is asked about the signed deed, and the API gets its answer and the deed
    question = serving.pop("= /_deed")
    assert "internal;" in question and re.findall(r"proxy_pass\s+(\S+);", question) == ["http://gs-vault:8080/v1/asset-deed"]
    assert 'proxy_set_header X-GS-Fleet "@FLEET@";' in question and "proxy_pass_request_body off;" in question
    assert lines("gs-ask-the-signer-deed.conf")[0] == "auth_request     /_deed;"
    for what, size in (("store", "4g"), ("state", "1k")):
        loc = serving.pop(f"= /asset-deed/{what}")
        assert re.findall(r"proxy_pass\s+(\S+);", loc) == [f"http://gs-api:8080/api/asset-deed/{what}"]
        for line in ("if ($request_method != POST) { return 405; }", "limit_req zone=gs_person", f"client_max_body_size {size};",
                     "include /etc/nginx/gs-ask-the-signer-deed.conf;", 'proxy_set_header X-GS-Door "page";', "proxy_set_header X-GS-Fleet $gs_fleet;",
                     "proxy_set_header X-GS-Caller $gs_caller;", "proxy_set_header X-GS-Role $gs_role;", "proxy_set_header X-GS-Deed $http_x_gs_deed;"):
            assert line in loc, (what, line)
    # the depot's uploads: the door of /api/ in everything but the size of the body
    upload = serving["= /api/assets"]
    heads = lambda b: sorted(re.findall(r"proxy_set_header\s+(.+?);", b))  # noqa: E731
    assert heads(upload) == heads(serving["/api/"]) and re.findall(r"client_max_body_size\s+(\S+);", upload) == ["4g"]
    assert re.findall(r"proxy_pass\s+(\S+);", upload) == ["http://gs-api:8080/api/assets$is_args$args"]
    assert "client_max_body_size" not in serving["/api/"] and "client_max_body_size" not in serving["/"]
    # everywhere else the no comes first, in the location, and before the signer is asked
    ask = [x.strip() for x in (WEB / "gs-ask-the-signer.conf").read_text().splitlines() if x.strip() and not x.lstrip().startswith("#")]
    assert ask[:2] == ["if ($ssl_client_verify != SUCCESS) { return 403; }", "auth_request     /_who;"]
    assert re.search(r"^\s*ssl_verify_client\s+optional;", block, re.M)
    for name, body in serving.items():
        assert "include /etc/nginx/gs-ask-the-signer.conf;" in body, f"location {name} serves without asking"
    assert "auth_request     /_who;" in (WEB / "gs-ask-the-signer.conf").read_text()
    assert not re.search(r"^\s*(return|proxy_pass|try_files|root|alias)\b(?!.*html;)", re.sub(
        r"^    location.*?^    \}", "", block, flags=re.M | re.S).replace("root /usr/share/nginx/html;", ""), re.M)


@pytest.mark.parametrize("on", [False, True])
def test_the_compose_file_with_the_depot_and_without(tmp_path, on):
    """As compose reads it: a station whose .env has nothing of the depot starts, without gs-depot and without the checkout
    that it is built from; and in both cases the store's configuration is JSON."""
    if not shutil.which("docker") or _docker("compose", "version", check=False).returncode:
        pytest.skip("NOT RUN: docker compose is not here")
    needed = {v: "x" for v in re.findall(r"\$\{([A-Z0-9_]+):\?", (REPO / "docker-compose.yml").read_text())} | {"DEPOT_DIR": str(tmp_path / "none")}
    if on:
        needed |= {"COMPOSE_PROFILES": "depot", "S3_DEPOT_SECRET_KEY": "its-own"}
    (tmp_path / "env").write_text("".join(f"{k}={v}\n" for k, v in needed.items()))
    r = subprocess.run(["docker", "compose", "--env-file", str(tmp_path / "env"), "-f", str(REPO / "docker-compose.yml"), "config", "--format", "json"],
                       capture_output=True, text=True, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)})
    assert r.returncode == 0, r.stderr
    said = json.loads(r.stdout)
    assert ("gs-depot" in said["services"]) is on
    who = {i["name"]: i for i in json.loads(said["configs"]["gs-s3-conf"]["content"])["identities"]}
    assert who["depot"]["actions"] == (["Read:theia-depot", "List:theia-depot"] if on else [])


def test_the_depots_uploads_pass_the_door_with_a_large_body_and_only_with_a_certificate(door):
    """The real nginx: a body that /api/ does not take reaches the API at /api/assets, for an operator, and for nobody else."""
    body = b"x" * (3 << 20)
    status, got = _send(door, "POST", "/api/assets", body, who=door["ours"]["operator"])
    assert status == 200 and json.loads(got) == {**OURS, "uri": "/api/assets"}
    status, _ = _send(door, "POST", "/api/assets/plugin/lamp/1.0.0/any/state", body, who=door["ours"]["operator"])
    assert status == 413
    for who in (None, door["ours"]["rig"], door["ours"]["station"]):
        _refused(*_send(door, "POST", "/api/assets", b"x", who=who))
    status, got = _send(door, "GET", "/api/assets?kind=map", who=door["ours"]["operator"])
    assert status == 200 and json.loads(got)["uri"] == "/api/assets?kind=map"


# ── the one open place: a person's request for their own certificate (step 2, lines 7 to 9) ────────────────

OPEN = "/vault/person-certificate"


def _send(door, method: str, path: str, body: dict | bytes | None = None, who: Path | None = None,
          sni: str | None = None, headers: dict | None = None, port: str = "port"):
    """One request through the door by somebody who does not care whose page answers. Returns (status, body)."""
    data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
    with socket.create_connection(("127.0.0.1", door[port]), timeout=20) as sock:
        with _attacker(who).wrap_socket(sock, server_hostname=sni) as t:
            head = f"{method} {path} HTTP/1.1\r\nHost: {sni or 'localhost'}\r\nConnection: close\r\n"
            for k, v in (headers or {}).items():
                head += f"{k}: {v}\r\n"
            if data is not None:
                head += f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n"
            t.sendall(head.encode() + b"\r\n" + (data or b""))
            got = b""
            try:
                while chunk := t.recv(65536):
                    got += chunk
            except (ConnectionResetError, ssl.SSLError):
                pass                                    # nginx shuts the connection on a body it will not read
            top, _, rest = got.partition(b"\r\n\r\n")
            return int(top.split()[1]), rest.decode(errors="replace")


def _request(door, fleet: str = "ours", name: str = "pat", **fields) -> tuple[dict, str]:
    from vaulthelp import person_request
    key, csr = _key_and_csr(name)
    who = door["ours" if fleet == "ours" else "theirs"]
    return person_request(fields.pop("ssh", who["ssh"]), fleet, name, csr, **fields), key


def test_a_person_without_a_certificate_gets_theirs_at_the_open_place_and_is_let_in_with_it(door, tmp_path):
    from cryptography import x509
    body, key = _request(door)
    status, answer = _send(door, "POST", OPEN, body)
    assert status == 200, answer
    got = json.loads(answer)
    assert (got["name"], got["role"], got["fleet"]) == ("pat", "operator", "ours")
    crt = x509.load_pem_x509_certificate(got["cert_pem"].encode())
    assert (crt.not_valid_after_utc - crt.not_valid_before_utc).days == 7
    (tmp_path / "key.pem").write_text(key)
    (tmp_path / "crt.pem").write_text(got["cert_pem"])
    status, seen = _call(door, tmp_path)                                  # the page, with the new certificate
    assert status == 200 and json.loads(seen)["caller"] == "pat" and json.loads(seen)["fleet"] == "ours"
    assert _send(door, "POST", OPEN, body)[0] == 403                      # the same request a second time


def test_the_open_place_is_for_the_blocks_own_fleet(door):
    B = "another-fleet.gs.fleet.theia"
    body, _ = _request(door, "another-fleet")
    status, answer = _send(door, "POST", OPEN, body)                      # by the address: the first fleet's block
    assert status == 403 and "another fleet" in answer
    status, answer = _send(door, "POST", OPEN, body, sni=B)               # their own block
    assert status == 200 and json.loads(answer)["fleet"] == "another-fleet"
    body, _ = _request(door, "another-fleet", ssh=door["ours"]["ssh"])    # pat of ours is not pat of theirs
    status, answer = _send(door, "POST", OPEN, body, sni=B)
    assert status == 403 and "no key that is listed" in answer


def test_the_open_place_does_one_thing(door):
    """POST of a signed request to the signer, and nothing else: no other method, no API behind it, no key
    added, nothing of the caller's headers believed, no other route of the signer."""
    for method in ("GET", "HEAD", "PUT", "DELETE", "PATCH", "OPTIONS"):
        assert _send(door, method, OPEN)[0] == 405, method
    # what the old route took (a name, a role, a request) is no signed request
    key, csr = _key_and_csr("mallory")
    old = {"device_id": "mallory", "role": "operator", "csr_pem": csr, "fleet": "ours"}
    for headers in ({}, {"X-GS-Key": DOOR_KEY}, {"X-GS-Door": "", "X-GS-Caller": "alice", "X-GS-Fleet": "ours"}):
        status, answer = _send(door, "POST", OPEN, old, headers=headers)
        assert status == 422 and "cert_pem" not in answer and '"key"' not in answer, (status, answer)
    # a caller's own X-GS-Fleet does not move the request into another fleet
    body, _ = _request(door, "another-fleet")
    assert _send(door, "POST", OPEN, body, headers={"X-GS-Fleet": "another-fleet"})[0] == 403
    # a signed request of somebody who is not listed
    from vaulthelp import ssh_key
    stranger, _ = ssh_key(door["tmp"].parent / ("stranger-" + uuid.uuid4().hex[:6]))
    body, _ = _request(door, name="alice", ssh=stranger)
    status, answer = _send(door, "POST", OPEN, body)
    assert status == 403 and "no key that is listed" in answer
    # a body that is too long is not read
    assert _send(door, "POST", OPEN, b"x" * 20000)[0] == 413
    # the same path written another way IS the place, and does the same one thing
    for path in ("//vault//person-certificate", "/vault/./person-certificate", "/api/../vault/person-certificate",
                 "/vault/person%2dcertificate", OPEN + "?next=/api/fleet", "/vault/x/../person-certificate"):
        assert _send(door, "GET", path)[0] == 405, path
        assert _send(door, "POST", path, old)[0] == 422, path


@pytest.mark.parametrize("path", [
    "/VAULT/person-certificate", "/vault/Person-Certificate", "/vault/person-certificate%0a", "/vault/person-certificate%0A",
    "/vault/person-certificate%0d%0a", "/vault/person-certificate%20", "/vault/person-certificate/", "/vault/person-certificate/x",
    "/vault/person-certificate;x", "/vault/person-certificate.json", "/vault/person-certificatee", "/vault/person-certificat",
    "/vault/", "/vault", "/vault/person-certificate%2f", "/vault/person-certificate/../../api/fleet",
    "/vault/person-certificate%2f..%2f..%2fapi%2ffleet", "/vault/person-certificate/..%2f..%2fapi/pki/ca",
    "/api/vault/person-certificate", "/v1/person-certificate", "/v1/relay-sign", "/v1/check", "/api/fleet",
    "/api/pki/sign", "/", "/index.html"])
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_around_the_open_place_everything_is_shut_without_a_certificate(door, path, method):
    """theia's point 2 and my trial with a server-level map: /VAULT/... and ...%0a passed a rule made of
    patterns and landed, open, in the page's general place. Here the location's choice and the no are one."""
    body, _ = _request(door) if method == "POST" else (None, None)
    status, answer = _send(door, method, path, body)
    assert status == 403, (path, status, answer[:200])
    assert "cert_pem" not in answer and '"key"' not in answer and "role operator" in answer


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_the_doors_question_to_the_signer_is_no_place_of_the_page(door, method):
    """/_who is the door's own, internal: from outside it is not there, with a certificate or without."""
    for who in (None, door["ours"]["operator"]):
        status, answer = _send(door, method, "/_who", {} if method == "POST" else None, who=who)
        assert status == 404 and "X-GS" not in answer and "alice" not in answer


def test_a_certificate_of_another_ca_opens_nothing_and_is_not_overlooked_at_the_open_place(door):
    """With "optional" nginx still checks a certificate that IS shown: one that this fleet's CA did not sign
    is refused in every place, the open one included."""
    stranger = door["theirs"]["operator"]
    for path in (OPEN, "/api/fleet", "/"):
        assert _send(door, "POST" if path == OPEN else "GET", path, {} if path == OPEN else None, who=stranger)[0] == 403


def test_the_no_without_a_certificate_is_the_doors_own_and_does_not_wait_for_the_signer(door):
    """On the door whose signer is away: without a certificate 403 at once (the location's own no); with one,
    503; the open place 503 as well, and so often from one address."""
    assert _send(door, "GET", "/api/fleet", port="shut_port")[0] == 403
    assert _send(door, "GET", "/", port="shut_port")[0] == 403
    assert _send(door, "GET", "/api/fleet", who=door["ours"]["operator"], port="shut_port")[0] == 503
    body, _ = _request(door)
    got = [_send(door, "POST", OPEN, body, port="shut_port") for _ in range(30)]
    statuses = [s for s, _ in got]
    assert statuses[:11] == [503] * 11, statuses                  # the burst: 1 and 10 more
    assert statuses.count(429) >= 15 and set(statuses) == {503, 429}, statuses
    assert "too often" in next(b for s, b in got if s == 429) and "signer" in got[0][1]
    assert _send(door, "GET", "/api/fleet", who=door["ours"]["operator"], port="shut_port")[0] == 503   # others are not slowed


def test_the_persons_tool_through_the_real_door(door, tmp_path):
    """tools/operator-cert.sh from a person's machine: the page's open place, then tools/gs.py's own way in
    with the three files it wrote. curl checks the page against the fleet's CA; no key is in the environment."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True, mode=0o700)
    for f in ("id_ed25519", "id_ed25519.pub"):
        (home / ".ssh" / f).write_bytes((door["ours"]["ssh"].parent / f).read_bytes())
    (home / ".ssh" / "id_ed25519").chmod(0o600)
    mine = tmp_path / "mine"
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "GS": f"https://localhost:{door['port']}",
           "THEIA_FLEET": "ours", "THEIA_GS_CA": str(door["ours"]["web"] / "ca.crt"), "THEIA_FLEET_DIR": str(mine)}
    r = subprocess.run(["bash", str(REPO / "tools" / "operator-cert.sh"), "pat"], env=env, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stderr
    assert sorted(p.name for p in mine.iterdir()) == ["ca.crt", "fleet", "operator.crt", "operator.key"]
    ctx = ssl.create_default_context(cafile=str(mine / "ca.crt"))
    ctx.verify_flags |= ssl.VERIFY_X509_STRICT
    ctx.load_cert_chain(str(mine / "operator.crt"), str(mine / "operator.key"))
    c = http.client.HTTPSConnection("localhost", door["port"], context=ctx, timeout=20)
    c.request("GET", "/api/fleet")
    got = c.getresponse()
    assert got.status == 200 and json.loads(got.read())["caller"] == "pat"
    c.close()
    # with the other fleet's name the same key gets nothing here: the text is for a fleet this block is not
    r = subprocess.run(["bash", str(REPO / "tools" / "operator-cert.sh"), "pat"], capture_output=True, text=True, timeout=60,
                       env={**env, "THEIA_FLEET": "another-fleet", "THEIA_FLEET_DIR": str(tmp_path / "other")})
    assert r.returncode == 1 and "refused (403)" in r.stderr and "another fleet" in r.stderr


# ── the compose files: no door on every interface (these need no docker) ──────────────────────────────────

def _published(compose: Path) -> list[tuple[str, str]]:
    doc = yaml.safe_load(compose.read_text())
    return [(name, str(p)) for name, svc in (doc.get("services") or {}).items() for p in (svc.get("ports") or [])]


@pytest.mark.parametrize("compose", ["docker-compose.yml", "docker-compose.dev.yml"])
def test_no_published_port_is_on_every_interface(compose):
    """Every published port names its host address: 127.0.0.1 written out, or a variable whose default is
    127.0.0.1. A bare "port:port" would be every interface."""
    ports = _published(REPO / compose)
    assert ports, f"{compose} publishes nothing?"
    for svc, p in ports:
        assert re.match(r"^(127\.0\.0\.1|\$\{[A-Z0-9_]+:-127\.0\.0\.1\}):", p), f"{compose}: {svc} publishes {p!r}"


def test_no_compose_file_is_merged_by_itself():
    """Compose merges docker-compose.override.yml (and .yaml) by itself. With the dev profile under that name, a
    station ran gs-api from its checkout with --reload. The dev profile is opt-in (-f docker-compose.dev.yml)."""
    for name in ("docker-compose.override.yml", "docker-compose.override.yaml", "compose.override.yml",
                 "compose.override.yaml"):
        assert not (REPO / name).exists(), f"{name} would be merged into every station's stack"
    dev = (REPO / "docker-compose.dev.yml").read_text()
    assert "--reload" in dev and "-f docker-compose.dev.yml" in dev


def test_the_hosts_door_is_loopback_written_out_and_the_peoples_door_is_tls():
    ports = dict(_published(REPO / "docker-compose.yml"))
    assert re.match(r"^127\.0\.0\.1:\$\{GS_HOST_PORT:-\d+\}:8080$", ports["gs-api"]), ports["gs-api"]
    assert ports["gs-web"].endswith(":8443") and ports["gs-web"].startswith("${GS_BIND:-127.0.0.1}:")
    template = (WEB / "fleet-server.conf.in").read_text()
    listens = re.findall(r"^\s*listen\s+([^;]+);", template, re.M)
    assert listens == ["8443 ssl@DEFAULT@"], f"the door listens on {listens}"
    # a certificate is asked for as "optional" for the sake of the one open place; the no is in every other
    # location (test_every_place_of_the_page_that_serves_something_asks_the_signer_first)
    assert re.findall(r"^\s*ssl_verify_client\s+(\w+);", template, re.M) == ["optional"]
    shared = (WEB / "nginx.conf.template").read_text()
    assert "ssl_session_tickets off;" in shared and re.search(r"^ssl_session_cache\s+off;", shared, re.M)
    web = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]["gs-web"]
    assert web["environment"]["GS_BIND"] == "${GS_BIND:-127.0.0.1}"     # what the guard reads is what is published


def test_the_station_comes_back_after_a_reboot():
    services = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]
    assert sorted(services) == ["colony-api", "gs-api", "gs-depot", "gs-s3", "gs-vault", "gs-web"]
    assert {n: s.get("restart") for n, s in services.items()} == dict.fromkeys(services, "unless-stopped")


def test_only_the_signer_has_the_vault_and_it_has_no_door_to_the_host():
    """Step 2, lines 1 and 2: one container mounts the security vault, as a user of its own, with no port."""
    services = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]
    mounts = {n: [str(v) for v in (s.get("volumes") or [])] for n, s in services.items()}
    assert [n for n, vs in mounts.items() if any("GS_VAULT_PATH" in v or "security-vault" in v for v in vs)] == ["gs-vault"]
    vault = services["gs-vault"]
    assert "ports" not in vault and vault["user"] == "${GS_VAULT_UID:-10501}:${GS_VAULT_UID:-10501}"
    assert [n for n, s in services.items() if "GS_VAULT_UID" in str(s.get("user", ""))] == ["gs-vault"]
    assert not any("GS_PKI_PATH" in v or "fleet-ca" in v for vs in mounts.values() for v in vs)   # no CA folder anywhere else
    # the page reads its certificates and cannot write them; the signer writes them
    assert [v for v in mounts["gs-web"] if "GS_WEB_TLS_PATH" in v][0].endswith(":ro")
    # the signer holds none of the other services' secrets, the API key included (no key obtains anything from
    # it); colony's play asks for a board's certificate with the station's run, so colony-api holds no API key
    assert not any(k in services["gs-vault"].get("environment", {})
                   for k in ("MENDER_TOKEN", "COLONY_API_KEY", "S3_SECRET_KEY", "GS_API_KEY"))
    assert "GS_API_KEY" not in services["colony-api"].get("environment", {})
    # a network of the signer's own: only gs-api, the page and gs-depot are on it, and it has no way out
    doc = yaml.safe_load((REPO / "docker-compose.yml").read_text())
    assert services["gs-vault"]["networks"] == ["vault"] and doc["networks"]["vault"] == {"internal": True}
    assert sorted(n for n, s in services.items() if "vault" in (s.get("networks") or [])) == ["gs-api", "gs-depot", "gs-vault", "gs-web"]


def test_the_depots_service_holds_little_and_a_station_without_its_key_starts_as_before():
    """gs-depot is what cars reach. It has no secret but its own key to the store, which reads one bucket; without that key
    in .env the service is not a part of the station, and the store's third identity may do nothing."""
    text = (REPO / "docker-compose.yml").read_text()
    s = yaml.safe_load(text)["services"]["gs-depot"]
    assert s["build"]["context"] == "${DEPOT_DIR:-../theia-depot}"           # its own repository, as colony's
    assert s["profiles"] == ["depot"] and s["read_only"] is True and s["cap_drop"] == ["ALL"] and "volumes" not in s and "ports" not in s
    assert s["environment"]["S3_SECRET_KEY"] == "${S3_DEPOT_SECRET_KEY:-}"
    assert not re.search(r"\$\{(S3_SECRET_KEY|MENDER_TOKEN|GS_API_KEY|COLONY_API_KEY)", json.dumps(s))
    assert not [v for v in re.findall(r"\$\{([^}]*)\}", json.dumps(s)) if ":?" in v], "a variable that a station without the depot would have to set"
    identities = text[text.index('{"identities"'):]
    assert '"actions": [${S3_DEPOT_SECRET_KEY:+"Read:theia-depot", "List:theia-depot"}]' in identities
    assert yaml.safe_load(text)["services"]["gs-s3"]["labels"]["perotheia.depot"] == "${S3_DEPOT_SECRET_KEY:+on}"    # else the store never takes the key
    # nothing of the gateway's log joins a car's address with what it loads
    labels = yaml.safe_load(text)["services"]["gs-s3"]["labels"] | s["labels"]
    for router, prefix in (("gs-depot", "/depot/"), ("gs-s3-depot", "/theia-depot/")):
        at = f"traefik.http.routers.{router}."
        assert labels[at + "rule"] == f"PathPrefix(`{prefix}`)" and labels[at + "observability.accesslogs"] == "false"
        assert int(labels[at + "priority"]) > int(labels["traefik.http.routers.gs-s3.priority"])


def test_the_host_door_refuses_without_the_key(tmp_path, monkeypatch):
    """gs-api itself, which the host's door publishes: no key, no answer (health apart)."""
    from vaulthelp import a_vault
    a_vault(tmp_path, monkeypatch)
    from fastapi.testclient import TestClient
    from gs_api.app import create_app
    c = TestClient(create_app())
    assert c.get("/api/pki/ca").status_code == 401
    assert c.get("/api/pki/ca", headers={"X-GS-Key": "not-the-key"}).status_code == 401
    assert c.get("/api/pki/ca", headers={"X-GS-Key": os.environ["GS_API_KEY"]}).status_code == 200


# ── a station's one call (step 2, line 10; work item G4a) ────────────────────────────────────────────────

def test_a_stations_certificate_opens_the_call_that_provisions_and_nothing_else(door):
    """The real nginx: a station is let through at POST /api/rigs, with its name and its role as the signer
    said them; everywhere else it is refused as a certificate without the role operator. A person reaches
    that call too: the API refuses them there (test_fleetbind.py), and the door says the role it saw."""
    station, person = door["ours"]["station"], door["ours"]["operator"]
    status, body = _send(door, "POST", "/api/rigs", {"name": "car-1", "run": "x"}, who=station,
                         headers={"X-GS-Role": "operator", "X-GS-Caller": "someone", "X-GS-Fleet": "another-fleet"})
    got = json.loads(body)
    assert status == 200 and (got["role"], got["caller"], got["fleet"], got["key"]) == ("station", "station-01", "ours", DOOR_KEY), body
    for method, path in (("GET", "/api/rigs"), ("PUT", "/api/rigs"), ("DELETE", "/api/rigs")):
        assert _send(door, method, path, who=station)[0] == 405, (method, path)
    for method, path in (("GET", "/api/fleet"), ("POST", "/api/rigs/car-1/deploy"), ("POST", "/api/rigs/"), ("GET", "/"),
                         ("POST", "/api/deployments/base"), ("GET", "/api/pki/ca"), ("POST", "/api/pki/board-certificate/"),
                         ("POST", "/api/pki/release-signature")):
        status, body = _send(door, method, path, {} if method != "GET" else None, who=station)
        assert status == 403 and '"key"' not in body, (method, path, body)
    status, body = _send(door, "POST", "/api/rigs", {}, who=person, headers={"X-GS-Role": "station"})
    assert status == 200 and json.loads(body)["role"] == "operator", body          # the API refuses a person there
    for who in (None, door["ours"]["rig"], door["ours"]["gs"], door["theirs"]["station"]):
        status, body = _send(door, "POST", "/api/rigs", {}, who=who)
        assert status == 403 and '"key"' not in body, body
    # through the other fleet's block, with this fleet's station: refused (the block names its own fleet)
    status, body = _send(door, "POST", "/api/rigs", {}, who=station, sni="another-fleet.gs.fleet.theia")
    assert status == 403 and '"key"' not in body, body
    # its second call: a unit's certificate for a pack it prepares, the same way and no wider
    status, body = _send(door, "POST", "/api/pki/board-certificate", {"device_id": "u-1", "csr_pem": "x", "run": "x"},
                         who=station, headers={"X-GS-Role": "operator", "X-GS-Caller": "someone"})
    got = json.loads(body)
    assert status == 200 and (got["role"], got["caller"], got["fleet"], got["uri"]) == ("station", "station-01", "ours",
                                                                                         "/api/pki/board-certificate"), body
    assert _send(door, "GET", "/api/pki/board-certificate", who=station)[0] == 405
    for who in (None, door["ours"]["rig"], door["ours"]["gs"], door["theirs"]["station"]):
        status, body = _send(door, "POST", "/api/pki/board-certificate", {}, who=who)
        assert status == 403 and '"key"' not in body, body
    status, body = _send(door, "POST", "/api/pki/board-certificate", {}, who=person)
    assert status == 200 and json.loads(body)["role"] == "operator", body     # the API refuses a person there (test_pki.py)
    status, body = _send(door, "POST", "/api/pki/board-certificate", {}, who=station, sni="another-fleet.gs.fleet.theia")
    assert status == 403 and '"key"' not in body, body
    # its third call: a unit's update key, the same way and no wider
    status, body = _send(door, "POST", "/api/pki/update-key", {"device_id": "u-1", "pubkey_pem": "x", "run": "x"},
                         who=station, headers={"X-GS-Role": "operator", "X-GS-Caller": "someone"})
    got = json.loads(body)
    assert status == 200 and (got["role"], got["caller"], got["uri"]) == ("station", "station-01", "/api/pki/update-key"), body
    assert _send(door, "GET", "/api/pki/update-key", who=station)[0] == 405
    for who in (None, door["ours"]["rig"], door["ours"]["gs"], door["theirs"]["station"]):
        status, body = _send(door, "POST", "/api/pki/update-key", {}, who=who)
        assert status == 403 and '"key"' not in body, body


def test_the_station_tool_provisions_through_the_real_door(door, tmp_path, monkeypatch):
    """tools/station.py with the station's files, against the real nginx: it is let through at POST /api/rigs
    as the station, with the run in the body; the stand-in behind the door answers with what reached it."""
    import importlib.util
    import shutil
    spec = importlib.util.spec_from_file_location("station_tool", REPO / "tools" / "station.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    d = tmp_path / "station-files"
    d.mkdir(mode=0o700)
    shutil.copy(door["ours"]["station"] / "key.pem", d / "station.key")
    shutil.copy(door["ours"]["station"] / "crt.pem", d / "station.crt")
    shutil.copy(door["ours"]["web"] / "ca.crt", d / "ca.crt")
    (d / "station.key").chmod(0o600)
    monkeypatch.setenv("THEIA_FLEET_DIR", str(d))
    monkeypatch.setenv("THEIA_FLEET", "ours")
    monkeypatch.setenv("GS", f"https://localhost:{door['port']}")
    got = tool.provision("car-1", "192.0.2.5", "wim", "debian", "master", None)
    assert (got["role"], got["caller"], got["fleet"], got["uri"]) == ("station", "station-01", "ours", "/api/rigs"), got
    # the same station's files at any other place of the page: refused by the door
    monkeypatch.setenv("THEIA_GS_CERT", str(d / "station.crt"))
    monkeypatch.setenv("THEIA_GS_CERT_KEY", str(d / "station.key"))
    monkeypatch.setenv("THEIA_GS_CA", str(d / "ca.crt"))
    status, body = _call(door, door["ours"]["station"], "/api/fleet")
    assert status == 403 and '"key"' not in body


# ── the second open place: a release signature, for one who holds the role release (sec/G5a) ───────────────

RELEASE = "/vault/release-signature"


def _header_of(name: str) -> bytes:
    """An update's header.tar.gz naming it `name`."""
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        data = json.dumps({"artifact_provides": {"artifact_name": name}, "artifact_depends": {"device_type": ["t"]}}).encode()
        info = tarfile.TarInfo("header-info"); info.size = len(data); t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _release_body(keyfile: Path, fleet: str, name: str, manifest: bytes | None = None, **over) -> dict:
    """What tools/release-sign.py posts: the signed text, its SSH signature, the manifest, the header and the
    version file (base64)."""
    import base64
    import hashlib
    import secrets
    header, version = _header_of("app-1.0-arm64"), b'{"format":"mender","version":3}'
    manifest = manifest or (f"{hashlib.sha256(secrets.token_bytes(8)).hexdigest()}  data/0000/app.tar.gz\n"
                            f"{hashlib.sha256(header).hexdigest()}  header.tar.gz\n"
                            f"{hashlib.sha256(version).hexdigest()}  version\n").encode()
    text = json.dumps({"purpose": "release-signature", "fleet": fleet, "time": int(time.time()),
                       "nonce": secrets.token_urlsafe(18), "name": name, "artifact": "app-1.0-arm64",
                       "manifest_sha256": hashlib.sha256(manifest).hexdigest(), **over})
    sig = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(keyfile), "-n", "theia-vault-release-signature"],
                         input=text.encode(), capture_output=True, check=True).stdout.decode()
    return {"text": text, "signature": sig, "manifest": base64.b64encode(manifest).decode(),
            "header": base64.b64encode(header).decode(), "version": base64.b64encode(version).decode()}


@pytest.fixture(scope="module")
def releasers(door, tmp_path_factory):
    """rel, a person with the role release in ours; the build tool "builder" in another-fleet (development);
    a tool's entry written by hand into ours (production), which the vault would have refused."""
    from gs_vault import people, signer
    from vaulthelp import list_person, ssh_key
    d = tmp_path_factory.mktemp("releasers")
    rel, rel_pub = ssh_key(d / "rel")
    list_person("ours", "rel", rel_pub, roles=("release",))
    tool, tool_pub = ssh_key(d / "builder")
    signer.tool_add("another-fleet", "builder", tool_pub, ["app-*"])
    sneak, sneak_pub = ssh_key(d / "sneak")
    people.add("ours", "sneak", ["release"], sneak_pub, tool=True, names=["app-*"])
    return {"rel": rel, "tool": tool, "sneak": sneak}


def test_one_who_holds_release_has_an_update_signed_at_the_open_place_without_a_certificate(door, releasers):
    status, answer = _send(door, "POST", RELEASE, _release_body(releasers["rel"], "ours", "rel"))
    assert status == 200, answer
    got = json.loads(answer)
    assert got["fleet"] == "ours" and got["signature"] and "PRIVATE" not in answer
    body = _release_body(releasers["rel"], "ours", "rel")
    assert _send(door, "POST", RELEASE, body)[0] == 200
    assert _send(door, "POST", RELEASE, body)[0] == 403                    # the same request a second time


def test_a_build_tool_signs_at_the_open_place_in_its_development_fleet_only(door, releasers):
    B = "another-fleet.gs.fleet.theia"
    status, answer = _send(door, "POST", RELEASE, _release_body(releasers["tool"], "another-fleet", "builder"), sni=B)
    assert status == 200 and json.loads(answer)["fleet"] == "another-fleet", answer
    status, answer = _send(door, "POST", RELEASE, _release_body(releasers["sneak"], "ours", "sneak"))
    assert status == 403 and "only in a development fleet" in answer, answer
    # the tool's request carried into the first fleet's block (by the address) is for another fleet
    status, answer = _send(door, "POST", RELEASE, _release_body(releasers["tool"], "another-fleet", "builder"))
    assert status == 403 and "another fleet" in answer, answer


def test_the_release_open_place_gives_nothing_else(door, releasers):
    # an operator, listed, without the role release
    status, answer = _send(door, "POST", RELEASE, _release_body(door["ours"]["ssh"], "ours", "pat"))
    assert status == 403 and "the role release is not listed" in answer, answer
    # a key that is not the name's
    status, answer = _send(door, "POST", RELEASE, _release_body(releasers["tool"], "ours", "rel"))
    assert status == 403 and "no key that is listed" in answer, answer
    # a person's certificate request is no release request, and the other way round
    body, _ = _request(door)
    assert _send(door, "POST", RELEASE, body)[0] == 422
    status, answer = _send(door, "POST", OPEN, _release_body(releasers["rel"], "ours", "rel"))
    assert status in (403, 422) and "cert_pem" not in answer and "signature\"" not in answer, (status, answer)
    for method in ("GET", "HEAD", "PUT", "DELETE", "PATCH", "OPTIONS"):
        assert _send(door, method, RELEASE)[0] == 405, method
    assert _send(door, "POST", RELEASE, b"x" * 270000)[0] == 413
    # a caller's own headers change nothing
    body = _release_body(releasers["tool"], "another-fleet", "builder")
    assert _send(door, "POST", RELEASE, body, headers={"X-GS-Fleet": "another-fleet", "X-GS-Key": DOOR_KEY})[0] == 403


def test_release_sign_tool_signs_through_the_page_without_a_certificate(door, releasers, tmp_path):
    """tools/release-sign.py as a build tool runs it: the page's address, the fleet's CA, its SSH key; no
    operator's files at all. The file comes back with manifest.sig; for a tool of a production fleet it does not."""
    import sys
    import tarfile
    from test_release_tool import TOOL, an_update
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "THEIA_FLEET_DIR": str(tmp_path / "none"),
           "GS_API": f"https://127.0.0.1:{door['port']}", "THEIA_GS_CA": str(door["theirs"]["web"] / "ca.crt"),
           "MENDER_ARTIFACT": os.environ["MENDER_ARTIFACT"]}
    f = tmp_path / "app.mender"
    an_update(f)
    r = subprocess.run([sys.executable, str(TOOL), str(f)], capture_output=True, text=True, timeout=120,
                       env={**env, "THEIA_PERSON": "builder", "THEIA_FLEET": "another-fleet",
                            "THEIA_SSH_KEY": str(releasers["tool"]), "GS_API": f"https://localhost:{door['port']}"})
    # by the address the page is the first fleet's: the tool checks it against its own fleet's CA and stops
    assert r.returncode != 0 and "not the fleet's page" in r.stderr, r.stderr
    r = subprocess.run([sys.executable, str(TOOL), str(f)], capture_output=True, text=True, timeout=120,
                       env={**env, "THEIA_PERSON": "rel", "THEIA_FLEET": "ours", "THEIA_SSH_KEY": str(releasers["rel"]),
                            "THEIA_GS_CA": str(door["ours"]["web"] / "ca.crt")})
    assert r.returncode == 0, r.stderr
    with tarfile.open(f) as t:
        assert "manifest.sig" in t.getnames()
    g = tmp_path / "app2.mender"
    an_update(g)
    r = subprocess.run([sys.executable, str(TOOL), str(g)], capture_output=True, text=True, timeout=120,
                       env={**env, "THEIA_PERSON": "sneak", "THEIA_FLEET": "ours", "THEIA_SSH_KEY": str(releasers["sneak"]),
                            "THEIA_GS_CA": str(door["ours"]["web"] / "ca.crt")})
    assert r.returncode != 0 and "only in a development fleet" in r.stderr, r.stderr
    with tarfile.open(g) as t:
        assert "manifest.sig" not in t.getnames()


# ── the third and the fourth open place: a deed at the depot ───────────────────────────────────────────────

DEV = "another-fleet.gs.fleet.theia"


def _deed(releasers, who: str = "tool", fleet: str = "another-fleet", name: str = "builder", **over) -> str:
    from vaulthelp import deed
    return deed(releasers[who], fleet, name, **{"artifact": "app-1.0-arm64", **over})


def test_a_signed_deed_is_led_on_to_the_api_with_the_signers_answer(door, releasers):
    more = {"X-GS-Fleet": "ours", "X-GS-Caller": "alice", "X-GS-Role": "operator", "X-GS-Door": "", "X-GS-Key": "mine"}
    deed = _deed(releasers)
    status, answer = _send(door, "POST", "/asset-deed/state", b"", sni=DEV, headers={"X-GS-Deed": deed, **more})
    assert status == 200, answer
    assert json.loads(answer) == {"key": DOOR_KEY, "uri": "/api/asset-deed/state", "door": "page", "caller": "builder", "fleet": "another-fleet", "role": "tool"}
    status, answer = _send(door, "POST", "/asset-deed/state", b"", sni=DEV, headers={"X-GS-Deed": deed})       # a second time
    assert status == 403 and json.loads(answer)["detail"], answer
    big = {"deed": "store", "about_sha256": "a" * 64, "signed": {"size": 1, "sha256": "b" * 64}, "blob": None, "older": False}
    status, answer = _send(door, "POST", "/asset-deed/store", b"x" * 3_000_000, headers={"X-GS-Deed": _deed(releasers, "rel", "ours", "rel", **big)})
    assert status == 200 and json.loads(answer)["role"] == "release", answer


def test_of_an_upload_without_a_good_deed_not_a_byte_is_waited_for(door, releasers):
    """It says that 3 GiB will come and sends none: the no is there with the signer's reason (nginx keeps the line for 5 s more,
    and what comes then it throws away; for a body it would wait 60)."""
    for deed, sni, why in ((lambda: "", None, "X-GS-Deed"), (lambda: "x", None, "X-GS-Deed"), (lambda: _deed(releasers), None, "another fleet"),
                              (lambda: _deed(releasers, state="released", units=[]), DEV, "a build tool may set"),
                              (lambda: _deed(releasers, "sneak", "ours", "sneak"), None, "only to a development fleet"),
                              (lambda: _deed(releasers, artifact="other-1"), DEV, "may bring only what it may sign")):
        for path in ("/asset-deed/store", "/asset-deed/state"):
            began = time.time()
            status, answer = _send(door, "POST", path, None, sni=sni, headers={"X-GS-Deed": deed(), "Content-Length": str(3 << 30 if path.endswith("store") else 100)})
            assert status == 403 and why in json.loads(answer)["detail"] and time.time() - began < 20, (path, status, answer)


def test_the_places_for_a_deed_open_nothing_else(door, releasers):
    for path in ("/asset-deed/store", "/asset-deed/state"):
        for method in ("GET", "HEAD", "PUT", "DELETE", "PATCH", "OPTIONS"):
            assert _send(door, method, path)[0] == 405, (method, path)
    good = {"X-GS-Deed": _deed(releasers)}
    for path in ("/_deed", "/asset-deed", "/asset-deed/", "/asset-deed/state/", "/asset-deed/delete", "/asset-deed/state%0a", "/api/asset-deed/state",
                 "/ASSET-DEED/state", "/asset-deed/state/../../api/fleet", "/api/assets"):
        status, answer = _send(door, "POST", path, b"", sni=DEV, headers=good)
        assert status in (403, 404) and DOOR_KEY not in answer, (path, status, answer)
    assert _send(door, "POST", "/asset-deed/state", b"x" * 2000, sni=DEV, headers=good)[0] == 413
    # a certificate opens nothing here: it is the deed that counts
    status, answer = _send(door, "POST", "/asset-deed/state", b"", who=door["ours"]["operator"])
    assert status == 403 and "X-GS-Deed" in answer
    while (got := _send(door, "POST", "/asset-deed/state", b"", headers=good, port="shut_port"))[0] == 429:
        time.sleep(1)                                                     # another case has just asked this door too often
    status, answer = got
    assert status == 503 and "signer" in answer, answer
