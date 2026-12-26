"""Regression test of vehicles in the GS web UI: several boards, one update that all of them keep or none.
Headless Chromium against the MOCK gs-api.

    cd web && npm run build
    <venv with playwright>/bin/python tests/vehicles_spec.py

Exit code 0 = all passed. env: CHROME, SHOTS_DIR, MOCK_PORT, MOCK_ROLLOUT_SECONDS.
"""
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

os.environ.setdefault("MOCK_PORT", "18097")
os.environ.setdefault("MOCK_ROLLOUT_SECONDS", "8")
os.environ.setdefault("SHOTS_DIR", str(Path(tempfile.gettempdir()) / "gs-shots-vehicles"))

from playwright.sync_api import expect, sync_playwright  # noqa: E402

import rollout_spec as r  # noqa: E402

check, nav, shot = r.check, r.nav, r.shot


def update(page, name, artifact):
    page.get_by_test_id("update-btn-4801").click()
    d = page.get_by_test_id("vehicle-update")
    expect(d.locator(f"select[name=artifact-master-0] option[value='{artifact}']")).to_be_attached(timeout=5000)
    check("no name, no start", d.get_by_test_id("update-start").is_disabled())
    d.locator("input[name=update-name]").fill(name)
    d.locator("select[name=artifact-master-0]").select_option(artifact)
    check("the first choice is taken for every board", d.locator("select[name=artifact-zonal-1]").input_value() == artifact)
    return d


