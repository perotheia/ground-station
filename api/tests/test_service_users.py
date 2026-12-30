"""The services' own users, and the vault closed to them: shown by trying (step 2, line 1).

The wall that must hold is that only gs-vault mounts the vault (test_web_door.py reads the compose file for
it) and that the vault's folder belongs to the vault's user. The second wall is that gs-api and colony-api do
not run as root. gs-web and gs-s3 run as their images do; neither has the mount.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import yaml

from vaulthelp import REPO

SERVICES = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]
VAULT_UID, API_UID, COLONY_UID = 10501, 10502, 10503


def test_each_of_our_services_has_a_user_of_its_own_and_none_is_root():
    users = {n: s.get("user") for n, s in SERVICES.items()}
    assert users == {"gs-s3": None, "gs-web": None,
                     "gs-vault": "${GS_VAULT_UID:-10501}:${GS_VAULT_UID:-10501}",
                     "gs-api": "${GS_API_UID:-10502}:${GS_API_UID:-10502}",
                     "colony-api": "${COLONY_API_UID:-10503}:${COLONY_API_UID:-10503}",
                     "gs-depot": "${GS_DEPOT_UID:-10504}:${GS_DEPOT_UID:-10504}"}
    numbers = [re.search(r":-(\d+)\}", u).group(1) for u in users.values() if u]
    assert len(set(numbers)) == 4 and "0" not in numbers
    # the image is built for the same number that the service runs as
    assert SERVICES["gs-api"]["build"]["args"] == {"GS_API_UID": "${GS_API_UID:-10502}"}
    assert SERVICES["colony-api"]["build"]["args"] == {"COLONY_API_UID": "${COLONY_API_UID:-10503}"}
    assert SERVICES["gs-depot"]["build"]["args"] == {"GS_DEPOT_UID": "${GS_DEPOT_UID:-10504}"}
    assert SERVICES["gs-vault"]["build"]["args"] == {"VAULT_UID": "${GS_VAULT_UID:-10501}"}


@pytest.mark.parametrize("folder, user", [("api", "gsapi"), ("vault", "vault")])
def test_the_image_starts_its_service_as_that_user(folder, user):
    lines = (REPO / folder / "Dockerfile").read_text().splitlines()
    assert [ln.split()[1] for ln in lines if ln.startswith("USER ")] == [user]
    assert next(i for i, ln in enumerate(lines) if ln.startswith("CMD ")) > next(
        i for i, ln in enumerate(lines) if ln.startswith("USER "))


def test_nothing_is_mounted_into_roots_home_any_more():
    for name, s in SERVICES.items():
        for v in s.get("volumes") or []:
            assert ":/root" not in str(v), f"{name}: {v}"
    assert any(str(v).endswith(":/home/colony/.ssh/id_rsa:ro") for v in SERVICES["colony-api"]["volumes"])


def _docker(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120)


def _image() -> str:
    import re as _re
    return _re.search(r"^FROM (nginx:\S+)", (REPO / "web" / "Dockerfile").read_text(), _re.M).group(1).split("@")[0]


@pytest.fixture
def a_vault_of_the_vaults_user(tmp_path):
    """A vault made by the signer's own code, then given to the vault's user as the guide's step does."""
    if not shutil.which("docker") or _docker("image", "inspect", _image()).returncode != 0:
        pytest.skip("NOT RUN: needs docker with the page's nginx image (any small image would do)")
    v = tmp_path / "security-vault"
    v.mkdir(mode=0o700)
    env = {**os.environ, "GS_VAULT_DIR": str(v), "PYTHONPATH": str(REPO / "vault")}
    subprocess.run([sys.executable, "-m", "gs_vault.vaultctl", "fleet-new", "main", "--kind", "development"], env=env, check=True,
                   capture_output=True)
    tmp_path.chmod(0o755)
    run = ["run", "--rm", "--memory", "64m", "--network", "none", "-v", f"{v}:/security-vault", "--entrypoint", "sh"]
    assert _docker(*run, "--user", "0", _image(), "-c", f"chown -R {VAULT_UID}:{VAULT_UID} /security-vault").returncode == 0
    try:
        yield run
    finally:                       # give it back, so that the test's folder can be removed
        _docker(*run, "--user", "0", _image(), "-c", f"chown -R {os.getuid()}:{os.getgid()} /security-vault")


