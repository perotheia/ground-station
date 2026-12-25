"""A device that no longer asks the server, on every page that offers a device: headless Chromium against
the MOCK gs-api.

    cd web && npm run build
    <venv with playwright>/bin/python tests/silent_spec.py

"Accepted" says that a device's key was let in once, not that the device still runs. The mock gets an
accepted device that was switched off three days ago (`/__mock/set?silent=1`: ai64-off, beside ai64-proto
which asked today), and deployments are made older (`?older=N`). Walked: New Rollout says for each device
the day it last asked, marks the silent one and, when it is ticked, says above the button that the rollout
will wait for it -> a rollout just made says "in progress" and names nobody -> ten minutes on it names whom
it waits for and since when, not the one that asked -> "Stop waiting" ends it: final, the silent one
aborted, the other keeps its success -> for the silent device alone: "not begun" -> Phased rollout and the
Fleet's drawer say the same by the same rule. Each with its control. Exit code 0 = all passed.

env: CHROME (chromium binary), SHOTS_DIR (screenshots), MOCK_PORT.
"""
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright, expect

WEB = Path(__file__).resolve().parent.parent
PORT = int(os.environ.get("MOCK_PORT", "8193"))
BASE = f"http://127.0.0.1:{PORT}/"
SHOTS = Path(os.environ.get("SHOTS_DIR", tempfile.mkdtemp(prefix="gs-silent-")))
CHROME = os.environ.get("CHROME", max(map(str, (Path.home() / ".cache/ms-playwright").glob("chromium-*/chrome-linux64/chrome")), default="chromium"))
WAITING = "(v) => document.querySelector('[data-testid=rollout-outcome-text]')?.dataset.waiting === v"
OUTCOME = "(v) => document.querySelector('[data-testid=rollout-outcome]')?.dataset.outcome === v"

results = []
n = [0]


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f" — {detail}" if detail and not cond else ""), flush=True)


def shot(page, name):
    n[0] += 1
    f = SHOTS / f"{n[0]:02d}-{name}.png"
    page.screenshot(path=str(f), full_page=True)
    print("shot", f, flush=True)


def mock_set(query):
    urllib.request.urlopen(BASE + "__mock/set?" + query)


def nav(page, label):
    page.locator("aside nav div.nav-item", has_text=label).first.click()


def open_new(page):
    page.get_by_test_id("new-rollout-btn").click()
    dlg = page.get_by_test_id("app-rollout")
    expect(dlg.get_by_test_id("ro-dev-ai64-proto")).to_be_visible(timeout=10000)
    return dlg


def main():
    if not (WEB / "dist" / "index.html").exists():
        sys.exit("build first: npm run build")
    SHOTS.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, MOCK_ROLLOUT_SECONDS="6")
    mock = subprocess.Popen(["node", str(WEB / "mock" / "server.mjs"), "--port", str(PORT), "--dist", str(WEB / "dist")],
                            env=env)
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(BASE + "api/health", timeout=1)
                break
            except Exception:
                time.sleep(0.1)
        urllib.request.urlopen(urllib.request.Request(BASE + "__mock/reset", method="POST"))
        run()
    finally:
        mock.terminate()
        mock.wait(5)
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    sys.exit(1 if failed else 0)


