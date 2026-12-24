"""Regression tests for the operator's provisioning path (spec ui-provisioning, part G)."""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path

import pytest

from conftest import GS_PUBKEY, KEY, FakeMender, new_pubkey, provision_log, wait_for

AI64_ID = "94b200f0-edf7-432d-84d8-83d0ea49a750"
AI64_VPN = "100.64.0.60"


def _add(client, **body):
    req = {"name": "rig-new", "address": "10.0.0.50", "user": "debian", "role": "master"}
    req.update(body)
    return client.post("/api/rigs", json=req, headers=KEY)


# ── ONE fleet list ───────────────────────────────────────────────────────────
def test_fleet_one_list(wire, com_calls):
    c = wire()
    r = c.get("/api/fleet", headers=KEY)
    assert r.status_code == 200, r.text
    rows = r.json()
    assert isinstance(rows, list)
    names = [x["name"] for x in rows]
    assert len(names) == len(set(names)), f"a device appears twice: {names}"

    ai = next(x for x in rows if x["name"] == "ai64-proto")
    assert ai["source"] == "mender+colony"
    assert ai["mender_id"] == AI64_ID and ai["auth_status"] == "accepted"
    assert ai["vpn_ip"] == AI64_VPN and ai["artifact"] == "base-0.1.0-trixie-arm64"
    assert ai["last_run"] and ai["last_run"]["status"] == "success"
    assert ai["com"]["state"] == "mtls"

    sk = next(x for x in rows if x["name"] == "sk-tda4vm")
    assert sk["source"] == "colony"
    assert sk["mender_id"] is None and sk["auth_status"] is None
    assert sk["rig_class"] == "opkg"                  # from the provision log (an older colony-api)
    assert sk["vpn_ip"] == "100.64.0.20" and sk["role"] == "master"
    assert sk["base_version"] == "0.3.0-trixie-arm64"
    assert sk["last_run"]["kind"] == "provision"
    for x in rows:
        assert set(x) >= {"name", "source", "mender_id", "auth_status", "rig_class", "role", "address", "vpn_ip",
                          "base_version", "last_run", "com", "artifact"}
        assert x["com"]["state"] in ("mtls", "plaintext", "down", "unknown")
    # the com probe goes to the reachable address, never the AI-64's inventory 192.168.64.2
    targets = [t for k, t in com_calls if k == "com_state"]
    assert f"{AI64_VPN}:7700" in targets and not any(t.startswith("192.168.64.") for t in targets)


def test_fleet_rig_class_from_new_colony_field(wire, colony):
    sk = next(d for d in colony.journal.values() if d["rig"] == "sk-tda4vm")
    sk["rig_class"] = "opkg"
    colony.logs.pop(sk["id"])                         # the field alone is enough
    rows = wire().get("/api/fleet?com=false", headers=KEY).json()
    assert next(x for x in rows if x["name"] == "sk-tda4vm")["rig_class"] == "opkg"


def test_fleet_survives_a_mender_outage(wire, mender, monkeypatch):
    monkeypatch.setattr(mender, "auth_devices", lambda: (_ for _ in ()).throw(RuntimeError("mender down")))
    r = wire().get("/api/fleet?com=false", headers=KEY)
    assert r.status_code == 200
    assert {x["name"] for x in r.json()} >= {"sk-tda4vm", "ai64-proto"}  # the colony rows stay
    assert "mender down" in r.headers.get("X-GS-Fleet-Errors", "")


# ── the second click ─────────────────────────────────────────────────────────
def test_second_click_409(wire, colony):
    c = wire()
    r1 = _add(c)
    assert r1.status_code == 202, r1.text
    run_id = r1.json()["run_id"]
    assert r1.json()["rig"] == "rig-new" and r1.json()["kind"] == "provision"
    r2 = _add(c)
    assert r2.status_code == 409
    assert r2.json()["run_id"] == run_id and r2.json()["detail"]
    assert len(colony.created) == 1                    # one run only
    # Deploy runtime on the same rig while the provision runs: the same rule
    r3 = c.post("/api/rigs/rig-new/deploy", json={"runtime_version": "0.3.0-trixie-arm64"}, headers=KEY)
    assert r3.status_code == 409 and r3.json()["run_id"] == run_id


def test_second_click_during_preflight_409(wire, colony):
    c = wire()
    colony.probe_gate = threading.Event()
    first = {}
    t = threading.Thread(target=lambda: first.setdefault("r", _add(c)))
    t.start()
    wait_for(lambda: colony.probes)                    # the first click is in its preflight
    r2 = _add(c)
    colony.probe_gate.set()
    t.join(10)
    assert r2.status_code == 409 and r2.json()["run_id"] is None
    assert first["r"].status_code == 202
    assert len(colony.created) == 1


def test_colony_409_is_passed_on(wire, colony):
    """colony-api refuses a second active run itself (defence in depth): the GS answers 409 + its run id."""
    colony.create_status, colony.create_conflict_id = 409, "f" * 32
    r = _add(wire())
    assert r.status_code == 409 and r.json()["run_id"] == "f" * 32


# ── preflight ────────────────────────────────────────────────────────────────
HOSTKEY = ("probe 10.0.0.50 failed: @@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
           "@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\n@@@@@@@@@@@@@@@@@@@@@@")