def test_the_vaults_user_reads_the_vault_and_the_other_services_users_cannot_by_trying(a_vault_of_the_vaults_user):
    run = a_vault_of_the_vaults_user
    key = "/security-vault/main/ca/ca.key"
    ok = _docker(*run, "--user", f"{VAULT_UID}:{VAULT_UID}", _image(), "-c", f"wc -c < {key}")
    assert ok.returncode == 0 and int(ok.stdout) > 100, ok.stderr
    for uid in (API_UID, COLONY_UID, 101, 65534):          # gs-api, colony-api, nginx's worker, nobody
        for what in (f"cat {key}", "ls /security-vault", "ls /security-vault/main", "cat /security-vault/main/log",
                     "cat /security-vault/main/release/release.key", "touch /security-vault/x"):
            r = _docker(*run, "--user", f"{uid}:{uid}", _image(), "-c", what)
            assert r.returncode != 0 and "ermission denied" in r.stderr, (uid, what, r.stdout, r.stderr)


def test_the_publishing_tool_hands_the_artifact_to_gs_api_without_a_file_of_roots(tmp_path):
    """tools/swp-publish.sh: the artifact goes in on standard input and gs-api keeps it in a file of its own.
    Run here: the program the tool gives to gs-api, against a stand-in for gs-api's update server client."""
    script = (REPO / "tools" / "swp-publish.sh").read_text()
    assert "docker cp" not in script
    program = script[script.index("python -c '\n") + len("python -c '\n"):script.index("\n' \"$name\"")]
    assert "'" not in program
    pkg = tmp_path / "gs_api"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "settings.py").write_text("def settings():\n    return None\n")
    (pkg / "clients.py").write_text(
        "import hashlib, json, os\n"
        "STAND_IN = True\n"
        "class M:\n"
        "    def upload_artifact(self, f, desc):\n"
        "        json.dump({'file': str(f), 'name': f.name, 'desc': desc, 'mode': oct(f.stat().st_mode & 0o777),\n"
        "                   'sha': hashlib.sha256(f.read_bytes()).hexdigest()}, open(os.environ['SEEN'], 'w'))\n"
        "        return 'id-1'\n"
        "    def list_artifacts(self):\n"
        "        return [{'name': os.environ['LISTED'], 'signed': True, 'size': 3}]\n"
        "def mender_client(_s):\n    return M()\n")
    probe = subprocess.run([sys.executable, "-c", "import gs_api.clients as c; print(c.STAND_IN)"], cwd=tmp_path,
                           capture_output=True, text=True, env={"PATH": os.environ["PATH"]})
    assert probe.stdout.strip() == "True", "the stand-in is not what the program would import: " + probe.stderr
    import hashlib
    import json
    blob = os.urandom(3 * (1 << 20) + 17)
    seen = tmp_path / "seen.json"
    # Run in the stand-in's folder with an empty environment: `python -c` looks in the working folder first,
    # and from api/ it would find the REAL gs_api and call a real update server client.
    env = {"PATH": os.environ["PATH"], "SEEN": str(seen), "LISTED": "app-1"}
    r = subprocess.run([sys.executable, "-c", program, "app-1", "a description", "app-1.mender"], input=blob,
                       capture_output=True, env=env, cwd=tmp_path)
    assert r.returncode == 0, r.stderr.decode()
    got = json.loads(seen.read_text())
    assert (got["name"], got["desc"], got["sha"]) == ("app-1.mender", "a description", hashlib.sha256(blob).hexdigest())
    assert not Path(got["file"]).exists() and not Path(got["file"]).parent.exists()      # nothing left behind
    assert b"in Mender: app-1 signed=True size=3" in r.stdout
    env["LISTED"] = "another"
    assert subprocess.run([sys.executable, "-c", program, "app-1", "d", "app-1.mender"], input=b"x",
                          capture_output=True, env=env, cwd=tmp_path).returncode == 1    # not listed: the tool fails
