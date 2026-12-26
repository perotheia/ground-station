"""The tools at the ground station's two doors (security model, rules N7, H1, A9).

  the page's port (https)     the caller shows an operator's certificate of the fleet; the host's key is not sent
  the host's door (loopback)  the key, and nothing else

tools/gs.py and contrib/mcp_gs.py share one function for it (door_tls); tools/operator-cert.sh makes the first
operator certificate at the host's door and a renewal at the page's port. The first certificate is made here
against the real gs-api on a loopback port. The tool through the real page's port: tests/test_web_door.py.
"""
from __future__ import annotations

import importlib.util
import json
import os
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
OPERATOR_CERT = REPO / "tools" / "operator-cert.sh"


def _gs_tool():
    spec = importlib.util.spec_from_file_location("gs_tool_under_test", REPO / "tools" / "gs.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _operator_files(tmp: Path, monkeypatch, name: str = "alice") -> Path:
    """A fleet CA and an operator's three files, as operator-cert.sh leaves them."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    from vaulthelp import a_vault, any_cert
    a_vault(tmp, monkeypatch)
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])).sign(key, hashes.SHA256()))
    r = any_cert(name, "operator", csr.public_bytes(serialization.Encoding.PEM).decode())
    d = tmp / "theia-fleet"
    d.mkdir()
    (d / "operator.key").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()))
    (d / "operator.crt").write_text(r["cert_pem"])
    (d / "ca.crt").write_text(r["ca_pem"])
    return d


@pytest.fixture
def no_door_env(monkeypatch):
    for v in ("THEIA_GS_CA", "THEIA_GS_CERT", "THEIA_GS_CERT_KEY", "THEIA_FLEET_DIR", "GS_API", "GS_API_KEY"):
        monkeypatch.delenv(v, raising=False)


def test_the_hosts_door_has_no_tls_and_keeps_the_key(no_door_env):
    gs = _gs_tool()
    assert gs.door_tls("http://127.0.0.1:8090") is None
    assert gs.GS("http://127.0.0.1:8090", "the-hosts-key").key == "the-hosts-key"


def test_the_page_asks_for_the_certificate_and_says_how_to_get_one(no_door_env, tmp_path, monkeypatch):
    gs = _gs_tool()
    monkeypatch.setenv("THEIA_FLEET_DIR", str(tmp_path / "nothing-here"))
    with pytest.raises(SystemExit) as e:
        gs.door_tls("https://gs.example.test:8088")
    assert "operator-cert.sh" in str(e.value) and "operator.crt" in str(e.value)


def test_at_the_page_the_tool_shows_the_certificate_and_never_the_key(no_door_env, tmp_path, monkeypatch):
    gs = _gs_tool()
    d = _operator_files(tmp_path, monkeypatch)
    monkeypatch.setenv("THEIA_FLEET_DIR", str(d))
    ctx = gs.door_tls("https://gs.example.test:8088")
    assert isinstance(ctx, ssl.SSLContext) and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    assert gs.GS("https://gs.example.test:8088", "the-hosts-key").key == ""
    # the three variables name other files than the default directory's
    monkeypatch.setenv("THEIA_FLEET_DIR", str(tmp_path / "nothing-here"))
    monkeypatch.setenv("THEIA_GS_CA", str(d / "ca.crt"))
    monkeypatch.setenv("THEIA_GS_CERT", str(d / "operator.crt"))
    monkeypatch.setenv("THEIA_GS_CERT_KEY", str(d / "operator.key"))
    assert isinstance(gs.door_tls("https://gs.example.test:8088"), ssl.SSLContext)


@pytest.mark.parametrize("base", ["http://127.0.0.1:8090", "http://localhost:8090", "http://[::1]:8090"])
def test_the_key_goes_to_the_hosts_own_loopback(no_door_env, base):
    gs = _gs_tool()
    assert gs.key_for(base, "the-hosts-key") == "the-hosts-key" and gs.GS(base, "the-hosts-key").key == "the-hosts-key"


@pytest.mark.parametrize("base", ["http://192.0.2.10:8090", "http://gs.example.test:8088", "http://127.0.0.1.example.test:8090",
                                  "http://localhost.example.test", "ftp://127.0.0.1:8090"])
def test_the_key_is_never_sent_over_a_network(no_door_env, monkeypatch, base):
    """Plain http to another address: refused before anything is sent."""
    gs = _gs_tool()
    sent: list = []
    monkeypatch.setattr(gs.urllib.request, "urlopen", lambda *a, **k: sent.append(a))
    with pytest.raises(SystemExit) as e:
        gs.GS(base, "the-hosts-key")
    assert "not sent over a network" in str(e.value) and sent == []
    assert gs.GS(base, "").key == ""            # without a key the address may be called (a station from before this)


def test_the_hosts_key_comes_from_its_file(no_door_env, tmp_path, monkeypatch):
    gs = _gs_tool()
    f = tmp_path / "key"
    f.write_text("the-hosts-key\n")
    monkeypatch.setenv("GS_API_KEY_FILE", str(f))
    assert gs.host_key() == "the-hosts-key"
    monkeypatch.delenv("GS_API_KEY_FILE")
    monkeypatch.setenv("GS_API_KEY", "from-the-environment")
    assert gs.host_key() == "from-the-environment"


def test_the_scriptable_tool_takes_no_key_on_its_command_line(no_door_env, monkeypatch, capsys):
    """A command line is readable by every user of the host: the key comes from its file."""
    gs = _gs_tool()
    monkeypatch.setattr("sys.argv", ["gs", "--api", "http://127.0.0.1:9", "--key", "the-hosts-key", "devices"])
    with pytest.raises(SystemExit) as e:
        gs.main()
    err = capsys.readouterr().err
    assert e.value.code == 2 and "usage: gs [-h] [--api API]" in err and "[--key" not in err


def test_the_tools_default_is_the_page_and_the_mcp_server_follows_the_same_rule():
    assert 'os.environ.get("GS_API", "https://localhost:8088")' in (REPO / "tools" / "gs.py").read_text()
    mcp = (REPO / "contrib" / "mcp_gs.py").read_text()
    assert 'os.environ.get("GS_API", "https://localhost:8088")' in mcp
    assert "_gs_tool.door_tls(GS_API)" in mcp and "context=GS_TLS" in mcp
    assert "GS_API_KEY = _gs_tool.key_for(GS_API, _gs_tool.host_key())" in mcp


# ── tools/operator-cert.sh: a person asks for their own certificate, signed with their SSH key ─────────────
# (the same tool against the real page, nginx with the open place: test_web_door.py)

def _run_tool(args: list[str], env: dict, tmp: Path) -> subprocess.CompletedProcess:
    e = {"PATH": os.environ["PATH"], "HOME": str(tmp / "home"), **env}
    return subprocess.run(["bash", str(OPERATOR_CERT), *args], env=e, capture_output=True, text=True, timeout=60)


@pytest.fixture
def page(tmp_path, monkeypatch):
    """A stand-in for the page's open place: TLS with the page's certificate of the fleet "main", and
    POST /vault/person-certificate handed to the signer with the block's fleet, as web/fleet-server.conf.in does.
    alice is listed with the SSH key in the test's home; bob has a key and is not listed."""
    import http.server
    import ssl
    from fastapi.testclient import TestClient
    from gs_vault.app import app as signer_app
    from vaulthelp import a_vault, list_person, ssh_key, web_cert
    a_vault(tmp_path, monkeypatch)
    tls = web_cert(["localhost"], ["127.0.0.1"])
    _, pub = ssh_key(tmp_path / "home" / ".ssh")
    list_person("main", "alice", pub, roles=("operator", "service"))
    ssh_key(tmp_path / "bob")
    signer = TestClient(signer_app)
    seen = []

    class Open(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
            if self.path != "/vault/person-certificate":
                self.send_error(403)
                return
            r = signer.post("/v1/person-certificate", content=body, headers={"Content-Type": "application/json",
                                                                               "X-GS-Fleet": "main"})
            self.send_response(r.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(r.content)))
            self.end_headers()
            self.wfile.write(r.content)

        def log_message(self, *a):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Open)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(tls / "web.crt", tls / "web.key")
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {"gs": f"https://localhost:{server.server_address[1]}", "ca": tls / "ca.crt", "tmp": tmp_path, "seen": seen,
           "env": {"GS": f"https://localhost:{server.server_address[1]}", "THEIA_FLEET": "main",
                   "THEIA_GS_CA": str(tls / "ca.crt"), "THEIA_FLEET_DIR": str(tmp_path / "mine")}}
    server.shutdown()


