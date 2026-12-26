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

ANY = ["app-*", "ivx-image-*"]          # the names the older tests' updates carry


def header_of(name: str) -> bytes:
    """An update's header.tar.gz whose header-info names it `name`, as the update tool writes it."""
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for n, data in (("header-info", json.dumps({"payloads": [{"type": "theia-swp"}], "artifact_provides": {
                "artifact_name": name}, "artifact_depends": {"device_type": ["t"]}}).encode()),
                        ("headers/0000/type-info", b'{"type":"theia-swp"}')):
            info = tarfile.TarInfo(n); info.size = len(data); t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def update_of(name: str, header_name: str | None = None) -> tuple[bytes, bytes]:
    """(manifest, header) of an update called `name`; its header may say another name."""
    import hashlib
    header = header_of(header_name or name)
    lines = a_manifest(name).decode().splitlines()
    lines = [x for x in lines if not x.endswith("  header.tar.gz")] + [f"{hashlib.sha256(header).hexdigest()}  header.tar.gz"]
    return ("\n".join(lines) + "\n").encode(), header


def tool_signs(fleets, fleet: str, name: str, header_name: str | None = None, header: bytes | None = None,
               who: str = "builder", key: str = "tool"):
    m, h = update_of(name, header_name)
    text, sig = release_request(fleets[key], fleet, who, m, artifact=name)
    return m, signer.release_signature(fleet, text, sig, m, h if header is None else header)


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
        signer.tool_add("prod", "builder", fleets["tool_pub"], ANY)
    assert people.get("prod", "builder") is None
    assert store.log_lines("prod")[-1]["result"] == "refused"
    p = signer.tool_add("dev", "builder", fleets["tool_pub"], ANY)      # control
    assert p["tool"] is True and p["roles"] == ["release"] and len(p["keys"]) == 1
    row = store.log_lines("dev")[-1]
    assert (row["what"], row["result"], row["tool"]) == ("a build tool is listed", "given", "builder")


def test_a_fleet_of_no_kind_takes_no_tool(vault, fleets):
    signer.fleet_new("old")
    s = store.state("old"); s.pop("kind")
    store.write_atomic(store.fleet_dir("old") / "state.json", json.dumps(s).encode())
    with pytest.raises(Refused, match="of no kind"):
        signer.tool_add("old", "builder", fleets["tool_pub"], ANY)


def test_a_tool_holds_release_and_nothing_else(fleets, tmp_path):
    signer.tool_add("dev", "builder", fleets["tool_pub"], ANY)
    with pytest.raises(Refused, match="holds the role release and nothing else"):
        signer.person_roles("dev", "builder", ["release", "operator"])
    with pytest.raises(Refused, match="it has one key"):
        _, spare = ssh_key(tmp_path / "builder2")
        signer.person_add("dev", "builder", [], spare, another_key=True)
    with pytest.raises(Refused, match="release and nothing else"):
        people.add("dev", "other-tool", ["release", "operator"], ssh_key(tmp_path / "t3")[1], tool=True, names=ANY)
    assert people.get("dev", "builder")["roles"] == ["release"]


def test_a_tool_gets_no_certificate(fleets):
    signer.tool_add("dev", "builder", fleets["tool_pub"], ANY)
    for role in ("operator", "service", "release"):
        text, sig, _ = person_request(fleets["tool"], "dev", "builder", role=role)
        with pytest.raises(Refused, match="a tool gets no certificate"):
            signer.person_certificate("dev", text, sig)


def test_tool_remove_and_person_remove_do_not_cross(fleets):
    signer.tool_add("dev", "builder", fleets["tool_pub"], ANY)
    with pytest.raises(Refused, match="is a build tool: vaultctl tool-remove"):
        signer.person_remove("dev", "builder")
    with pytest.raises(Refused, match="is a person, not a build tool"):
        signer.tool_remove("dev", "rita")
    assert people.get("dev", "rita") and people.get("dev", "builder")
    signer.tool_remove("dev", "builder")                            # control
    assert people.get("dev", "builder") is None


# ---- a tool's release ------------------------------------------------------------------------------------

