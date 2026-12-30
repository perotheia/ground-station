"""Released images: the switch between building and running them, and what the workflows that make them may do."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = sorted((REPO / ".github" / "workflows").glob("*.yml"))
OURS = ["colony-api", "gs-api", "gs-depot", "gs-vault", "gs-web"]


def _config(tmp_path, repo: Path) -> subprocess.CompletedProcess:
    if not shutil.which("docker") or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("NOT RUN: docker compose is not here")
    needed = {v: "x" for v in re.findall(r"\$\{([A-Z0-9_]+):\?", (repo / "docker-compose.yml").read_text())}
    needed |= {"COMPOSE_PROFILES": "depot", "COMPOSE_FILE": "docker-compose.yml:docker-compose.images.yml"}
    (repo / ".env").write_text("".join(f"{k}={v}\n" for k, v in needed.items()))
    return subprocess.run(["docker", "compose", "config", "--format", "json"], cwd=repo, capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)})


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "ground-station"
    (r / "tools").mkdir(parents=True)
    for f in ("docker-compose.yml", "docker-compose.images.yml", "tools/images.py"):
        shutil.copy(REPO / f, r / f)
    return r


def _set(repo: Path, *pairs: str) -> int:
    return subprocess.run([sys.executable, repo / "tools" / "images.py", "set", *pairs], capture_output=True).returncode


def test_with_the_released_images_a_station_builds_none_of_ours(tmp_path, repo):
    refs = {s: f"ghcr.io/perotheia/{s}:1.2.3@sha256:{i:064x}" for i, s in enumerate(OURS)}
    assert _set(repo, *(f"{s}={r}" for s, r in refs.items())) == 0
    r = _config(tmp_path, repo)
    assert r.returncode == 0, r.stderr
    services = json.loads(r.stdout)["services"]
    assert {s: services[s]["image"] for s in OURS} == refs and not [s for s in OURS if services[s].get("build")]
    assert any(v["target"] == "/colony" for v in services["colony-api"]["volumes"])     # the plays, from the checkout of colony


def test_what_is_not_released_is_said(tmp_path, repo):
    text = (repo / "docker-compose.images.yml").read_text()
    (repo / "docker-compose.images.yml").write_text(re.sub(r'image: ".*"', 'image: "${NOT_YET:?no release is written here yet}"', text))
    r = _config(tmp_path, repo)
    assert r.returncode != 0 and "no release is written here yet" in r.stderr


@pytest.mark.parametrize("pair", ["gs-api=ghcr.io/perotheia/gs-api:1.2.3", "gs-api=ghcr.io/perotheia/gs-api:latest@sha256:" + "0" * 64,
                                  "gs-api=ghcr.io/perotheia/gs-web:1.2.3@sha256:" + "0" * 64, "gs-api=ghcr.io/other/gs-api:1.2.3@sha256:" + "0" * 64,
                                  "gs-new=ghcr.io/perotheia/gs-new:1.2.3@sha256:" + "0" * 64])
def test_an_image_is_named_by_its_digest_or_not_at_all(repo, pair):
    before = (repo / "docker-compose.images.yml").read_text()
    assert _set(repo, pair) != 0 and (repo / "docker-compose.images.yml").read_text() == before


def test_the_tracked_file_names_every_image_by_a_digest_or_says_that_there_is_none():
    said = dict(re.findall(r'(?m)^  (gs-[a-z]+|colony-api): \{build: !reset null, image: "(.*)"\}$', (REPO / "docker-compose.images.yml").read_text()))
    assert sorted(said) == OURS
    for service, image in said.items():
        assert image.startswith("${NOT_YET:?") or re.fullmatch(rf"ghcr\.io/perotheia/{service}:[0-9.]+@sha256:[0-9a-f]{{64}}", image), image


def test_the_workflows_pin_what_they_use_and_only_the_push_may_write_packages():
    assert [w.name for w in WORKFLOWS] == ["ci.yml", "release.yml"]
    for w in WORKFLOWS:
        text = w.read_text()
        for uses in re.findall(r"uses: (\S+)", text):
            assert uses.startswith("./") or re.fullmatch(r"actions/[a-z-]+@[0-9a-f]{40}", uses), uses
        assert set(re.findall(r"secrets\.([A-Z_]+)", text)) <= {"GITHUB_TOKEN"} and "pull_request_target" not in text
        assert "latest" not in re.sub(r"(?m)^\s*#.*$", "", text)
        assert text.count("actions/checkout@") == text.count("persist-credentials: false")
    ci, release = (yaml.safe_load(w.read_text()) for w in WORKFLOWS)
    assert ci["permissions"] == {"contents": "read"} and not [j for j in ci["jobs"].values() if "permissions" in j]
    assert release["permissions"] == {} and list(release[True]) == ["push"] and list(release[True]["push"]) == ["tags"]
    writes = {name: sorted(k for k, v in job["permissions"].items() if v == "write") for name, job in release["jobs"].items()}
    assert writes == {"may-it": [], "tests": [], "images": ["attestations", "id-token", "packages"], "release": ["contents"]}
    assert "tests" in release["jobs"]["images"]["needs"] and release["jobs"]["tests"]["uses"] == "./.github/workflows/ci.yml"


@pytest.mark.parametrize("part", ["api", "vault", "web"])
def test_what_goes_into_an_image_is_a_list_of_what_may(part):
    lines = [x for x in (REPO / part / ".dockerignore").read_text().split("\n") if x and not x.startswith("#")]
    assert lines[0] == "*" and all(x.startswith(("!", "**/")) for x in lines[1:]) and "!**" not in lines
    assert (REPO / part / "image-contents.txt").is_file()