def test_a_person_gets_their_own_certificate_with_their_ssh_key_and_the_next_one_the_same_way(page):
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    out = page["tmp"] / "mine"
    r = _run_tool(["alice"], page["env"], page["tmp"])
    assert r.returncode == 0, r.stderr
    assert sorted(p.name for p in out.iterdir()) == ["ca.crt", "fleet", "operator.crt", "operator.key"]
    assert (out / "operator.key").stat().st_mode & 0o777 == 0o600 and out.stat().st_mode & 0o777 == 0o700
    crt = x509.load_pem_x509_certificate((out / "operator.crt").read_bytes())
    crt.verify_directly_issued_by(x509.load_pem_x509_certificate((out / "ca.crt").read_bytes()))
    assert crt.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "alice"
    assert crt.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)[0].value == "operator"
    assert (crt.not_valid_after_utc - crt.not_valid_before_utc).days == 7
    for var in ("THEIA_GS_CA", "THEIA_GS_CERT", "THEIA_GS_CERT_KEY", "THEIA_COM_TLS_CLIENT_CERT"):
        assert f"export {var}={out}/" in r.stdout
    assert "issued to alice role operator of the fleet main" in r.stderr
    # the tools read what it wrote
    key_before = (out / "operator.key").read_bytes()
    # the next one: the fleet and its CA are remembered, the certificate's key stays, the certificate is new
    r = _run_tool(["alice"], {"GS": page["gs"], "THEIA_FLEET_DIR": str(out)}, page["tmp"])
    assert r.returncode == 0, r.stderr
    again = x509.load_pem_x509_certificate((out / "operator.crt").read_bytes())
    assert again.serial_number != crt.serial_number and (out / "operator.key").read_bytes() == key_before
    # what went over the wire: one POST each, to the open place, with nothing of a key or a certificate
    assert [p for p, _ in page["seen"]] == ["/vault/person-certificate"] * 2
    assert not any(h.startswith("x-gs") or h == "authorization" for _, hs in page["seen"] for h in hs)


