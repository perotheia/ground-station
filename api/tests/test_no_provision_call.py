"""Nothing here sends a board its key (security model, rules Z2 and P4): com's call Provisioning/Provision,
which carried a private key and a VPN auth key over the wire, is gone, and so is its one client, the
enrolment tool's `enroll` and `recover`. The status read stays."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TOOL = REPO / "enroll" / "rig_enroll.py"
_SOURCE = {".py", ".sh", ".js", ".jsx", ".mjs", ".yml", ".yaml", ".json", ".proto", ".template"}
_SKIP = {".git", "node_modules", "dist", "records", "__pycache__", "recordings"}


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("verb", ["enroll", "recover"])
def test_the_enrolment_tool_no_longer_sends_anything(verb, tmp_path):
    cfg = tmp_path / "enroll.json"
    cfg.write_text('{"machine": "unit-0001", "target": "127.0.0.1:1"}')
    r = _run(verb, str(cfg))
    assert r.returncode == 2 and "invalid choice" in r.stderr, r.stderr


def test_the_status_read_is_still_offered():
    r = _run("status", "--help")
    assert r.returncode == 0 and "--target" in r.stdout


def test_no_source_calls_or_builds_the_provision_call():
    """The call's request type, its stub method and its wire name appear in no source of this repository."""
    pat = re.compile(r"ProvisionRequest\b|\.Provision\(|Provisioning/Provision\b|vpn_authkey\s*=\s*authkey")
    bad = []
    for f in sorted(REPO.rglob("*")):
        if not f.is_file() or f.suffix not in _SOURCE or _SKIP & set(f.parts) or f == Path(__file__).resolve():
            continue
        for n, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
            if pat.search(line):
                bad.append(f"{f.relative_to(REPO)}:{n}: {line.strip()[:120]}")
    assert not bad, "\n".join(bad)