@pytest.mark.parametrize("status,body,reason", [
    (502, {"detail": "probe 10.0.0.50 failed: ssh: connect to host 10.0.0.50 port 22: Connection timed out"},
     "unreachable"),
    (502, {"detail": "probe 10.0.0.50 failed: ssh: connect to host 10.0.0.50 port 22: No route to host"},
     "unreachable"),
    (502, {"detail": "probe 10.0.0.50 failed: ssh: connect to host 10.0.0.50 port 22: Connection refused"},
     "unreachable"),
    (502, {"detail": "probe nope.local failed: ssh: Could not resolve hostname nope.local: Name or service not "
                     "known"}, "unreachable"),
    (502, {"detail": "probe 10.0.0.50: Command '['ssh']' timed out after 20 seconds"}, "unreachable"),
    (502, {"detail": "probe 10.0.0.50 failed: Warning: Permanently added '10.0.0.50' (ED25519) to the list of "
                     "known hosts.\r\nfoo@10.0.0.50: Permission denied (publickey,password)."}, "auth"),
    (502, {"detail": HOSTKEY}, "host-key-changed"),
    (502, {"detail": "probe 10.0.0.50 failed: Host key verification failed."}, "host-key-changed"),
    (200, {"hostname": "board", "sudo": "no"}, "no-sudo"),
    # regression (live T4, 2026-11-19): a login banner filled colony's 200-char error and cut "Permission denied";
    # the GS then said "unreachable". An unrecognised ssh failure is ssh-failed, never unreachable.
    (502, {"detail": "probe 10.0.0.50 failed: Debian GNU/Linux 13\n\nBeagleBoard.org Debian Trixie Base Image "
                     "2026-05-19\nSupport: https://bbb.io/debian\ndefault username is [debian]\n\nfoo@10.0.0.50: Pe"},
     "ssh-failed"),
    (502, {"detail": "probe 10.0.0.50 failed: Debian GNU/Linux 13\nSupport: https://bbb.io/debian\n\n"
                     "foo@10.0.0.50: Permission denied (publickey)."}, "auth"),
])
def test_preflight_errors(wire, colony, status, body, reason):
    colony.probe_result = (status, body)
    r = _add(wire(), user="foo")
    assert r.status_code == 422, r.text
    j = r.json()
    assert j["reason"] == reason and isinstance(j["detail"], str) and j["detail"]
    if reason == "auth":
        assert j["pubkey"] == GS_PUBKEY and "foo@10.0.0.50" in j["detail"]
    assert colony.probes == [("10.0.0.50", "foo")]
    assert colony.created == []                        # nothing started


@pytest.mark.parametrize("sudo", ["ok", "root", None])
def test_preflight_passes(wire, colony, sudo):
    """sudo ok / root, or an older colony-api that does not report sudo: the provision starts."""
    colony.probe_result = (200, {"hostname": "board", **({"sudo": sudo} if sudo else {})})
    r = _add(wire(), runtime_version="0.3.0-trixie-arm64")
    assert r.status_code == 202, r.text
    (cr,) = colony.created
    assert cr["kind"] == "provision" and cr["host"] == "10.0.0.50"
    assert cr["extra"] == {"role": "master", "mender_device_id": "rig-new", "ansible_user": "debian",
                           "runtime_version": "0.3.0-trixie-arm64"}


def test_add_device_without_version_takes_the_rigs_last_runtime(wire, colony, monkeypatch):
    """Regression (live T1 2026-11-19): Add device sent no runtime_version, colony found no OTA modules and the
    provision failed. Re-provision keeps the version the rig last ran; a new rig gets the newest plane release."""
    from gs_api.routers import rigs as rigs_mod
    colony.probe_result = (200, {"hostname": "board", "sudo": "ok"})
    old = {"id": "o1", "rig": "rig-new", "kind": "orchestrate", "created": 100.0, "extra": {"runtime_version": "0.2.9-trixie-arm64"},
           "statistics": {"status": {"success": 1, "failure": 0, "pending": 0, "noartifact": 0}}}
    newer_fail = {"id": "o2", "rig": "rig-new", "kind": "provision", "created": 200.0, "extra": {},
                  "statistics": {"status": {"success": 0, "failure": 1, "pending": 0, "noartifact": 0}}}
    colony.journal.update({"o1": old, "o2": newer_fail})
    r = _add(wire())
    assert r.status_code == 202, r.text
    assert colony.created[-1]["extra"]["runtime_version"] == "0.2.9-trixie-arm64"

    class Plane:
        def runtime_catalog(self):
            return [{"version": "0.3.0", "key": "0.3.0-trixie-arm64"}, {"version": "0.10.1", "key": "0.10.1-trixie-arm64"},
                    {"_error": "x"}]
    monkeypatch.setattr(rigs_mod.clients, "plane_client", lambda s: Plane())
    r = _add(wire(), name="rig-fresh")
    assert r.status_code == 202, r.text
    assert colony.created[-1]["extra"]["runtime_version"] == "0.10.1-trixie-arm64"


def test_runtime_version_resolves_to_the_plane_key():
    """Regression (live T7 2026-11-19): the UI sends a VERSION ("0.3.0"); colony needs the plane KEY
    ("0.3.0-trixie-arm64") or its download fails deep in the play. Unknown versions are refused up front."""
    from gs_api.routers import rigs as r

    class P:
        def __init__(self, rel):
            self.rel = rel

        def runtime_catalog(self):
            return self.rel
    one = [{"version": "0.3.0", "distro": "trixie-arm64", "key": "0.3.0-trixie-arm64"}]
    two = one + [{"version": "0.3.0", "distro": "arago-aarch64", "key": "0.3.0-arago-aarch64"}]
    import gs_api.clients as cl
    orig = cl.plane_client
    try:
        cl.plane_client = lambda s: P(one)
        assert r.resolve_runtime("0.3.0") == ("0.3.0-trixie-arm64", None)
        assert r.resolve_runtime("0.3.0-trixie-arm64") == ("0.3.0-trixie-arm64", None)
        key, why = r.resolve_runtime("9.9.9")
        assert key is None and "not in the runtime plane" in why
        cl.plane_client = lambda s: P(two)
        assert r.resolve_runtime("0.3.0", prefer="0.2.9-arago-aarch64") == ("0.3.0-arago-aarch64", None)
        key, why = r.resolve_runtime("0.3.0")
        assert key is None and "several distros" in why
    finally:
        cl.plane_client = orig