def test_the_role_service_is_asked_for_by_name_and_has_files_of_its_own(page):
    from cryptography import x509
    out = page["tmp"] / "mine"
    assert _run_tool(["alice"], page["env"], page["tmp"]).returncode == 0
    r = _run_tool(["alice", "service"], page["env"], page["tmp"])
    assert r.returncode == 0, r.stderr
    crt = x509.load_pem_x509_certificate((out / "service.crt").read_bytes())
    assert (crt.not_valid_after_utc - crt.not_valid_before_utc).days == 1
    assert (out / "operator.crt").exists() and (out / "service.key").read_bytes() != (out / "operator.key").read_bytes()
    r = _run_tool(["alice", "release"], page["env"], page["tmp"])
    assert r.returncode == 1 and "release needs no certificate" in r.stderr


def test_a_key_that_is_not_listed_for_the_name_gets_nothing(page):
    bob = page["tmp"] / "bob" / "id_ed25519"
    for name in ("alice", "bob"):                                  # as alice with bob's key; as bob, who is not listed
        r = _run_tool([name], {**page["env"], "THEIA_SSH_KEY": str(bob)}, page["tmp"])
        assert r.returncode == 1 and "refused (403): no key that is listed" in r.stderr, r.stderr
    assert not (page["tmp"] / "mine" / "operator.crt").exists()
    assert not (page["tmp"] / "mine" / "fleet").exists()          # nothing is remembered of a run that got nothing


def test_the_tool_sends_no_key_and_no_certificate_whatever_is_in_its_environment(page):
    """curl is replaced by a recorder: which flags the tool gives it."""
    fake = page["tmp"] / "bin"
    fake.mkdir()
    (fake / "curl").write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$CURL_ARGS"\ncat > "$CURL_ARGS.body"\nexit 22\n')
    (fake / "curl").chmod(0o755)
    args = page["tmp"] / "curl-args"
    assert _run_tool(["alice"], page["env"], page["tmp"]).returncode == 0          # she holds a certificate already
    r = _run_tool(["alice"], {**page["env"], "GS_API_KEY": "the-hosts-key", "GS_API_KEY_FILE": "/nonexistent",
                              "PATH": f"{fake}:{os.environ['PATH']}", "CURL_ARGS": str(args)}, page["tmp"])
    assert r.returncode == 1 and "did not answer" in r.stderr                       # the recorder's answer
    got = args.read_text().splitlines()
    assert got[got.index("--cacert") + 1] == str(page["tmp"] / "mine" / "ca.crt")
    assert "--cert" not in got and "--key" not in got and "-K" not in got and "-k" not in got and "--insecure" not in got
    assert not any("X-GS-Key" in a or "the-hosts-key" in a for a in got)
    assert got[-1] == page["gs"] + "/vault/person-certificate"
    body = json.loads((page["tmp"] / "curl-args.body").read_text())
    assert sorted(body) == ["signature", "text"] and "the-hosts-key" not in json.dumps(body)
    text = json.loads(body["text"])
    assert sorted(text) == ["csr_pem", "fleet", "name", "nonce", "purpose", "role", "time"]
    assert (text["purpose"], text["fleet"], text["name"], text["role"]) == ("person-certificate", "main", "alice", "operator")
    assert "PRIVATE" not in body["text"] and body["signature"].startswith("-----BEGIN SSH SIGNATURE-----")