def test_a_tool_signs_a_release_of_a_development_fleet(fleets):
    signer.tool_add("dev", "builder", fleets["tool_pub"], ANY)
    m, out = tool_signs(fleets, "dev", "ivx-image-1.0-arm64")
    assert verifies("dev", m, out)
    row = store.log_lines("dev")[-1]
    assert (row["what"], row["for"], row["result"]) == ("a release signature", "release tool builder", "given")


def test_a_tool_listed_by_hand_in_a_production_fleet_still_signs_nothing(fleets):
    """The vault refuses the listing; if a tool's entry is there anyway (written by hand, or the fleet's
    files copied), the signer checks the kind again and refuses."""
    people.add("prod", "builder", ["release"], fleets["tool_pub"], tool=True, names=ANY)
    m = a_manifest()
    text, sig = release_request(fleets["tool"], "prod", "builder", m)
    with pytest.raises(Refused, match="a build tool signs a release only in a development fleet"):
        signer.release_signature("prod", text, sig, m)
    row = store.log_lines("prod")[-1]
    assert (row["result"], row["for"]) == ("refused", "tool builder")
    text, sig = release_request(fleets["rita"], "prod", "rita", m)  # control: a person in that fleet
    assert verifies("prod", m, signer.release_signature("prod", text, sig, m))


def test_a_removed_tool_signs_nothing(fleets):
    signer.tool_add("dev", "builder", fleets["tool_pub"], ANY)
    signer.tool_remove("dev", "builder")
    m = a_manifest()
    text, sig = release_request(fleets["tool"], "dev", "builder", m)
    with pytest.raises(Refused, match="no key that is listed"):
        signer.release_signature("dev", text, sig, m)


def test_the_tool_key_of_one_fleet_signs_nothing_in_another(vault, fleets):
    signer.fleet_new("dev2", "development")
    signer.tool_add("dev", "builder", fleets["tool_pub"], ANY)
    m = a_manifest()
    text, sig = release_request(fleets["tool"], "dev2", "builder", m)
    with pytest.raises(Refused, match="no key that is listed"):
        signer.release_signature("dev2", text, sig, m)


def test_vaultctl_tool_add_and_people(fleets, monkeypatch, capsys):
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO(fleets["tool_pub"]))
    assert vaultctl.main(["tool-add", "prod", "builder", "--role", "release", "--names", "app-*"]) == 1
    assert "development fleet only" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO(fleets["tool_pub"]))
    assert vaultctl.main(["tool-add", "dev", "builder", "--role", "release", "--names", "app-*"]) == 0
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


# ---- the update names a tool may sign (sec/G5b, the owner's decision of 26 December 2026) ---------------

IVX = ["first-20[0-9]*", "vm1-20[0-9]*", "pi4-20[0-9]*", "ivx-trial-*"]


def test_a_tool_signs_only_names_its_patterns_allow(fleets):
    signer.tool_add("dev", "builder", fleets["tool_pub"], IVX)
    for name in ("first-20261226-1", "vm1-2026.12.26", "pi4-20270101", "ivx-trial-20261226161540"):
        m, out = tool_signs(fleets, "dev", name)
        assert verifies("dev", m, out), name
    for name in ("x", "first-19991231", "vm2-2026", "ivx-trial", "app-1.2.3-arm64", "FIRST-2026"):
        with pytest.raises(Refused, match=f"may sign only updates named .*; '{name}' is not one"):
            tool_signs(fleets, "dev", name)
        assert store.log_lines("dev")[-1]["result"] == "refused"


def test_the_name_checked_is_the_one_the_header_gives(fleets):
    """theia's case: the text says a listed name, the update's header another. A board installs the header's."""
    signer.tool_add("dev", "builder", fleets["tool_pub"], IVX)
    with pytest.raises(Refused, match="the update's header names it 'anything-the-tool-wants'"):
        tool_signs(fleets, "dev", "first-20261226-1", header_name="anything-the-tool-wants")
    # a header that is not the one the manifest lists
    with pytest.raises(Refused, match="not the one the manifest lists"):
        tool_signs(fleets, "dev", "first-20261226-1", header=header_of("first-20261226-1") + b"\0")
    # no header at all, from a tool
    with pytest.raises(Refused, match="header: the update's header.tar.gz"):
        tool_signs(fleets, "dev", "first-20261226-1", header=b"")
    # a header that is no header, though listed
    m, out = tool_signs(fleets, "dev", "first-20261226-1")                           # control
    assert verifies("dev", m, out)