def test_deploy_sends_the_plane_key(wire, colony, mender):
    c = wire()
    colony.probe_result = (200, {"hostname": "board", "sudo": "ok"})
    _add(c, runtime_version="0.3.0")
    assert colony.created[-1]["extra"]["runtime_version"] == "0.3.0-trixie-arm64"
    r = _add(c, name="rig-x", runtime_version="7.7.7")
    assert r.status_code == 422 and "not in the runtime plane" in r.json()["detail"]


# ── auto-accept ──────────────────────────────────────────────────────────────
def _final(c, run_id):
    return wait_for(lambda: (lambda j: j if j["status"] != "running" else None)(
        c.get(f"/api/runs/{run_id}", headers=KEY).json()))


def _set(d, i=-1):
    return d["auth_sets"][i]["id"]


def test_auto_accept_identity_only():
    """Only the set of the rig's identity (exactly) AND the rig's key; never another pending set."""
    from gs_api.routers import rigs
    key = new_pubkey()
    m = FakeMender()
    other = m.add_pending("other-rig", pubkey=key)        # the right key under another identity
    longer = m.add_pending("ai64-new-2", pubkey=key)      # a name that merely CONTAINS the rig name
    mac_only = m.add_pending(None, mac="24:76:25:a1:e7:ed", pubkey=key)
    target = m.add_pending("ai64-new", pubkey=key)
    ok, dev, why = rigs.auto_accept(m, "ai64-new", key, timeout=0, interval=0)
    assert ok and dev == target["id"] and why is None
    assert m.accepted == [(target["id"], _set(target))]
    for d in (other, longer, mac_only):
        assert next(x for x in m.auth if x["id"] == d["id"])["status"] == "pending"

    m2 = FakeMender()
    m2.add_pending("other-rig", pubkey=key)
    m2.add_pending("ai64-new-2", pubkey=key)
    ok, dev, why = rigs.auto_accept(m2, "ai64-new", key, timeout=0, interval=0)
    assert (ok, dev) == (False, None) and "accept manually" in why
    assert m2.accepted == []


def test_auto_accept_requires_key_match():
    """The identity matches, the key differs (someone claiming the name at the gateway): not accepted."""
    from gs_api.routers import rigs
    m = FakeMender()
    impostor = m.add_pending("ai64-new", pubkey=new_pubkey())
    ok, dev, why = rigs.auto_accept(m, "ai64-new", new_pubkey(), timeout=0, interval=0)
    assert not ok and dev is None and m.accepted == []
    assert "ANOTHER key was NOT accepted" in why
    assert next(x for x in m.auth if x["id"] == impostor["id"])["status"] == "pending"
    # no key reported by the provision: no auto-accept at all, even for the only matching identity
    ok, dev, why = rigs.auto_accept(m, "ai64-new", None, timeout=0, interval=0)
    assert not ok and m.accepted == [] and "accept manually" in why
    # a garbage key line is no key
    ok, _, why = rigs.auto_accept(m, "ai64-new", "-----BEGIN PUBLIC KEY-----\nnot a key\n", timeout=0, interval=0)
    assert not ok and m.accepted == []


def test_no_second_set_takeover(wire, colony, mender):
    """An ACCEPTED device + a second pending set with the same identity and another key: never accepted,
    neither when the rig reports its (accepted) key nor when the provision reported no key."""
    from gs_api.routers import rigs
    rig_key, thief_key = new_pubkey(), new_pubkey()
    m = FakeMender()
    d = m.add_pending("ai64-new", pubkey=rig_key)
    m.accept_device(d["id"], _set(d, 0))
    m.accepted.clear()
    m.add_pending("ai64-new", pubkey=thief_key)          # the second set, same identity
    ok, dev, why = rigs.auto_accept(m, "ai64-new", rig_key, timeout=0, interval=0)
    assert ok and dev == d["id"]                          # already accepted with the rig's own key
    assert m.accepted == []                               # the thief's set stays pending
    assert [a["status"] for a in m.auth[0]["auth_sets"]] == ["accepted", "pending"]
    # through the API: a re-provision of the accepted rig while the thief's set is pending
    c = wire()
    acc = mender.add_pending("ai64-two", pubkey=rig_key)
    mender.accept_device(acc["id"], _set(acc, 0))
    mender.accepted.clear()
    mender.add_pending("ai64-two", pubkey=thief_key)
    run_id = _add(c, name="ai64-two").json()["run_id"]
    colony.finish(run_id, log=provision_log("ai64-two", mender_key=rig_key))
    run = _final(c, run_id)
    assert run["accepted"] is True and mender.accepted == []
    # and a provision whose rig key matches NOTHING: the device is not "already accepted" for it (the name is
    # enrolled with another key: test_no_auto_accept_when_name_enrolled_with_another_key)
    mender.accepted.clear()
    run_id = _add(c, name="ai64-two").json()["run_id"]
    colony.finish(run_id, log=provision_log("ai64-two", mender_key=new_pubkey()))
    run = _final(c, run_id)
    assert run["accepted"] is False and "already enrolled with another key" in run["note"]
    assert mender.accepted == []