@pytest.mark.parametrize("gs", ["http://127.0.0.1:8090", "http://192.0.2.10:8090", "http://gs.example.test:8088"])
def test_the_tool_asks_at_the_page_only_and_the_hosts_key_buys_nothing(gs, tmp_path):
    r = _run_tool(["alice"], {"GS": gs, "GS_API_KEY": "the-hosts-key", "THEIA_FLEET": "main",
                              "THEIA_FLEET_DIR": str(tmp_path / "x")}, tmp_path)
    assert r.returncode != 0 and "is not the page" in r.stderr and "the host's key buys none" in r.stderr
    assert not (tmp_path / "x").exists() or not list((tmp_path / "x").iterdir())


def test_the_tool_says_what_is_missing(page):
    env = page["env"]
    r = _run_tool(["alice"], {k: v for k, v in env.items() if k != "THEIA_FLEET"}, page["tmp"])
    assert r.returncode == 1 and "which fleet?" in r.stderr
    r = _run_tool(["alice"], {k: v for k, v in env.items() if k != "THEIA_GS_CA"}, page["tmp"])
    assert r.returncode == 1 and "the fleet's CA certificate" in r.stderr
    r = _run_tool(["alice"], {**env, "HOME": str(page["tmp"] / "no-home")}, page["tmp"])
    assert r.returncode == 1 and "no SSH key found" in r.stderr
    assert not (page["tmp"] / "mine" / "operator.crt").exists()


def test_the_tool_does_not_talk_to_a_page_that_is_not_the_fleets(page, tmp_path_factory, monkeypatch):
    """The page is checked against the CA the person was given: with another fleet's CA in hand the tool
    sends nothing (the TLS connection is not made)."""
    from gs_vault import certs, signer
    signer.fleet_new("other")
    other = page["tmp"] / "other-ca.crt"
    other.write_bytes(certs.public_ca("other").public_bytes(certs.PEM))
    r = _run_tool(["alice"], {**page["env"], "THEIA_GS_CA": str(other)}, page["tmp"])
    assert r.returncode == 1 and "is not the fleet's" in r.stderr and page["seen"] == []


# ── tools/gs.py devices, against the answers the API gives ─────────────────────────────────────────────────

@pytest.mark.parametrize("answer, first_line", [
    # recorded on a station with no device yet: the API's fast list, which carries neither count nor fleets
    ({"devices": [], "observed": False}, "# 0 device(s)  fleets={}  (the fast list: the boards were not looked at live)"),
    # the full answer (api/gs_api/routers/devices.py, list_devices with observe=true)
    ({"devices": [{"id": "0123456789abcdef", "fleet": "f1", "artifact": "a-1", "health": "ok"}], "count": 1,
      "fleets": {"f1": 1}, "cluster": {}}, "# 1 device(s)  fleets={'f1': 1}"),
    ({"devices": [{"id": "0123456789abcdef", "fleet": "f1", "artifact": "a-1"},
                  {"id": "fedcba9876543210", "fleet": "f1", "artifact": None}], "observed": False},
     "# 2 device(s)  fleets={'f1': 2}  (the fast list: the boards were not looked at live)"),
])
def test_the_devices_command_reads_what_the_api_answers(no_door_env, capsys, answer, first_line):
    import types
    gs = _gs_tool()
    gs.cmd_devices(types.SimpleNamespace(devices=lambda: answer), None)
    out = capsys.readouterr().out.splitlines()
    assert out[0] == first_line and len(out) == 1 + len(answer["devices"])
