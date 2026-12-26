"""A build tool's release identity, in a development fleet only (sec/G5a; Security-Model 0.9, A4 and U2).

A fleet is made development or production and its kind never changes. In a development fleet the fleet owner
may list a build tool (vaultctl tool-add) with the role release and nothing else; it proves a release with its
SSH key, as a person does, and the log says "tool NAME". The vault refuses a tool in any other fleet, and the
signer checks the kind again at each release. Every refusal here has its control: the same deed where it is
allowed passes."""
from __future__ import annotations

import json

import pytest

from conftest import person_request, ssh_key
from gs_vault import people, signer, store, vaultctl
from gs_vault.store import Refused
from test_release import a_manifest, release_request, verifies


@pytest.fixture
def fleets(vault, tmp_path):
    """dev (development) and prod (production), each with rita (release); the build tool's key."""
    signer.fleet_new("dev", "development")
    signer.fleet_new("prod", "production")
    rita, ritas = ssh_key(tmp_path / "rita")
    for f in ("dev", "prod"):
        signer.person_add(f, "rita", ["release"], ritas)
    tool, tools = ssh_key(tmp_path / "builder")
    return {"rita": rita, "tool": tool, "tool_pub": tools}


# ---- the fleet's kind ------------------------------------------------------------------------------------

def test_a_fleet_is_made_of_a_kind_and_shows_it(fleets):
    assert signer.fleet_kind("dev") == "development" and signer.fleet_kind("prod") == "production"
    assert signer.fleet_state("dev")["kind"] == "development"
    assert not any("has no kind" in n for n in signer.fleet_state("dev")["notices"])
    row = [r for r in store.log_lines("dev") if r["what"].startswith("a new fleet")][-1]
    assert row["kind"] == "development"
    with pytest.raises(Refused, match="kind: development or production"):
        signer.fleet_new("other", "staging")
    assert "other" not in store.fleets()


def test_vaultctl_fleet_new_asks_for_the_kind(vault, capsys):
    with pytest.raises(SystemExit):
        vaultctl.main(["fleet-new", "main"])                       # no --kind: argparse refuses
    assert "main" not in store.fleets()
    assert vaultctl.main(["fleet-new", "main", "--kind", "development"]) == 0      # control
    assert signer.fleet_kind("main") == "development"


def test_a_kind_never_changes(fleets):
    for f, k in (("dev", "production"), ("prod", "development"), ("dev", "development")):
        with pytest.raises(Refused, match="a fleet's kind never changes"):
            signer.set_fleet_kind(f, k)
    assert (signer.fleet_kind("dev"), signer.fleet_kind("prod")) == ("development", "production")
    assert store.log_lines("dev")[-1]["result"] == "refused"


def test_a_fleet_from_before_has_no_kind_until_it_is_set_once(vault):
    signer.fleet_new("old")
    s = store.state("old"); s.pop("kind")                          # as a fleet made before kinds
    store.write_atomic(store.fleet_dir("old") / "state.json", json.dumps(s).encode())
    assert signer.fleet_kind("old") == ""
    assert any("has no kind" in n for n in signer.fleet_state("old")["notices"])
    signer.set_fleet_kind("old", "development")
    assert signer.fleet_kind("old") == "development"
    assert not any("has no kind" in n for n in signer.fleet_state("old")["notices"])
    with pytest.raises(Refused, match="never changes"):
        signer.set_fleet_kind("old", "production")


# ---- listing a tool --------------------------------------------------------------------------------------

def test_a_tool_is_listed_in_a_development_fleet_only(fleets):
    with pytest.raises(Refused, match="development fleet only; 'prod' is production"):
        signer.tool_add("prod", "builder", fleets["tool_pub"])
    assert people.get("prod", "builder") is None
    assert store.log_lines("prod")[-1]["result"] == "refused"
    p = signer.tool_add("dev", "builder", fleets["tool_pub"])      # control
    assert p["tool"] is True and p["roles"] == ["release"] and len(p["keys"]) == 1
    row = store.log_lines("dev")[-1]
    assert (row["what"], row["result"], row["tool"]) == ("a build tool is listed", "given", "builder")


def test_a_fleet_of_no_kind_takes_no_tool(vault, fleets):
    signer.fleet_new("old")
    s = store.state("old"); s.pop("kind")
    store.write_atomic(store.fleet_dir("old") / "state.json", json.dumps(s).encode())
    with pytest.raises(Refused, match="of no kind"):
        signer.tool_add("old", "builder", fleets["tool_pub"])