def test_no_auto_accept_when_name_enrolled_with_another_key(wire, colony, mender):
    """Review 2026-11-19 (HIGH, key takeover): Add device <existing name> pointed at ANOTHER board the fleet key
    reaches: colony rewrites that board's identity to the name and reports ITS key, its pending set carries that
    key. The name is already enrolled (an accepted set) with a different key: nothing is accepted, the tags stay."""
    from gs_api.routers import rigs
    old_key, other_board = new_pubkey(), new_pubkey()
    m = FakeMender()
    d = m.add_pending("ai64-new", pubkey=old_key)
    m.accept_device(d["id"], _set(d, 0))
    m.accepted.clear()
    m.add_pending("ai64-new", pubkey=other_board)          # the other board, same name, ITS key (= the reported one)
    ok, dev, why = rigs.auto_accept(m, "ai64-new", other_board, timeout=5, interval=0.01)
    assert (ok, dev) == (False, None) and m.accepted == []
    assert why == rigs.ENROLLED_ELSEWHERE and "rotate the key manually (Mender UI)" in why
    # through the API: the enrolled device keeps its key AND its tags
    c = wire()
    acc = mender.add_pending("ai64-two", pubkey=old_key)
    mender.accept_device(acc["id"], _set(acc, 0))
    mender.set_tags(acc["id"], {"name": "ai64-two", "role": "master", "local_ip": "10.0.0.144",
                                "remote_ip": "100.64.0.5"})
    tags_before, writes_before = mender.get_tags(acc["id"]), list(mender.tag_writes)
    mender.accepted.clear()
    run_id = _add(c, name="ai64-two", address="10.0.0.99", role="zonal").json()["run_id"]
    mender.add_pending("ai64-two", pubkey=other_board)
    colony.finish(run_id, log=provision_log("ai64-two", vpn="100.64.0.66", mender_key=other_board),
                  vpn_ip="100.64.0.66")
    run = _final(c, run_id)
    assert run["accepted"] is False and "already enrolled with another key" in run["note"]
    assert mender.accepted == []
    assert [a["status"] for a in mender.find_by_identity("ai64-two")["auth_sets"]] == ["accepted", "pending"]
    assert mender.get_tags(acc["id"]) == tags_before and mender.tag_writes == writes_before


def test_accept_with_matching_key(wire, colony, mender):
    """The pending set carries the key the rig reported (re-wrapped PEM, CRLF, other whitespace): accepted,
    and the tags are written."""
    from gs_api.routers import rigs
    key = new_pubkey()
    m = FakeMender()
    wrapped = "\r\n".join("  " + ln + " " for ln in key.strip().splitlines()) + "\r\n\r\n"
    d = m.add_pending("ai64-new", pubkey=wrapped)
    ok, dev, _ = rigs.auto_accept(m, "ai64-new", key, timeout=0, interval=0)
    assert ok and m.accepted == [(d["id"], _set(d))]

    c = wire()
    r = _add(c, name="ai64-new", address="10.0.0.144")
    run_id = r.json()["run_id"]
    pend = mender.add_pending("ai64-new", pubkey=key)
    stranger = mender.add_pending("someone-else", pubkey=key)
    colony.finish(run_id, log=provision_log("ai64-new", vpn="100.64.0.77", mender_key=key), vpn_ip="100.64.0.77")
    run = _final(c, run_id)
    assert run["status"] == "success" and run["accepted"] is True
    assert mender.accepted == [(pend["id"], _set(pend))]
    assert next(x for x in mender.auth if x["id"] == stranger["id"])["status"] == "pending"
    tags = mender.get_tags(pend["id"])
    assert tags["name"] == "ai64-new" and tags["role"] == "master" and tags["rig_class"] == "debian"
    assert tags["local_ip"] == "10.0.0.144" and tags["remote_ip"] == "100.64.0.77"
    assert tags["base_authority"] == "colony"


def test_mender_pubkey_from_a_newer_colony_field(wire, colony, mender):
    """colony part C may carry the key as a record field: used without the log line."""
    key = new_pubkey()
    c = wire()
    run_id = _add(c, name="ai64-f").json()["run_id"]
    pend = mender.add_pending("ai64-f", pubkey=key)
    colony.finish(run_id, log=provision_log("ai64-f"), mender_pubkey=key)
    assert _final(c, run_id)["accepted"] is True and mender.accepted == [(pend["id"], _set(pend))]


def test_mender_pubkey_field_as_colony_sends_it(wire, colony, mender):
    """Regression (live T1 2026-11-19): colony's `mender_pubkey` field is base64 of the PEM (as in the log line);
    the GS read it as a PEM, found no key and did not accept. The provision log here has NO key line."""
    import base64
    key = new_pubkey()
    c = wire()
    run_id = _add(c, name="ai64-b").json()["run_id"]
    pend = mender.add_pending("ai64-b", pubkey=key)
    log = "\n".join(l for l in provision_log("ai64-b").splitlines() if "COLONY_MENDER_PUBKEY" not in l)
    colony.finish(run_id, log=log, mender_pubkey=base64.b64encode(key.encode()).decode())
    assert _final(c, run_id)["accepted"] is True and mender.accepted == [(pend["id"], _set(pend))]


def test_opkg_rig_with_mender_is_accepted_by_key(wire, colony, mender):
    """colony >= 4bca3ec installs the Arago Mender client on opkg rigs: the SK goes through the key-bound accept."""
    key = new_pubkey()
    c = wire()
    run_id = _add(c, name="sk-m", user="root").json()["run_id"]
    pend = mender.add_pending("sk-m", pubkey=key)
    colony.finish(run_id, log=provision_log("sk-m", cls="opkg", skips="os-packages (apt), etcd (apt package)"),
                  rig_class="opkg", skipped_by_design=["os-packages (apt)", "etcd (apt package)"], mender_pubkey=key)
    assert _final(c, run_id)["accepted"] is True and mender.accepted == [(pend["id"], _set(pend))]


