"""The move of a station's keys from before into the vault, in two deeds (step 2, lines 5 and 19)."""
from __future__ import annotations

import json

import pytest

import conftest
from conftest import cert_from, csr_for, old_station
from gs_vault import certs, signer, store, vaultctl
from gs_vault.store import AT_THE_HOST, Refused

UNITS = [{"unit": "car1", "key_sha256": "ab" * 32, "cert_not_after": "2027-03-01T00:00:00+00:00"},
         {"unit": "car2"}, {"unit": "pi-bench", "vehicle": "bench"}]


@pytest.fixture
def old(tmp_path):
    return old_station(tmp_path / "old")


def files(old) -> dict:
    return {p.name: p.read_bytes() for d in (old["ca_dir"], old["rel_dir"]) if d for p in d.iterdir()}


def test_without_the_owners_yes_the_move_is_shown_and_nothing_is_changed(vault, old):
    before = files(old)
    plan = signer.move_in("main", old["ca_dir"], old["rel_dir"], UNITS, yes=False)
    assert plan == {"fleet": "main", "ca_name": "perotheia fleet CA", "ca_not_after": plan["ca_not_after"],
                    "release_key": True, "units": ["car1", "car2", "pi-bench"], "certified_but_not_listed": [],
                    "moved": False}
    assert list(vault.iterdir()) == [] and files(old) == before


def test_the_move_brings_the_same_ca_and_release_key_and_the_boards_from_before(vault, old):
    before = files(old)
    assert signer.move_in("main", old["ca_dir"], old["rel_dir"], UNITS, yes=True)["moved"]
    assert (vault / "main/ca/ca.crt").read_bytes() == before["ca.crt"]          # the CA the boards know
    assert (vault / "main/ca/ca.key").read_bytes() == before["ca.key"]
    assert (vault / "main/release/release.key").read_bytes() == before["artifact-signing-key.pem"]
    assert (vault / "main/release/release.pub").read_bytes() == before["artifact-verify-key.pem"]
    assert files(old) == before                    # the first deed leaves the old places whole
    assert store.default_fleet() == "main" and not (vault / "main.incoming").exists()
    units = {u["unit"]: u for u in store.units("main")}
    assert sorted(units) == ["car1", "car2", "pi-bench"]
    assert all(u["state"] == "active" and u["lifecycle"] == "from before the vault" and u["fleet"] == "main"
               for u in units.values())
    assert units["car1"]["public_keys"]["certificate"] == "ab" * 32 and units["pi-bench"]["vehicle"] == "bench"
    last = store.log_lines("main")[-1]
    assert (last["for"], last["result"], last["units"]) == (AT_THE_HOST, "given", 3)


def test_a_certificate_from_before_is_the_moved_fleets(vault, old):
    board = cert_from(old["ca_key"], old["ca_crt"], "car1", "rig")
    person = cert_from(old["ca_key"], old["ca_crt"], "ada", "operator")
    signer.move_in("main", old["ca_dir"], old["rel_dir"], UNITS, yes=True)
    assert signer.check("main", board)["role"] == "rig" and signer.check("main", person)["name"] == "ada"
    new = conftest.board("main", "car9")[1]                                    # and the same CA signs on
    assert new["ca_pem"].encode() == (old["ca_dir"] / "ca.crt").read_bytes()