def station(name, address, user="debian", role="master", run="a-stations-run", **place):
    """What tools/station.py sends: POST /api/rigs with the run it signed (the mock does not check the signature)."""
    import json
    import urllib.error
    body = {"name": name, "address": address, "user": user, "role": role, "run": run, **place}
    req = urllib.request.Request(r.BASE + "api/rigs", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as res:
            return res.status, json.loads(res.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def mock(what):
    urllib.request.urlopen(r.BASE + "__mock/" + what)


def wait(page, state, seconds=20):
    page.wait_for_selector(f"[data-testid=update-4801][data-state={state}]", timeout=seconds * 1000)
    return page.get_by_test_id("vehicle-4801").inner_text()


def run():
    with sync_playwright() as p:
        kw = {"executable_path": r.CHROME} if Path(r.CHROME).exists() else {}
        br = p.chromium.launch(headless=True, **kw)
        page = br.new_page(viewport={"width": 1600, "height": 1000})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(r.BASE)

        nav(page, "Fleet")
        expect(page.get_by_test_id("vehicle-of-car-b")).to_be_visible(timeout=10000)
        check("the fleet says which boards are one vehicle", "vehicle 4801 · zonal-1" in page.get_by_test_id("vehicle-of-car-b").inner_text())
        page.get_by_test_id("add-device-btn").click()
        m = page.get_by_test_id("add-device")
        m.locator("input[name=name]").fill("car-c")
        m.locator("input[name=address]").fill("192.0.2.153")
        m.locator("input[name=several]").check()
        check("a board of a vehicle needs the vehicle's number", "vehicle: a number" in m.get_by_test_id("station-command-why").inner_text())
        m.locator("input[name=vehicle]").fill("4801")
        m.locator("input[name=number]").fill("1")
        cmd = m.get_by_test_id("station-command").input_value(timeout=5000)
        check("the station's command places the board", cmd.endswith("--vehicle 4801 --number 1 --link eth0") and "--role" not in cmd, cmd)
        shot(page, "add-board")
        m.get_by_role("button", name="Close").click()
        status, body = station("car-c", "192.0.2.153", role="zonal", tipc_netid=4801, machine_instance=1, tipc_bearer="eth0")
        check("a number is there once: refused, and by whom", status == 422 and "car-b" in body.get("detail", ""), body)
        status, body = station("car-c", "192.0.2.153", role="zonal", tipc_netid=4801, machine_instance=2, tipc_bearer="eth0")
        check("the station's run for the third board is taken", status == 202, body)
        page.reload()
        expect(page.get_by_test_id("run-drawer").locator("h3")).to_contain_text("car-c", timeout=10000)
        check("the page finds the station's run", True)
        page.get_by_test_id("run-drawer").get_by_role("button", name="Close").click()
        nav(page, "Fleet")
        expect(page.get_by_test_id("vehicle-of-car-c")).to_have_text("vehicle 4801 · zonal-2", timeout=10000)
        check("the third board is one of the vehicle", True)
        urllib.request.urlopen(urllib.request.Request(r.BASE + "__mock/reset", method="POST"))
        page.goto(r.BASE)

        nav(page, "Vehicles")
        expect(page.get_by_test_id("board-zonal-1")).to_be_visible(timeout=10000)
        wait(page, "none")
        d = update(page, "spring", "car-1.1.0-trixie-arm64")
        shot(page, "update-dialog")
        d.get_by_test_id("update-start").click()
        text = wait(page, "open", 8)
        check("under way: no go offered yet, only back", page.get_by_test_id("say-go").count() == 0 and page.get_by_test_id("say-back").count() == 1)
        check("no second update meanwhile", page.get_by_test_id("update-btn-4801").is_disabled())
        text = wait(page, "held")
        check("held by all: a person is asked, with the time left", "waits for the word" in text and "left" in text, text)
        shot(page, "held")
        mock("zonal?off=1")
        text = wait(page, "open", 12)
        check("a board fell silent: named, and no go", "zonal-1 has not been heard of" in page.get_by_test_id("update-silent").inner_text()
              and "not heard of for 42 s" in text and page.get_by_test_id("say-go").count() == 0, text)
        shot(page, "silent")
        mock("zonal?off=0")
        wait(page, "held", 12)
        page.get_by_test_id("say-go").click()
        text = wait(page, "done")
        check("done: each board says good", page.get_by_test_id("board-zonal-1").get_by_test_id("board-word").inner_text() == "good", text)
        shot(page, "done")

        update(page, "summer", "car-1.2.0-trixie-arm64").get_by_test_id("update-start").click()
        text = wait(page, "back")
        check("one fails: all back, and why", "zonal-1: car_app does not stay up" in page.get_by_test_id("update-reason").inner_text(), text)
        shot(page, "back")

        update(page, "autumn", "car-1.0.0-trixie-arm64").get_by_test_id("update-start").click()
        wait(page, "open", 8)
        page.get_by_test_id("say-back").click()
        wait(page, "back")
        check("a person takes it back", "a person" in page.get_by_test_id("update-reason").inner_text())

        d = update(page, "winter", "car-1.0.0-trixie-arm64")
        d.get_by_test_id("update-start").click()
        wait(page, "held")
        mock("zonal?off=0&cut=1")
        page.get_by_test_id("say-go").click()
        text = wait(page, "broken")
        on, back = page.get_by_test_id("repair-on"), page.get_by_test_id("repair-back")
        check("broken: both ways out are offered, by name", on.inner_text() == "Bring zonal-1 to car-1.0.0-trixie-arm64…"
              and back.inner_text() == "Take master-0 to car-1.1.0-trixie-arm64 again…", (on.inner_text(), back.inner_text()))
        shot(page, "broken")
        back.click()
        d = page.get_by_test_id("vehicle-update")
        expect(d.locator("select[name=artifact-zonal-1] option[value='car-1.1.0-trixie-arm64']")).to_be_attached(timeout=5000)
        check("the way back is chosen for both", [d.locator(f"select[name=artifact-{b}]").input_value() for b in ("master-0", "zonal-1")]
              == ["car-1.1.0-trixie-arm64"] * 2)
        d.get_by_role("button", name="Close").click()
        on.click()
        check("one line why it cannot start yet", "a name" in d.get_by_test_id("update-why").inner_text())
        d.locator("input[name=update-name]").fill("mend")
        check("only the board that changes is counted", d.get_by_test_id("update-start").inner_text() == "Update 1 board")
        shot(page, "mend")
        d.get_by_test_id("update-start").click()
        wait(page, "open", 8)
        check("the other is good at once", page.get_by_test_id("board-master-0").get_by_test_id("board-word").inner_text().startswith("good"))
        wait(page, "held")
        page.get_by_test_id("say-go").click()
        wait(page, "done")
        check("no page errors", not errors, errors[:3])
        br.close()


if __name__ == "__main__":
    r.run = run
    r.main()