def test_opkg_rig_is_not_accepted(wire, colony, mender):
    c = wire()
    run_id = _add(c, name="sk-new", user="root").json()["run_id"]
    mender.add_pending("sk-new")                       # even if a set with that identity shows up
    colony.finish(run_id, log=provision_log("sk-new", cls="opkg", skips="Mender client"), rig_class="opkg",
                  skipped_by_design=["Mender client"])
    run = wait_for(lambda: (lambda j: j if j["status"] != "running" else None)(
        c.get(f"/api/runs/{run_id}", headers=KEY).json()))
    assert run["status"] == "success" and run["accepted"] == "not-a-mender-rig"
    assert run["rig_class"] == "opkg" and run["skipped_by_design"] == ["Mender client"]
    assert mender.accepted == []


def test_no_pending_set_in_time_is_accepted_false(wire, colony, mender):
    c = wire()
    run_id = _add(c, name="quiet-rig").json()["run_id"]
    colony.finish(run_id, log=provision_log("quiet-rig", mender_key=new_pubkey()))
    run = wait_for(lambda: (lambda j: j if j["status"] != "running" else None)(
        c.get(f"/api/runs/{run_id}", headers=KEY).json()))
    assert run["status"] == "success" and run["accepted"] is False and "quiet-rig" in run["note"]


# ── runs: live view, failure, restart ────────────────────────────────────────
def test_run_live_progress_and_failure(wire, colony):
    c = wire()
    run_id = _add(c).json()["run_id"]
    rec = colony.journal[run_id]
    rec["progress"] = {"tasks_done": 3, "current_task": "Join the fleet tailnet", "failed_task": None,
                       "failed_msg": None}
    rec["log_tail"] = "TASK [Gathering Facts] ***\nok: [rig-new]\nTASK [Join the fleet tailnet] ***\n"
    j = c.get(f"/api/runs/{run_id}", headers=KEY).json()
    assert j["status"] == "running"
    assert j["step"]["index"] == 4 and j["step"]["name"] == "Join the fleet tailnet"
    assert j["step"]["total_estimate"] >= 4
    assert j["tasks"] == [{"name": "Gathering Facts", "result": "ok"}]
    colony.finish(run_id, ok=False, log=FAILED_LOG_FOR("rig-new"))
    j = wait_for(lambda: (lambda x: x if x["status"] == "failure" else None)(
        c.get(f"/api/runs/{run_id}", headers=KEY).json()))
    assert j["error"] == {"task": "Install the Mender client",
                          "message": "No package matching 'mender-client4' is available"}
    assert j["tasks"][-1] == {"name": "Install the Mender client", "result": "failed"}
    assert j["accepted"] is False


def FAILED_LOG_FOR(rig):
    from conftest import FAILED_LOG
    return FAILED_LOG.format(rig=rig)


def test_runs_survive_restart(wire, colony, mender):
    from gs_api.routers import rigs
    c1 = wire()
    run_id = _add(c1, name="ai64-proto", address="10.0.0.144").json()["run_id"]
    running = _add(c1, name="rig-b").json()["run_id"]
    colony.journal[running]["progress"] = {"tasks_done": 1, "current_task": "Set rig_class"}
    colony.finish(run_id, log=provision_log("ai64-proto", vpn=AI64_VPN), vpn_ip=AI64_VPN,
                  pki={"serial": "5f3a", "not_after": "2027-02-17T00:00:00Z"})
    colony.journal[run_id]["finished"] = time.time() - 3600   # long done: nothing left to resume

    rigs.reset_state()                                 # gs-api restarts: its memory is gone
    c2 = wire()                                        # a fresh app instance, the same colony-api
    j = c2.get(f"/api/runs/{run_id}", headers=KEY).json()
    assert j["status"] == "success" and j["rig"] == "ai64-proto" and j["kind"] == "provision"
    assert j["vpn_ip"] == AI64_VPN and j["pki"] == {"serial": "5f3a", "not_after": "2027-02-17T00:00:00Z"}
    assert j["rig_class"] == "debian" and j["skipped_by_design"] == []
    assert [t["name"] for t in j["tasks"]][:2] == ["Gathering Facts",
                                                   "Include rig classification (debian | opkg)"]
    assert j["accepted"] is True                       # read back from Mender (the AI-64 is accepted)
    assert j["error"] is None and j["started"] and j["finished"]

    j = c2.get(f"/api/runs/{running}", headers=KEY).json()
    assert j["status"] == "running" and j["step"]["name"] == "Set rig_class"

    lst = c2.get("/api/runs?rig=ai64-proto", headers=KEY).json()
    assert lst[0]["run_id"] == run_id                  # newest first
    assert all(x["rig"] == "ai64-proto" for x in lst)
    created = [x["created"] for x in lst]
    assert created == sorted(created, reverse=True)
    # the second click is still refused after the restart: the active run is in colony's journal
    r = _add(c2, name="rig-b")
    assert r.status_code == 409 and r.json()["run_id"] == running


def test_restart_resumes_the_accept(wire, colony, mender):
    """A provision that finished while the GS was down: the new process accepts the device."""
    from gs_api.routers import rigs
    c1 = wire()
    run_id = _add(c1, name="late-rig").json()["run_id"]
    rigs.reset_state()
    key = new_pubkey()
    pend = mender.add_pending("late-rig", pubkey=key)
    colony.finish(run_id, log=provision_log("late-rig", mender_key=key))
    c2 = wire()
    j = wait_for(lambda: (lambda x: x if x["status"] != "running" else None)(
        c2.get(f"/api/runs/{run_id}", headers=KEY).json()))
    assert j["accepted"] is True and mender.accepted == [(pend["id"], _set(pend))]