def test_a_tool_holds_release_and_nothing_else(fleets, tmp_path):
    signer.tool_add("dev", "builder", fleets["tool_pub"])
    with pytest.raises(Refused, match="holds the role release and nothing else"):
        signer.person_roles("dev", "builder", ["release", "operator"])
    with pytest.raises(Refused, match="it has one key"):
        _, spare = ssh_key(tmp_path / "builder2")
        signer.person_add("dev", "builder", [], spare, another_key=True)
    with pytest.raises(Refused, match="release and nothing else"):
        people.add("dev", "other-tool", ["release", "operator"], ssh_key(tmp_path / "t3")[1], tool=True)
    assert people.get("dev", "builder")["roles"] == ["release"]


def test_a_tool_gets_no_certificate(fleets):
    signer.tool_add("dev", "builder", fleets["tool_pub"])
    for role in ("operator", "service", "release"):
        text, sig, _ = person_request(fleets["tool"], "dev", "builder", role=role)
        with pytest.raises(Refused, match="a tool gets no certificate"):
            signer.person_certificate("dev", text, sig)


def test_tool_remove_and_person_remove_do_not_cross(fleets):
    signer.tool_add("dev", "builder", fleets["tool_pub"])
    with pytest.raises(Refused, match="is a build tool: vaultctl tool-remove"):
        signer.person_remove("dev", "builder")
    with pytest.raises(Refused, match="is a person, not a build tool"):
        signer.tool_remove("dev", "rita")
    assert people.get("dev", "rita") and people.get("dev", "builder")
    signer.tool_remove("dev", "builder")                            # control
    assert people.get("dev", "builder") is None


# ---- a tool's release ------------------------------------------------------------------------------------

def test_a_tool_signs_a_release_of_a_development_fleet(fleets):
    signer.tool_add("dev", "builder", fleets["tool_pub"])
    m = a_manifest("ivx-image-1.0-arm64")
    text, sig = release_request(fleets["tool"], "dev", "builder", m, artifact="ivx-image-1.0-arm64")
    out = signer.release_signature("dev", text, sig, m)
    assert verifies("dev", m, out)
    row = store.log_lines("dev")[-1]
    assert (row["what"], row["for"], row["result"]) == ("a release signature", "release tool builder", "given")


def test_a_tool_listed_by_hand_in_a_production_fleet_still_signs_nothing(fleets):
    """The vault refuses the listing; if a tool's entry is there anyway (written by hand, or the fleet's
    files copied), the signer checks the kind again and refuses."""
    people.add("prod", "builder", ["release"], fleets["tool_pub"], tool=True)
    m = a_manifest()
    text, sig = release_request(fleets["tool"], "prod", "builder", m)
    with pytest.raises(Refused, match="a build tool signs a release only in a development fleet"):
        signer.release_signature("prod", text, sig, m)
    row = store.log_lines("prod")[-1]
    assert (row["result"], row["for"]) == ("refused", "tool builder")
    text, sig = release_request(fleets["rita"], "prod", "rita", m)  # control: a person in that fleet
    assert verifies("prod", m, signer.release_signature("prod", text, sig, m))


def test_a_removed_tool_signs_nothing(fleets):
    signer.tool_add("dev", "builder", fleets["tool_pub"])
    signer.tool_remove("dev", "builder")
    m = a_manifest()
    text, sig = release_request(fleets["tool"], "dev", "builder", m)
    with pytest.raises(Refused, match="no key that is listed"):
        signer.release_signature("dev", text, sig, m)


def test_the_tool_key_of_one_fleet_signs_nothing_in_another(vault, fleets):
    signer.fleet_new("dev2", "development")
    signer.tool_add("dev", "builder", fleets["tool_pub"])
    m = a_manifest()
    text, sig = release_request(fleets["tool"], "dev2", "builder", m)
    with pytest.raises(Refused, match="no key that is listed"):
        signer.release_signature("dev2", text, sig, m)


def test_vaultctl_tool_add_and_people(fleets, monkeypatch, capsys):
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO(fleets["tool_pub"]))
    assert vaultctl.main(["tool-add", "prod", "builder", "--role", "release"]) == 1
    assert "development fleet only" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO(fleets["tool_pub"]))
    assert vaultctl.main(["tool-add", "dev", "builder", "--role", "release"]) == 0
    assert "Security-Model U2" in capsys.readouterr().out
    assert vaultctl.main(["people", "dev"]) == 0
    listed = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert {p["name"]: p.get("tool", False) for p in listed} == {"builder": True, "rita": False}
    assert vaultctl.main(["fleets"]) == 0
    shown = {s["fleet"]: s for s in map(json.loads, capsys.readouterr().out.splitlines())}
    assert (shown["dev"]["kind"], shown["dev"]["tools"], shown["prod"]["tools"]) == ("development", 1, 0)
    assert vaultctl.main(["tool-remove", "dev", "builder"]) == 0


def test_tool_remove_in_a_fleet_that_is_not_says_so(vault):
    with pytest.raises(Refused, match="no fleet 'nowhere'"):
        signer.tool_remove("nowhere", "builder")