def test_what_the_signer_from_before_wrote_of_a_board_goes_into_its_entry(vault, old, capsys, tmp_path):
    rows = [{"device_id": "car2", "role": "rig", "serial": "1a", "not_after": "2027-01-01T00:00:00+00:00"},
            {"device_id": "car2", "role": "rig", "serial": "2b", "not_after": "2027-02-20T00:00:00+00:00"},
            {"device_id": "ada", "role": "operator", "serial": "3c", "not_after": "2027-01-05T00:00:00+00:00"},
            {"device_id": "scrapped-7", "role": "rig", "serial": "4d", "not_after": "2026-12-30T00:00:00+00:00"}]
    (old["ca_dir"] / "issued.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    plan = signer.move_in("main", old["ca_dir"], old["rel_dir"], UNITS, yes=False)
    assert plan["certified_but_not_listed"] == ["scrapped-7"]           # the owner sees it; it is not written
    signer.move_in("main", old["ca_dir"], old["rel_dir"], UNITS, yes=True)
    car2 = store.unit("main", "car2")
    assert (car2["certificate_serial"], car2["certificate_not_after"]) == ("2b", "2027-02-20T00:00:00+00:00")
    assert store.unit("main", "car1")["certificate_not_after"] == "2027-03-01T00:00:00+00:00"   # the list's own word
    assert store.unit("main", "scrapped-7") is None and store.unit("main", "ada") is None
    assert [r["serial"] for r in signer.issued("main")][:4] == ["1a", "2b", "3c", "4d"]


def test_after_the_first_deed_the_station_says_that_the_keys_are_in_two_places(vault, old, capsys):
    signer.move_in("main", old["ca_dir"], old["rel_dir"], [], yes=True)
    s = signer.fleet_state("main")
    assert s["keys_in_two_places"] and "finish the move (vaultctl move-in main --finish)" in s["notices"][0]
    assert vaultctl.main(["fleets"]) == 0
    assert "NOTICE main: this fleet's keys are in two places" in capsys.readouterr().err
    with pytest.raises(Refused, match="two places"):
        signer.move_in("main", old["ca_dir"], old["rel_dir"], [], yes=True)


def test_the_finish_removes_the_old_private_files_and_leaves_the_public_ones(vault, old):
    before = files(old)
    signer.move_in("main", old["ca_dir"], old["rel_dir"], UNITS, yes=True)
    gone = signer.move_finish("main", old["ca_dir"], old["rel_dir"])
    assert sorted(g.rsplit("/", 1)[1] for g in gone) == ["artifact-signing-key.pem", "ca.key"]
    after = files(old)
    assert "ca.key" not in after and "artifact-signing-key.pem" not in after
    assert after["ca.crt"] == before["ca.crt"] and after["artifact-verify-key.pem"] == before["artifact-verify-key.pem"]
    assert signer.MOVED_NOTE in after and b"PRIVATE" not in after[signer.MOVED_NOTE]
    s = signer.fleet_state("main")
    assert not s["keys_in_two_places"] and s["notices"] == [signer.NO_PEOPLE.replace("FLEET", "main"),
                                                            signer.NO_KIND.replace("FLEET", "main")]   # moved: no kind yet
    assert (vault / "main/ca/ca.key").read_bytes() == before["ca.key"]
    assert store.log_lines("main")[-1]["removed"] == 2
    with pytest.raises(Refused, match="nothing to finish"):
        signer.move_finish("main", old["ca_dir"], old["rel_dir"])


def test_a_finish_that_was_cut_off_is_finished_by_the_next_one(vault, old):
    signer.move_in("main", old["ca_dir"], old["rel_dir"], [], yes=True)
    (old["ca_dir"] / signer.MOVED_NOTE).write_text("begun")       # the finish wrote its note, removed the first
    (old["ca_dir"] / "ca.key").unlink()                           # file, and then was cut off
    assert [g.rsplit("/", 1)[1] for g in signer.move_finish("main", old["ca_dir"], old["rel_dir"])] == [
        "artifact-signing-key.pem"]
    assert not signer.fleet_state("main")["keys_in_two_places"]


def test_the_finish_at_a_place_that_is_not_the_old_one_is_not_a_finish(vault, old, tmp_path):
    """theia's review: an empty folder as the old place gave "0 removed" and "finished", while the old private
    key lay where it was. A key that is not there is right only beside the note of a finish begun there."""
    signer.move_in("main", old["ca_dir"], old["rel_dir"], [], yes=True)
    empty = tmp_path / "empty"
    empty.mkdir()
    for ca, rel in ((empty, old["rel_dir"]), (old["ca_dir"], empty), (empty, empty), (tmp_path / "nowhere", old["rel_dir"])):
        with pytest.raises(Refused, match="not this fleet's old place"):
            signer.move_finish("main", ca, rel)
        assert signer.fleet_state("main")["keys_in_two_places"]
        assert (old["ca_dir"] / "ca.key").exists() and (old["rel_dir"] / "artifact-signing-key.pem").exists()
        assert store.log_lines("main")[-1]["result"] == "refused"
    assert list(empty.iterdir()) == []                             # and nothing was written there either


def test_the_vaults_copy_is_on_the_disk_and_the_note_is_written_before_an_old_key_goes(vault, old, monkeypatch):
    """A power cut between the two must leave one copy: the vault's files are forced to the disk first; and a
    finish that is cut off is known as begun by its note."""
    signer.move_in("main", old["ca_dir"], old["rel_dir"], [], yes=True)
    seen = []
    real_tree, real_unlink = store.sync_tree, type(old["ca_dir"]).unlink

    def tree(d):
        seen.append(("sync", d.name, (old["ca_dir"] / "ca.key").exists(), (old["rel_dir"] / "artifact-signing-key.pem").exists()))
        real_tree(d)

    def unlink(self, *a, **k):
        seen.append(("unlink", self.name, (self.parent / signer.MOVED_NOTE).exists()))
        real_unlink(self, *a, **k)
    monkeypatch.setattr(store, "sync_tree", tree)
    monkeypatch.setattr(type(old["ca_dir"]), "unlink", unlink)
    signer.move_finish("main", old["ca_dir"], old["rel_dir"])
    assert seen == [("sync", "main", True, True), ("unlink", "ca.key", True), ("unlink", "artifact-signing-key.pem", True)]


def test_every_key_file_is_forced_to_the_disk_when_it_is_written(vault, old, monkeypatch):
    import os
    synced = []
    real = os.fsync

    def fsync(fd):
        synced.append(os.readlink(f"/proc/self/fd/{fd}"))
        real(fd)
    monkeypatch.setattr(os, "fsync", fsync)
    signer.move_in("main", old["ca_dir"], old["rel_dir"], [], yes=True)
    names = {p.rsplit("/", 1)[1] for p in synced}
    assert {"ca.key", "ca.crt", "release.key", "release.pub", "main.incoming", "ca", "release"} <= names
    assert str(vault) in synced                                   # the rename itself: the vault's own folder
    synced.clear()
    signer.fleet_new("b")
    assert {"ca.key", "release.key", "b.incoming"} <= {p.rsplit("/", 1)[1] for p in synced} and str(vault) in synced


def test_the_finish_touches_only_this_fleets_keys(vault, old, tmp_path):
    signer.move_in("main", old["ca_dir"], old["rel_dir"], [], yes=True)
    other = old_station(tmp_path / "another")
    before = files(other)
    with pytest.raises(Refused, match="not this fleet's key; nothing was removed"):
        signer.move_finish("main", other["ca_dir"], other["rel_dir"])
    with pytest.raises(Refused, match="not this fleet's key; nothing was removed"):
        signer.move_finish("main", old["ca_dir"], other["rel_dir"])      # one right, one wrong: none goes
    assert files(other) == before and (old["ca_dir"] / "ca.key").exists()
    assert signer.fleet_state("main")["keys_in_two_places"] and store.log_lines("main")[-1]["result"] == "refused"
    with pytest.raises(Refused, match="--release-from"):
        signer.move_finish("main", old["ca_dir"], None)


def test_a_move_cut_off_before_its_one_step_leaves_no_fleet_and_the_old_places_whole(vault, old, monkeypatch):
    import os
    before = files(old)

    def cut(*_a):
        raise KeyboardInterrupt
    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        m.setattr(os, "rename", cut)
        signer.move_in("main", old["ca_dir"], old["rel_dir"], UNITS, yes=True)
    assert store.fleets() == [] and (vault / "main.incoming").exists() and files(old) == before
    with pytest.raises(Refused):
        signer.check("main", cert_from(old["ca_key"], old["ca_crt"], "car1", "rig"))   # the signer has no such fleet
    assert signer.move_in("main", old["ca_dir"], old["rel_dir"], UNITS, yes=True)["moved"]   # begun anew
    assert store.fleets() == ["main"] and not (vault / "main.incoming").exists()


def test_what_is_not_a_stations_own_pair_of_files_is_not_moved(vault, old, tmp_path):
    other = old_station(tmp_path / "another")
    (old["ca_dir"] / "ca.crt").write_bytes((other["ca_dir"] / "ca.crt").read_bytes())
    with pytest.raises(Refused, match="not the certificate of ca.key"):
        signer.move_in("main", old["ca_dir"], old["rel_dir"], [], yes=True)
    with pytest.raises(Refused, match="not the public half"):
        signer.move_in("main", other["ca_dir"], _mixed(tmp_path, other), [], yes=True)
    with pytest.raises(Refused, match="not at"):
        signer.move_in("main", tmp_path / "nowhere", None, [], yes=True)
    assert store.fleets() == [] and not any(vault.iterdir())


def _mixed(tmp_path, other):
    """A release folder whose public file is another key's."""
    third = old_station(tmp_path / "third")
    (third["rel_dir"] / "artifact-verify-key.pem").write_bytes((other["rel_dir"] / "artifact-verify-key.pem").read_bytes())
    return third["rel_dir"]


def test_one_stations_ca_from_before_is_moved_in_once(vault, old, tmp_path):
    signer.move_in("main", old["ca_dir"], old["rel_dir"], [], yes=True)
    second = old_station(tmp_path / "second")              # every CA from before has the same name
    with pytest.raises(Refused, match="is in the vault already"):
        signer.move_in("other", second["ca_dir"], second["rel_dir"], [], yes=True)
    signer.fleet_new("other")                              # a new fleet has a name of its own
    assert {s["ca_name"] for s in signer.fleets_state()} == {"perotheia fleet CA", "perotheia fleet CA other"}


def test_a_station_without_a_release_key_moves_its_ca_alone(vault, tmp_path):
    o = old_station(tmp_path / "old", release=False)
    signer.move_in("main", o["ca_dir"], None, [], yes=True)
    assert not signer.fleet_state("main")["release_key"]
    signer.move_finish("main", o["ca_dir"], None)
    assert not (o["ca_dir"] / "ca.key").exists()


@pytest.mark.parametrize("rows", ['{"units": [{"unit": "car1"}, {"unit": "car1"}]}', '{"units": [{"unit": "../x"}]}',
                                  '{"units": [{"name": "car1"}]}', '[]', 'no json'])
def test_the_list_of_boards_has_one_form(vault, tmp_path, rows):
    f = tmp_path / "units.json"
    f.write_text(rows)
    with pytest.raises(Refused):
        signer.read_units(f)


def test_the_command_asks_for_the_list_of_boards_and_for_the_yes(vault, old, tmp_path, capsys):
    base = ["move-in", "main", "--ca-from", str(old["ca_dir"]), "--release-from", str(old["rel_dir"])]
    assert vaultctl.main(base) == 1 and "a board that is not in the register is not served" in capsys.readouterr().err
    f = tmp_path / "units.json"
    f.write_text(json.dumps({"units": UNITS}))
    assert vaultctl.main(base + ["--units", str(f)]) == 0
    out = capsys.readouterr().out
    assert "NOTHING WAS CHANGED" in out and "  car1\n  car2\n  pi-bench\n" in out and store.fleets() == []
    assert vaultctl.main(base + ["--units", str(f), "--yes"]) == 0
    assert "MOVED. The old private files are still where they were" in capsys.readouterr().out
    assert vaultctl.main(["move-in", "main", "--ca-from", str(old["ca_dir"]), "--finish"]) == 1    # which release place?
    assert vaultctl.main(base + ["--finish"]) == 0 and "no way back" in capsys.readouterr().out
    assert vaultctl.main(["log", "main"]) == 0
    assert capsys.readouterr().out.count('"for": "at the host"') == 2


@pytest.mark.parametrize("deed", ["move-in", "fleet-new"])
def test_a_deed_run_as_root_leaves_every_file_it_wrote_to_the_vaults_user(vault, old, monkeypatch, deed):
    """The move runs as root to read the old places (`--user 0`). Every file it writes into the vault, the
    default fleet's name included, is then the vault's user's: else the signer cannot read it (found on the
    host in part C: web-cert refused with 'Permission denied: .default-fleet')."""
    import os
    given = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda p, uid, gid: given.append(str(p)))
    if deed == "move-in":
        signer.move_in("main", old["ca_dir"], old["rel_dir"], UNITS, yes=True)
    else:
        signer.fleet_new("main")
    written = {str(p) for p in vault.rglob("*")}
    assert written and written <= set(given), sorted(written - set(given))
    assert str(vault / ".default-fleet") in given