def test_deploy_runtime_uses_reachable_address(wire, colony, mender):
    c = wire()
    r = c.post("/api/rigs/ai64-proto/deploy", json={"runtime_version": "0.3.0-trixie-arm64"}, headers=KEY)
    assert r.status_code == 202, r.text
    (cr,) = colony.created
    assert cr["kind"] == "orchestrate" and cr["host"] == AI64_VPN
    assert cr["extra"]["runtime_version"] == "0.3.0-trixie-arm64" and cr["extra"]["ansible_user"] == "debian"
    # a colony-only rig (the SK): its provision's tailnet address
    colony.created.clear()
    r = c.post("/api/rigs/sk-tda4vm/deploy", json={"runtime_version": "0.3.0-trixie-arm64"}, headers=KEY)
    assert r.status_code == 202 and colony.created[0]["host"] == "100.64.0.20"
    assert colony.created[0]["extra"]["ansible_user"] == "root"
    r = c.post("/api/rigs/no-such-rig/deploy", json={"runtime_version": "0.3.0"}, headers=KEY)
    assert r.status_code == 404


def test_base_endpoint_still_sync(wire, colony, monkeypatch):
    """The CLI's synchronous POST /api/deployments/base keeps working."""
    orig = colony.create

    def create_and_finish(*a, **kw):
        rec = orig(*a, **kw)
        colony.finish(rec["id"])
        return rec
    monkeypatch.setattr(colony, "create", create_and_finish)
    r = wire().post("/api/deployments/base", json={"rig": "ai64-proto", "kind": "orchestrate",
                                                   "device_id": AI64_ID, "runtime_version": "0.3.0"},
                    headers=KEY)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True and r.json()["deployment"]["status"] == "finished"
    assert colony.created[0]["host"] == AI64_VPN


# ── the reachable address ────────────────────────────────────────────────────
def test_reachable_address_everywhere(wire, mender, com_calls):
    from gs_api import addressing
    from gs_api.routers import deployments
    c = wire()
    dev = mender.inv[AI64_ID]
    ipv4 = {a["name"]: a["value"] for a in dev["attributes"]}["ipv4_eth0"]
    assert ipv4[0].startswith("192.168.64.")          # the trap: the first inventory address is closed
    want = f"{AI64_VPN}:7700"

    assert c.get(f"/api/ucm/{AI64_ID}/progress", headers=KEY).json()["target"] == want
    assert c.get(f"/api/campaign/{AI64_ID}/status", headers=KEY).json()["target"] == want
    assert deployments._com_endpoint(dev) == want
    ecu = c.get("/api/deployments/some-dep/rollout", headers=KEY).json()["ecu"]
    assert [e["target"] for e in ecu] == [want]
    assert {t for _, t in com_calls} == {want}

    # remote_ip first, then local_ip, never an ipv4_* interface
    tags = lambda **t: {"id": "d", "attributes": [  # noqa: E731
        {"name": "ipv4_eth0", "value": ["192.168.64.2/24", "10.0.0.144/24"], "scope": "inventory"},
        *({"name": k, "value": v, "scope": "tags"} for k, v in t.items())]}
    assert addressing.reachable_ip(tags(remote_ip="100.1.2.3", local_ip="10.0.0.144")) == "100.1.2.3"
    assert addressing.reachable_ip(tags(local_ip="10.0.0.144")) == "10.0.0.144"
    assert addressing.reachable_ip(tags()) is None
    with pytest.raises(addressing.NoReachableAddress):
        addressing.com_endpoint(tags())

    # a device with only inventory addresses: an explicit error, not the first ipv4
    mender.inv["bare"] = tags()
    mender.inv["bare"]["id"] = "bare"
    r = c.get("/api/ucm/bare/progress", headers=KEY)
    assert r.status_code == 400 and "no reachable address" in r.json()["detail"]
    r = c.get("/api/campaign/bare/status", headers=KEY)
    assert r.status_code == 400
    assert deployments._com_endpoint(mender.inv["bare"]) is None


def test_no_endpoint_built_from_inventory_ipv4():
    """Source guard: the com-endpoint builders never read an ipv4_* inventory attribute again."""
    root = Path(__file__).resolve().parents[1] / "gs_api"
    for f in ("routers/ucm.py", "routers/campaign.py", "addressing.py", "routers/rigs.py"):
        code = "\n".join(ln for ln in (root / f).read_text().splitlines() if not ln.lstrip().startswith("#"))
        assert not re.search(r"""["']ipv4""", code), f"{f} reads an ipv4 inventory attribute"
    src = (root / "routers/deployments.py").read_text()
    body = src[src.index("def _com_endpoint"):src.index("# ── Distribution one-click")]
    assert "ipv4" not in body.split('"""')[2]


# ── validation ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize("field,value", [
    ("name", "AI64"), ("name", "-ai64"), ("name", "ai64_proto"), ("name", "ai64.proto"), ("name", "ai 64"),
    ("name", "a" * 64), ("name", ""), ("name", "ai64-proto\n"),
    ("address", "999.1.1.1"), ("address", "host_name"), ("address", "10.0.0.5:22"), ("address", ""),
    ("address", "-bad.local"), ("address", "10.0.0.5; reboot"),
    ("user", "Debian"), ("user", "1user"), ("user", "a" * 33), ("user", "deb ian"),
    ("role", "worker"), ("runtime_version", "0.3.0 && x"),
])
def test_name_validation(wire, colony, field, value):
    r = _add(wire(), **{field: value})
    assert r.status_code == 422, (field, value, r.text)
    assert r.json()["reason"] == "invalid" and field in r.json()["detail"]
    assert colony.probes == [] and colony.created == []


