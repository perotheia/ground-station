"""An update is held against each machine before it is sent (gs_api/checks.py)."""
from __future__ import annotations

import pytest
from conftest import KEY, make_artifact
from test_app_rollouts import AI64_ID, _roll, _second_rig

from gs_api import checks

FITS = """#!/bin/sh
in=$(cat)
echo x >> "$0.asked"
case "$in" in *'"name": "ai64-bench"'*) echo "it starts from b1, this one has b2"; exit 1 ;; *broken*) exit 3 ;; esac
"""


@pytest.fixture
def station(tmp_path, monkeypatch, mender):
    (tmp_path / "bundle").write_text(FITS)
    (tmp_path / "bundle").chmod(0o755)
    monkeypatch.setenv("GS_CHECKS", str(tmp_path))
    monkeypatch.setenv("GS_RECORDS", str(tmp_path / "made"))
    mender.__class__ = checks.guarded(type(mender))
    mender.artifacts += [make_artifact("b-3", kind="bundle"), make_artifact("broken-3", kind="bundle"), make_artifact("other-3", kind="single-file"),
                         make_artifact("elsewhere-3", kind="bundle", device_types=("pi",))]
    return tmp_path


def test_each_machine_has_its_own_answer(wire, mender, colony, station):
    bench = _second_rig(mender, colony)
    c = wire()
    r = c.post("/api/deployments/app", headers=KEY, json={"artifact_name": "b-3", "devices": [AI64_ID, bench], "check_only": True})
    assert r.status_code == 201 and r.json()["id"] is None and not mender.created_deployments
    assert [d["id"] for d in r.json()["devices"]] == [AI64_ID] and r.json()["refused"] == [{"id": bench, "name": "ai64-bench", "why": "it starts from b1, this one has b2"}]
    r = _roll(c, "b-3", [AI64_ID, bench])
    assert r.status_code == 201 and mender.created_deployments[-1]["devices"] == [AI64_ID] and r.json()["refused"][0]["id"] == bench
    r = _roll(c, "b-3", [bench])
    assert r.status_code == 422 and "ai64-bench: it starts from b1" in r.text and len(mender.created_deployments) == 1


def test_not_checked_is_not_sent(wire, mender, station):
    c = wire()
    r = _roll(c, "broken-3", [AI64_ID])
    assert r.status_code == 422 and "could not be checked: the check ended with 3" in r.text
    (station / "bundle").chmod(0o644)
    r = _roll(c, "b-3", [AI64_ID])
    assert r.status_code == 422 and "could not be checked: PermissionError" in r.text and not mender.created_deployments


def test_no_way_of_the_station_passes_it(mender, colony, station):
    bench = _second_rig(mender, colony)
    with pytest.raises(checks.Refused, match="does not fit: .*it starts from b1"):
        mender.create_deployment("x", "b-3", [AI64_ID, bench])
    with pytest.raises(checks.Refused, match="is for another"):
        mender.create_deployment("x", "elsewhere-3", [AI64_ID])
    with pytest.raises(checks.Refused, match="not in Mender's inventory"):
        mender.create_deployment("x", "b-3", ["nobody"])
    assert not mender.created_deployments


def test_a_kind_without_a_check_is_as_before(wire, mender, station):
    r = _roll(wire(), "other-3", [AI64_ID])
    assert r.status_code == 201 and r.json()["refused"] == [] and not (station / "bundle.asked").exists()


def test_one_made_past_the_station_is_seen(wire, mender, station, monkeypatch):
    c = wire()
    mine = _roll(c, "b-3", [AI64_ID]).json()["id"]
    past = type(mender).__mro__[1].create_deployment(mender, "straight", "b-3", [AI64_ID])
    rows = {d["id"]: d["past_station"] for d in c.get("/api/deployments", headers=KEY).json()["deployments"] if d["authority"] == "app"}
    assert rows[mine] is False and rows[past] is True
    monkeypatch.delenv("GS_RECORDS")
    assert {d["past_station"] for d in c.get("/api/deployments", headers=KEY).json()["deployments"] if d["authority"] == "app"} == {None}
