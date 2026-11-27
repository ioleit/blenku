"""Laptop: entering many tasks, planning time blocks, reordering. Chromium at 1280x800."""
import re

from playwright.sync_api import expect

from blenku import store


def test_bulk_entry_builds_a_tree(desktop, seeded):
    p = desktop
    p.goto("/now")
    p.get_by_role("navigation", name="Main").get_by_role("link", name="Add many").click()
    p.get_by_label("One task per line").fill(
        "Rewire the workbench\n"
        "    - [ ] Buy cable\n"
        "    - Mount sockets\n"
        "        1. Mark positions\n"
        "Clean the 3D printer bed\n"
    )
    p.get_by_label("Put top-level lines under").select_option(label="Build garage shelf")
    p.get_by_role("button", name="Add tasks").click()
    expect(p.get_by_role("status")).to_have_text("Added 5 tasks")

    def depth(title):
        return int(p.locator(".row", has_text=title).first.get_attribute("style").split(":")[1])

    assert depth("Build garage shelf") == 0
    assert depth("Rewire the workbench") == 1
    assert depth("Buy cable") == 2
    assert depth("Mark positions") == 3
    assert depth("Clean the 3D printer bed") == 1
    indent = lambda t: p.locator(".row", has_text=t).first.bounding_box()["x"] + \
        float(p.locator(".row", has_text=t).first.evaluate("e => parseFloat(getComputedStyle(e).paddingLeft)"))
    assert indent("Mark positions") > indent("Buy cable") > indent("Rewire the workbench")


def test_add_many_subtasks_from_task_page(desktop, seeded):
    p = desktop
    p.goto(f"/tasks/{seeded['bike']}")
    p.get_by_role("link", name="Add many subtasks").click()
    expect(p.get_by_label("Put top-level lines under")).to_have_value(str(seeded["bike"]))
    p.get_by_label("One task per line").fill("Buy battery\nTest")
    p.get_by_role("button", name="Add tasks").click()
    p.goto(f"/tasks/{seeded['bike']}")
    expect(p.get_by_role("region", name="Subtasks").locator(".row .title")).to_have_text(["Buy battery", "Test"])


def test_plan_reorder_and_end_a_block(desktop, seeded, clock):
    p = desktop
    p.goto("/time-blocks")
    form = p.get_by_role("region", name="Plan a time block")
    form.get_by_label("Name (optional)").fill("Saturday garage")
    form.get_by_label("Starts").fill("2026-11-21T09:30")
    form.get_by_label("Ends").fill("2026-11-21T13:00")
    form.get_by_role("button", name="Create time block").click()
    expect(p.get_by_role("heading", level=1)).to_have_text("Saturday garage · today 09:30–13:00")
    expect(p.locator(".state-line")).to_contain_text("running")

    picker = p.get_by_label("Pick a task for this time block")
    for title in ["Buy wood", "Fix bike light", "Flash new WLED firmware"]:
        picker.select_option(label=title)
        p.get_by_role("button", name="Add", exact=True).first.click()
    titles = p.get_by_role("region", name="Tasks in this time block").locator(".row .title")
    expect(titles).to_have_text(["Buy wood", "Fix bike light", "Flash new WLED firmware"])
    expect(p.get_by_role("button", name="Move “Buy wood” up")).to_be_disabled()

    p.get_by_role("button", name="Move “Flash new WLED firmware” up").click()
    expect(titles).to_have_text(["Buy wood", "Flash new WLED firmware", "Fix bike light"])
    p.get_by_role("button", name="Move “Buy wood” down").click()
    expect(titles).to_have_text(["Flash new WLED firmware", "Buy wood", "Fix bike light"])
    p.get_by_role("button", name="Take “Fix bike light” out of this block").click()
    expect(titles).to_have_text(["Flash new WLED firmware", "Buy wood"])

    clock.advance(minutes=45)
    p.get_by_role("button", name="Done “Buy wood”").click()
    p.get_by_role("button", name="End now").click()
    expect(p.locator(".state-line")).to_contain_text("1 task closed during it")
    expect(p.locator(".row", has_text="Buy wood")).to_contain_text("done here")

    # ended blocks drop out of Now but stay in the history
    p.get_by_role("navigation", name="Main").get_by_role("link", name="Now").click()
    expect(p.get_by_role("heading", name="No time block running")).to_be_visible()
    p.get_by_role("navigation", name="Main").get_by_role("link", name="Time blocks").click()
    expect(p.get_by_role("region", name="Past time blocks")).to_contain_text("Saturday garage")
    expect(p.get_by_role("region", name="Past time blocks")).to_contain_text("1 closed during it")

    # finishing Buy wood unblocked Cut boards
    p.goto("/tasks?view=ready")
    expect(p.locator(".tasks")).to_contain_text("Cut boards")


def test_views_and_search(desktop, seeded):
    p = desktop
    p.goto("/tasks")
    tabs = p.get_by_role("navigation", name="Task views")
    tabs.get_by_role("link", name="Blocked").click()
    expect(p.locator(".row .title")).to_have_text(["Cut boards"])
    tabs.get_by_role("link", name="Closed").click()
    expect(p.locator(".row .title")).to_have_text(["Sweep the workshop"])
    tabs.get_by_role("link", name="Open").click()
    p.get_by_label("Search tasks").fill("boards")
    p.get_by_label("Search tasks").press("Enter")
    # the match is shown under its (dimmed) umbrella task
    expect(p.locator(".row .title")).to_have_text(["Build garage shelf", "Cut boards"])
    expect(p.locator(".row", has_text="Build garage shelf")).to_have_class(re.compile("dim"))


def test_wide_layout(desktop, seeded, conn, clock):
    p = desktop
    store.create_block(conn, starts_at=clock(), ends_at=clock().replace(hour=12), now=clock())
    p.goto("/now")
    nav = p.get_by_role("navigation", name="Main")
    assert nav.bounding_box()["y"] == 0, "nav is at the top on wide screens"
    expect(nav.get_by_role("link", name="Add many")).to_be_visible()
    block = p.get_by_role("region", name="Current time block").bounding_box()
    ready = p.get_by_role("region", name="Ready").bounding_box()
    assert ready["x"] > block["x"] + block["width"] - 1, "two columns: block left, Ready right"


def test_delete_task(desktop, seeded):
    p = desktop
    p.goto(f"/tasks/{seeded['wled']}")
    p.get_by_text("History and more").click()
    p.get_by_role("button", name="Delete task").click()
    expect(p.get_by_role("status")).to_contain_text("Deleted “Flash new WLED firmware”")
    expect(p.locator(".tasks")).not_to_contain_text("Flash new WLED firmware")
