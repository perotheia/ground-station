"""What the pages say and how they are left, against the MOCK gs-api: a store that cannot be read is named and not
called empty; a release of Theia is no app; devices nobody accepts are put away; a target's own history; dialogs.

    cd web && npm run build && <venv with playwright>/bin/python tests/pages_spec.py

env as in provisioning_spec.py."""
import provisioning_spec as base
from provisioning_spec import BASE, check, shot
from playwright.sync_api import expect, sync_playwright


def run(_env):
    with sync_playwright() as p:
        kw = {"executable_path": base.CHROME} if base.Path(base.CHROME).exists() else {}
        page = p.chromium.launch(headless=True, **kw).new_context(viewport={"width": 1600, "height": 1000}).new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        def to(name, **mock):
            if mock:
                page.request.get(f"{BASE}__mock/set?" + "&".join(f"{k}={v}" for k, v in mock.items()))
            page.goto(BASE)
            page.locator(".nav-item", has_text=name).first.click()

        def body():
            return page.locator("main").inner_text()

        def sees(name, text, count=1):
            try:
                expect(page.get_by_text(text).first).to_be_visible(timeout=5000)
            except AssertionError:
                pass
            check(name, page.get_by_text(text).count() >= count, body()[:300])

        # a list that is empty, and one that cannot be read
        to("Distributions")
        sees("an empty store: no distributions", "no distributions")
        to("Distributions", down=1)
        sees("a store that refuses is named", "the store theia-distributions cannot be read: AccessDenied")
        check("and not called empty", "no distributions" not in body())
        page.get_by_text("Prepare Distribution").click()
        sees("also in the dialog that needs it", "the store theia-swp cannot be read")
        to("Releases")
        sees("Releases: the runtime store", "the store theia-runtime cannot be read")
        sees("Releases: the package store", "the store theia-swp cannot be read")
        check("Releases: nothing called empty", "no runtime" not in body() and "no apps published" not in body())
        shot(page, "store-refuses")
        to("Rollouts")
        sees("Rollouts: the store of the named ones", "the store theia-rollouts cannot be read")
        to("Deployment")
        sees("Deployment: the distributions", "the store theia-distributions cannot be read")
        to("Fleet")
        page.get_by_test_id("deploy-ai64-lab").click()
        sees("Deploy runtime: the runtime store", "the store theia-runtime cannot be read")
        page.request.get(BASE + "__mock/set?down=0")

        # a release of Theia
        to("Releases", release=1)
        expect(page.get_by_test_id("runtime-in-mender")).to_contain_text("theia-0.3.4-bookworm-arm64", timeout=5000)
        check("a release in Mender is listed under the runtime", True)
        to("Fleet")
        expect(page.get_by_test_id("row-ai64-lab")).to_contain_text("Runtime", timeout=5000)
        check("Fleet calls it Runtime, and an app not", "Runtime" not in page.get_by_test_id("row-car-a").inner_text())
        to("Deployment")
        row = page.locator("tr", has_text="ai64-lab")
        expect(row).to_contain_text("Runtime", timeout=5000)
        row.click()
        hist = page.locator(".pane", has_text="Action History")
        expect(hist).to_contain_text("theia-0.3.4-bookworm-arm64", timeout=5000)
        check("the target's own history: Runtime, not App", "Runtime" in hist.inner_text() and "App\n" not in hist.inner_text(),
              hist.inner_text()[:300])
        sees("the details say Runtime too", "Runtime (Mender)")
        shot(page, "release-is-runtime")
        page.locator("tr", has_text="sk-1").count()
        page.locator("tr", has_text="ai64-proto").first.click()
        expect(hist).to_contain_text("no actions yet", timeout=5000)
        check("another target's history has it not", "theia-0.3.4" not in hist.inner_text())
        to("Deployment", lists=1)
        page.locator("tr", has_text="ai64-lab").first.click()
        expect(page.get_by_test_id("history-missing")).to_contain_text("could not be read", timeout=5000)
        check("a list not read is said, not 'no actions yet'", "no actions yet" not in hist.inner_text())
        page.request.get(BASE + "__mock/set?lists=0")
        expect(hist).to_contain_text("theia-0.3.4-bookworm-arm64", timeout=9000)
        check("and asked again by itself", page.get_by_test_id("history-missing").count() == 0)

        # devices that wait
        to("Fleet", waiting=3)
        expect(page.get_by_test_id("show-pending")).to_have_text("4 pending", timeout=5000)
        check("Fleet opens without them", page.locator("tr[data-testid^=row-waits]").count() == 0)
        check("a board without Mender stays shown", page.get_by_test_id("row-sk-1").is_visible())
        page.get_by_test_id("show-pending").click()
        page.get_by_test_id("check-all").check()
        page.get_by_test_id("row-ai64-bench").locator("input").uncheck()
        page.get_by_test_id("put-away").click()
        expect(page.get_by_test_id("put-away-ask")).to_contain_text("Put away 3 waiting devices?")
        page.get_by_test_id("put-away-ask").get_by_text("No", exact=True).click()
        check("No: nothing is put away", page.locator("tr[data-testid^=row-waits]").count() == 3)
        page.get_by_test_id("put-away").click()
        shot(page, "put-away")
        page.get_by_test_id("put-away-ask").get_by_role("button", name="Put away").click()
        expect(page.locator("tr[data-testid^=row-waits]")).to_have_count(0, timeout=8000)
        check("the checked ones are gone, the other waits on", page.get_by_test_id("row-ai64-bench").is_visible())
        page.locator(".pane-head select").first.select_option("rejected")
        check("they are under 'rejected'", page.locator("tr[data-testid^=row-waits]").count() == 3)
        page.get_by_test_id("check-all").check()
        check("what does not wait cannot be put away", page.get_by_test_id("put-away").count() == 0)

        # dialogs
        to("Fleet")
        dlg, ask = page.get_by_test_id("add-device"), page.get_by_test_id("throw-away")
        page.get_by_test_id("add-device-btn").click()
        page.keyboard.press("Escape")
        check("Escape closes an untouched dialog", dlg.count() == 0)
        page.get_by_test_id("add-device-btn").click()
        page.mouse.click(20, 500)
        check("a click beside it too", dlg.count() == 0)
        page.get_by_test_id("add-device-btn").click()
        name = dlg.locator("input[name=name]")
        name.fill("board-x")
        page.mouse.click(20, 500)
        check("typed: a click beside it asks", ask.is_visible() and name.input_value() == "board-x")
        shot(page, "throw-away")
        ask.get_by_text("Stay").click()
        check("Stay keeps the words", ask.count() == 0 and name.input_value() == "board-x")
        page.keyboard.press("Escape")
        check("typed: Escape asks", ask.is_visible() and dlg.is_visible())
        page.keyboard.press("Escape")
        check("Escape again stays", ask.count() == 0 and name.input_value() == "board-x")
        b = name.bounding_box()
        page.mouse.move(b["x"] + 60, b["y"] + 8)
        page.mouse.down()
        page.mouse.move(20, 500)
        page.mouse.up()
        check("marking text to beyond the dialog is no click beside it", ask.count() == 0 and dlg.is_visible())
        page.keyboard.press("Escape")
        ask.get_by_text("Throw away").last.click()
        check("Throw away closes", dlg.count() == 0)
        page.get_by_test_id("row-ai64-lab").locator("td").nth(1).click()
        expect(page.get_by_test_id("overlay")).to_be_visible()
        page.keyboard.press("Escape")
        check("Escape closes the panel at the side", page.get_by_test_id("overlay").count() == 0)
        check("no page errors", not errors, errors[:3])


if __name__ == "__main__":
    base.run = run
    base.main()