@pytest.mark.parametrize("body", [
    {"name": "a"}, {"name": "0rig"}, {"name": "a" * 63}, {"name": "ai64-proto"},
    {"address": "rig.local"}, {"address": "10.0.0.5"}, {"user": "root"}, {"user": "_svc-1"},
    {"role": "zonal"},
])
def test_name_validation_accepts(wire, colony, body):
    r = _add(wire(), **body)
    assert r.status_code == 202, r.text


def test_deploy_name_validation(wire, colony):
    c = wire()
    r = c.post("/api/rigs/BAD_NAME/deploy", json={"runtime_version": "0.3.0"}, headers=KEY)
    assert r.status_code == 422 and r.json()["reason"] == "invalid"
    r = c.post("/api/rigs/ai64-proto/deploy", json={"runtime_version": "../../x"}, headers=KEY)
    assert r.status_code == 422
    assert colony.created == []


def test_routes_need_the_key(wire):
    c = wire()
    assert c.get("/api/fleet").status_code == 401
    assert c.post("/api/rigs", json={}).status_code == 401


# ── review 2026-11-19: values that reach colony's ansible, colony error bodies, the VPN key ─────────────────────────
EVIL_ROLE = "master ansible_ssh_common_args=-oProxyCommand=touch/tmp/pwned"


def _tagged_device(mender, dev_id, **tags):
    mender.inv[dev_id] = {"id": dev_id, "attributes": [
        {"name": "device_id", "value": "rig-t", "scope": "identity"},
        *({"name": k, "value": v, "scope": "tags"} for k, v in tags.items())]}


@pytest.mark.parametrize("tags,what", [
    ({"remote_ip": "100.64.0.5", "role": EVIL_ROLE}, "role"),
    ({"remote_ip": "100.64.0.5", "role": "Master"}, "role"),
    ({"remote_ip": "100.64.0.5 -oProxyCommand=touch", "role": "master"}, "address"),
    ({"remote_ip": "10.0.0.5;reboot", "role": "master"}, "address"),
    ({"local_ip": "-oProxyCommand=x", "role": "master"}, "address"),
    ({"local_ip": "999.1.1.1", "role": "zonal"}, "address"),
])
def test_tag_values_validated_before_deploy(wire, colony, mender, tags, what):
    """Review 2026-11-19 (HIGH): Deploy runtime took host from the remote_ip / local_ip tags and role from the role
    tag unchecked; colony passed them to ansible as k=v vars: a crafted tag injected variables (code execution on
    the colony controller). Refused before colony is called."""
    _tagged_device(mender, "dev-t", **tags)
    r = wire().post("/api/rigs/rig-t/deploy", json={"runtime_version": "0.3.0-trixie-arm64"}, headers=KEY)
    assert r.status_code == 422, r.text
    j = r.json()
    assert j["reason"] == "invalid-tag" and what in j["detail"]
    assert "ProxyCommand" not in r.text
    assert colony.created == []
    # the good tags pass
    _tagged_device(mender, "dev-t", remote_ip="100.64.0.5", role="zonal")
    r = wire().post("/api/rigs/rig-t/deploy", json={"runtime_version": "0.3.0-trixie-arm64"}, headers=KEY)
    assert r.status_code == 202, r.text
    assert colony.created[-1]["host"] == "100.64.0.5" and colony.created[-1]["extra"]["role"] == "zonal"


def test_journal_ansible_user_validated_before_deploy(wire, colony, mender):
    sk = next(d for d in colony.journal.values() if d["rig"] == "sk-tda4vm" and d["kind"] == "provision")
    sk["extra"]["ansible_user"] = "root ansible_connection=local"
    r = wire().post("/api/rigs/sk-tda4vm/deploy", json={"runtime_version": "0.3.0-trixie-arm64"}, headers=KEY)
    assert r.status_code == 422 and r.json()["reason"] == "invalid-tag" and colony.created == []


@pytest.mark.parametrize("bad_key", ["0.3.0 x=1", "0.3.0;id", "../0.3.0", "0.3.0-trixie-arm64\n", "{{x}}"])
def test_plane_key_validated(wire, colony, mender, monkeypatch, bad_key):
    """Review 2026-11-19 (HIGH): the runtime key colony downloads came from the S3 plane index unchecked."""
    from gs_api.routers import rigs as rigs_mod

    class Plane:
        def runtime_catalog(self):
            return [{"version": "0.3.0", "distro": "trixie-arm64", "key": bad_key}]
    monkeypatch.setattr(rigs_mod.clients, "plane_client", lambda s: Plane())
    c = wire()
    r = _add(c, runtime_version="0.3.0")
    assert r.status_code == 502 and r.json()["reason"] == "bad-plane-key", r.text
    r = _add(c, name="rig-default")                       # the default version (the newest plane release)
    assert r.status_code == 502 and r.json()["reason"] == "bad-plane-key", r.text
    r = c.post("/api/rigs/ai64-proto/deploy", json={"runtime_version": "0.3.0"}, headers=KEY)
    assert r.status_code == 502 and r.json()["reason"] == "bad-plane-key", r.text
    assert colony.created == []


def _vpn_on(monkeypatch):
    from gs_api import vpn
    minted, revoked = [], []

    def mint(machine):
        minted.append(machine)
        return "tskey-auth-kSECRET0123456789-abcdef", f"kid{len(minted)}"
    monkeypatch.setattr(vpn, "enabled", lambda: True)
    monkeypatch.setattr(vpn, "mint_rig_key_with_id", mint)
    monkeypatch.setattr(vpn, "revoke_key", lambda kid: revoked.append(kid))
    return minted, revoked