def test_a_person_who_sends_the_header_is_held_to_it_too(fleets):
    m, h = update_of("app-1.0", header_name="app-2.0")
    text, sig = release_request(fleets["rita"], "dev", "rita", m, artifact="app-1.0")
    with pytest.raises(Refused, match="header names it 'app-2.0'"):
        signer.release_signature("dev", text, sig, m, h)
    m, h = update_of("app-1.0")
    text, sig = release_request(fleets["rita"], "dev", "rita", m, artifact="app-1.0")
    assert verifies("dev", m, signer.release_signature("dev", text, sig, m, h))       # control


def test_a_person_signs_any_name(fleets):
    m = a_manifest()
    text, sig = release_request(fleets["rita"], "dev", "rita", m, artifact="x")       # control: not a tool
    assert verifies("dev", m, signer.release_signature("dev", text, sig, m))


def test_a_tool_without_patterns_signs_nothing(fleets):
    """A tool listed before patterns existed has none: it signs nothing until tool-names gives it some."""
    signer.tool_add("dev", "builder", fleets["tool_pub"], ["ivx-trial-*"])
    p = people.get("dev", "builder"); p.pop("names"); people._write("dev", p)
    with pytest.raises(Refused, match="it has none"):
        tool_signs(fleets, "dev", "ivx-trial-1")
    signer.tool_names("dev", "builder", ["ivx-trial-*"])                                  # control
    m, out = tool_signs(fleets, "dev", "ivx-trial-1")
    assert verifies("dev", m, out)
    assert store.log_lines("dev")[-1]["for"] == "release tool builder"


@pytest.mark.parametrize("bad", ["*", "??*", "a*", "[0-9]*x", "ivx-*/..", "ivx *", "", "x" * 101,
                                 "*-*-*-*", "*.*.*.*", "*1*2*3*", "iv*-trial", "ab[0-9]-*"])
def test_patterns_that_match_nearly_everything_or_are_not_names_are_refused(fleets, bad):
    with pytest.raises(Refused, match="names:"):
        signer.tool_add("dev", "builder", fleets["tool_pub"], [bad])
    assert people.get("dev", "builder") is None


def test_patterns_are_for_tools_only_and_tool_add_needs_them(fleets, tmp_path):
    with pytest.raises(Refused, match="names: one to"):
        signer.tool_add("dev", "builder", fleets["tool_pub"], [])
    with pytest.raises(Refused, match="only a build tool"):
        signer.tool_names("dev", "rita", ["ivx-*"])
    with pytest.raises(Refused, match="only a build tool"):
        people.add("dev", "pat", ["release"], ssh_key(tmp_path / "pat")[1], names=["ivx-*"])


def test_vaultctl_tool_add_asks_for_names_and_tool_names_sets_them(fleets, monkeypatch, capsys):
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO(fleets["tool_pub"]))
    with pytest.raises(SystemExit):
        vaultctl.main(["tool-add", "dev", "builder", "--role", "release"])              # no --names
    assert people.get("dev", "builder") is None
    monkeypatch.setattr("sys.stdin", io.StringIO(fleets["tool_pub"]))
    assert vaultctl.main(["tool-add", "dev", "builder", "--role", "release", "--names", "ivx-trial-*"]) == 0
    assert vaultctl.main(["tool-names", "dev", "builder", *sum((["--names", n] for n in IVX), [])]) == 0
    capsys.readouterr()
    assert vaultctl.main(["people", "dev"]) == 0
    listed = {p["name"]: p for p in map(json.loads, capsys.readouterr().out.splitlines())}
    assert listed["builder"]["names"] == sorted(IVX) and "names" not in listed["rita"]