def run():
    with sync_playwright() as p:
        kw = {"executable_path": CHROME} if Path(CHROME).exists() else {}
        br = p.chromium.launch(headless=True, **kw)
        page = br.new_context(viewport={"width": 1600, "height": 1100}).new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE)

        # ── 0. CONTROL: Mender has no time for any device: no row says anything about asking ──
        nav(page, "Rollouts")
        dlg = open_new(page)
        check("control: without a time from Mender no row says when it asked", dlg.get_by_test_id("last-asked").count() == 0)

        # ── 1. New Rollout: the day each device last asked ──
        mock_set("silent=1")
        page.reload()
        nav(page, "Rollouts")
        dlg = open_new(page)
        expect(dlg.get_by_test_id("ro-dev-ai64-off")).to_be_visible(timeout=10000)
        proto, off, lab = (dlg.get_by_test_id(f"ro-dev-{x}") for x in ("ai64-proto", "ai64-off", "ai64-lab"))
        pa, oa = proto.get_by_test_id("last-asked"), off.get_by_test_id("last-asked")
        check('a device that asked today: "asked today", no mark',
              pa.inner_text() == "asked today" and pa.get_attribute("data-silent") == "false"
              and "amber" not in pa.get_attribute("class"), pa.inner_text())
        check("a device switched off three days ago: marked silent, its day named",
              re.fullmatch(r"silent · last asked \d{1,2} \w{3}", oa.inner_text()) is not None
              and oa.get_attribute("data-silent") == "true", oa.inner_text())
        check("control: a device Mender has no time for gets no word", lab.get_by_test_id("last-asked").count() == 0)
        check("the com answer of now stands beside it",
              off.get_by_test_id("com-down").count() == 1 and proto.get_by_test_id("com-mtls").count() == 1)
        dlg.locator("select[name=artifact]").select_option("wc-0.1.0-trixie-arm64")
        proto.locator("input").check()
        check("control: a device that asks, ticked: no warning line", dlg.get_by_test_id("ro-silent-warning").count() == 0)
        off.locator("input").check()
        wtxt = dlg.get_by_test_id("ro-silent-warning").inner_text()
        check("a silent device, ticked: one line above the button names it",
              "ai64-off" in wtxt and "has not asked the server today" in wtxt and "ai64-proto" not in wtxt, wtxt)
        check("it stays tickable and the rollout can be made", dlg.get_by_test_id("ro-create").is_enabled())
        shot(page, "new-rollout-silent-device")

        # ── 2. the rollout: whom it waits for ──
        dlg.get_by_test_id("ro-create").click()
        detail = page.get_by_test_id("rollout-detail")
        expect(detail.get_by_test_id("ro-device-ai64-off")).to_be_visible(timeout=8000)
        otext = detail.get_by_test_id("rollout-outcome-text")
        check('control: a rollout just made says "in progress" and names nobody',
              otext.inner_text().strip() == "in progress" and otext.get_attribute("data-waiting") == "false", otext.inner_text())
        check("control: no button to end a wait that is not said", detail.get_by_test_id("rollout-end-wait").count() == 0)
        mock_set("older=600")                 # ten minutes later: ai64-proto has ended, ai64-off never asked
        page.wait_for_function(WAITING, arg="true", timeout=12000)
        t = otext.inner_text()
        check("ten minutes on: in progress, waiting for the silent one by name, since when",
              t.startswith("in progress: waiting for ai64-off")
              and "it has not asked the server since the rollout was made, 10 min ago" in t and "ai64-proto" not in t, t)
        check("the one that asked is not waited for: it has its result",
              detail.get_by_test_id("ro-device-ai64-proto").get_attribute("data-outcome") == "success")
        check("the line is a statement, not a fault: no red", "red" not in otext.get_attribute("class"))
        shot(page, "rollout-waiting-for")
        detail.get_by_test_id("rollout-end-wait").click()
        page.wait_for_function(OUTCOME, arg="aborted", timeout=12000)
        check("ended by a person: final, the silent one aborted, the other keeps its success",
              detail.get_by_test_id("ro-device-ai64-off").get_attribute("data-outcome") == "aborted"
              and detail.get_by_test_id("ro-device-ai64-proto").get_attribute("data-outcome") == "success"
              and detail.get_by_test_id("rollout-end-wait").count() == 0)
        shot(page, "rollout-wait-ended")

        # ── 3. for the silent device alone nothing has begun ──
        page.reload()
        nav(page, "Rollouts")
        dlg = open_new(page)
        dlg.locator("select[name=artifact]").select_option("wc-0.1.0-trixie-arm64")
        dlg.get_by_test_id("ro-dev-ai64-off").locator("input").check()
        dlg.get_by_test_id("ro-create").click()
        expect(page.get_by_test_id("rollout-detail").get_by_test_id("ro-device-ai64-off")).to_be_visible(timeout=8000)
        mock_set("older=7200")
        page.wait_for_function(WAITING, arg="true", timeout=12000)
        t = page.get_by_test_id("rollout-outcome-text").inner_text()
        check('for the silent device alone: "not begun", not "in progress"',
              t.startswith("not begun: waiting for ai64-off") and "2 h ago" in t, t)
        shot(page, "rollout-not-begun")

        # ── 3b. beside a device at work: to end the rollout would take that one back too ──
        at_work = [True]

        def one_at_work(route):               # the mock's devices end within seconds, however old the rollout is
            r = route.fetch()
            o = r.json()
            o["devices"].append({**o["devices"][0], "id": "at-work", "name": "ai64-busy", "own_name": "ai64-busy",
                                 "status": "installing" if at_work[0] else "success",
                                 "outcome": "in_progress" if at_work[0] else "success"})
            route.fulfill(response=r, json=o)
        page.route("**/api/deployments/*/outcome", one_at_work)
        detail = page.get_by_test_id("rollout-detail")
        expect(detail.get_by_test_id("ro-device-ai64-busy")).to_be_visible(timeout=12000)
        check("another device still installs: whom it waits for is said, with no button to stop waiting",
              "waiting for ai64-off" in detail.get_by_test_id("rollout-outcome-text").inner_text()
              and detail.get_by_test_id("rollout-end-wait").count() == 0)
        shot(page, "rollout-waiting-beside-one-at-work")
        at_work[0] = False
        expect(detail.get_by_test_id("ro-device-ai64-busy")).to_have_attribute("data-status", "success", timeout=12000)
        check("control: that one has ended: the button is there", detail.get_by_test_id("rollout-end-wait").count() == 1)
        page.unroute("**/api/deployments/*/outcome")

        # ── 4. the same rule in the phased dialog and in the fleet's drawer ──
        page.reload()
        nav(page, "Rollouts")
        page.get_by_text("Phased rollout", exact=True).first.click()
        check("control: phased, no group chosen: no line", page.get_by_test_id("phased-silent-warning").count() == 0)
        page.locator("select").filter(has=page.locator("option[value=lab]")).first.select_option("lab")
        expect(page.get_by_test_id("phased-silent-warning")).to_be_visible(timeout=8000)
        t = page.get_by_test_id("phased-silent-warning").inner_text()
        check("phased: the group's silent device is named with its day",
              "1 of 2 devices of this group has not" in t and "ai64-off" in t and "last asked" in t, t)
        shot(page, "phased-silent-device")
        page.reload()                         # the dialog asks before it closes with something chosen
        nav(page, "Fleet")
        page.get_by_text("ai64-off").first.click()
        expect(page.get_by_test_id("last-asked").first).to_be_visible(timeout=8000)
        check("fleet: the device's drawer says the same",
              page.get_by_test_id("last-asked").first.inner_text().startswith("silent · last asked"))
        shot(page, "fleet-drawer-silent")

        check("no page error", not errors, errors)
        br.close()


if __name__ == "__main__":
    main()