def test_colony_error_body_never_relayed(wire, colony, monkeypatch, caplog):
    """Review 2026-11-19 (MEDIUM): an older colony-api answered the `secrets` field with a 422 whose body carried
    "input": {"vpn_authkey": "tskey-..."}; the GS relayed it in its 502. Never relayed, redacted in the log; the
    minted key is revoked (LOW 6a)."""
    import json as _json
    from gs_api.colony_client import ColonyError
    minted, revoked = _vpn_on(monkeypatch)
    body = {"detail": [{"type": "extra_forbidden", "loc": ["body", "secrets"], "msg": "Extra inputs are not permitted",
                        "input": {"vpn_authkey": "tskey-auth-kSECRET0123456789-abcdef"}}]}

    def refuse(*a, **kw):
        raise ColonyError("create", 422, _json.dumps(body).encode())
    monkeypatch.setattr(colony, "create", refuse)
    c = wire()
    with caplog.at_level("WARNING"):
        r = _add(c)
    assert r.status_code == 502, r.text
    assert "tskey" not in r.text and "vpn_authkey" not in r.text and "[422]" in r.json()["detail"]
    assert "tskey-auth" not in caplog.text and "422" in caplog.text           # logged, redacted
    assert revoked == ["kid1"]
    # the CLI path (/api/deployments/base) never relays it either
    r = c.post("/api/deployments/base", json={"rig": "rig-new", "kind": "provision", "ip": "10.0.0.50"},
               headers=KEY)
    assert r.status_code == 502 and "tskey" not in r.text and "vpn_authkey" not in r.text
    # a ColonyError never carries the key in its text or body, whoever formats it
    e = ColonyError("create", 422, _json.dumps(body).encode())
    assert "tskey-auth" not in str(e) and "tskey-auth" not in _json.dumps(e.body)


def test_minted_key_revoked_on_colony_409(wire, colony, monkeypatch):
    minted, revoked = _vpn_on(monkeypatch)
    colony.create_status, colony.create_conflict_id = 409, "f" * 32
    r = _add(wire())
    assert r.status_code == 409 and minted == ["rig-new"] and revoked == ["kid1"]
    colony.create_status = 200
    r = _add(wire(), name="rig-ok")
    assert r.status_code == 202 and revoked == ["kid1"]                        # a started run keeps its key


def test_mender_device_matches_identity_scope_only(wire, mender):
    """Review 2026-11-19 (LOW 6c): a tag / inventory attribute named device_id is not the identity."""
    from gs_api.routers import rigs
    mender.inv["spoof"] = {"id": "spoof", "attributes": [
        {"name": "device_id", "value": "rig-x", "scope": "inventory"},
        {"name": "remote_ip", "value": "100.64.9.9", "scope": "tags"}]}
    mender.inv["spoof2"] = {"id": "spoof2", "attributes": [
        {"name": "device_id", "value": "rig-x", "scope": "tags"}]}
    assert rigs._mender_device("rig-x") is None
    mender.inv["real"] = {"id": "real", "attributes": [{"name": "device_id", "value": "rig-x", "scope": "identity"}]}
    assert rigs._mender_device("rig-x")["id"] == "real"


# ── what a run may claim ─────────────────────────────────────────────────────
def test_a_board_that_was_only_added_has_no_runtime(wire, colony, mender):
    """A provision is told a runtime version only to know where the update modules come from."""
    c = wire()
    run_id = _add(c, name="ai64-new", runtime_version="0.3.0-trixie-arm64").json()["run_id"]
    assert colony.journal[run_id]["extra"]["runtime_version"] == "0.3.0-trixie-arm64"
    key = new_pubkey()
    mender.add_pending("ai64-new", pubkey=key)
    colony.finish(run_id, log=provision_log("ai64-new", vpn="100.64.0.77", mender_key=key), vpn_ip="100.64.0.77")
    wait_for(lambda: c.get(f"/api/runs/{run_id}", headers=KEY).json()["status"] == "success")
    row = next(r for r in c.get("/api/fleet?com=false", headers=KEY).json() if r["name"] == "ai64-new")
    assert row["mender_id"] and row["base_version"] is None, row


@pytest.mark.parametrize("answers, status", [
    (["down", "mtls", "mtls"], "success"),          # it takes a moment
    (["down"], "failure"),                          # never
    (["mtls", "down"], "failure"),                  # started, then died
    (["unknown"], "success"),                       # cannot be asked: said, and no verdict
])
def test_a_runtime_is_deployed_when_its_services_answer(wire, colony, mender, monkeypatch, answers, status):
    from gs_api import com_client
    c, left = wire(), list(answers)
    monkeypatch.setattr(com_client, "com_state", lambda *a, **k: {
        "state": left.pop(0) if len(left) > 1 else left[0], "detail": "as told"})
    run_id = c.post("/api/rigs/ai64-proto/deploy", json={"runtime_version": "0.3.0-trixie-arm64"},
                    headers=KEY).json()["run_id"]
    colony.finish(run_id)
    j = wait_for(lambda: (lambda v: v if v["status"] in ("success", "failure") else None)(
        c.get(f"/api/runs/{run_id}", headers=KEY).json()))
    assert j["status"] == status and j["services"]["state"] == answers[-1]
    if status == "failure":
        assert "do not answer" in j["error"]["message"] and j["error"]["task"]
    row = next(r for r in c.get("/api/fleet?com=false", headers=KEY).json() if r["name"] == "ai64-proto")
    assert row["last_run"]["status"] == status
