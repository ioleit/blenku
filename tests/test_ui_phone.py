"""Phone: small edits and status updates. iPhone 13 profile in WebKit, using taps."""
import re

from playwright.sync_api import expect

from blenku import store


def test_start_block_pick_tasks_and_work_through_them(phone, seeded):
    p = phone
    p.goto("/now")
    expect(p.get_by_role("heading", name="No time block running")).to_be_visible()
    p.get_by_role("button", name="2 hours").tap()

    block = p.get_by_role("region", name="Current time block")
    expect(block).to_contain_text("2h 00m left")
    expect(block).to_contain_text("Nothing picked yet")

    # pick from the dropdown, and with the + button in the Ready list
    block.get_by_label("Pick a task for this time block").select_option(label="Fix bike light")
    block.get_by_role("button", name="Add", exact=True).first.tap()
    p.get_by_role("button", name="Add “Flash new WLED firmware” to the time block").tap()
    expect(block.locator(".row .title")).to_have_text(["Fix bike light", "Flash new WLED firmware"])
    # tasks in the block no longer show up in Ready
    expect(p.get_by_role("region", name="Ready")).not_to_contain_text("Fix bike light")

    block.get_by_role("button", name="Start “Fix bike light”").tap()
    expect(block.get_by_role("button", name="Stop “Fix bike light”")).to_be_visible()
    block.get_by_role("button", name="Done “Fix bike light”").tap()
    row = block.locator(".row", has_text="Fix bike light")
    expect(row).to_have_class(re.compile("state-done"))
    # undo a mis-tap
    row.get_by_role("button", name="Reopen “Fix bike light”").tap()
    expect(row).to_have_class(re.compile("state-todo"))

    # add a brand-new task straight into the block
    block.get_by_label("New task for this block").fill("Oil the hinges")
    block.get_by_label("New task for this block").press("Enter")
    expect(block.locator(".row .title")).to_have_count(3)


def test_status_tap_keeps_place_on_long_list(phone, conn, clock):
    for i in range(40):
        store.create_task(conn, f"Task {i:02d}", now=clock())
    phone.goto("/tasks")
    phone.get_by_role("button", name="Done “Task 35”").tap()
    expect(phone).to_have_url(re.compile(r"#t36$"))
    row = phone.locator("#t36")
    expect(row).to_have_class(re.compile("state-done"))
    expect(row).to_be_in_viewport()


def test_edit_task_and_set_status(phone, seeded):
    p = phone
    p.goto("/now")
    p.get_by_role("navigation", name="Main").get_by_role("link", name="Tasks").tap()
    p.get_by_role("link", name="Fix bike light").tap()
    expect(p.get_by_role("heading", name="Fix bike light")).to_be_visible()

    p.get_by_label("Title").fill("Fix rear bike light")
    p.get_by_label("Notes").fill("needs a CR2032")
    p.get_by_role("button", name="Save").tap()
    expect(p.get_by_role("status")).to_have_text("Saved")
    expect(p.get_by_role("heading", name="Fix rear bike light")).to_be_visible()

    status = p.get_by_role("form", name="Status")
    status.get_by_role("button", name="doing").tap()
    expect(status.get_by_role("button", name="doing")).to_have_attribute("aria-pressed", "true")
    status.get_by_role("button", name="dropped").tap()
    expect(p.locator(".state-line .badge")).to_have_text("dropped")


def test_add_dependency_and_subtask(phone, seeded):
    p = phone
    p.goto(f"/tasks/{seeded['wled']}")
    p.get_by_label("Task this one waits on").select_option(label="Fix bike light")
    p.get_by_role("button", name="Wait on").tap()
    expect(p.locator(".state-line .badge")).to_have_text("blocked")
    p.get_by_role("button", name="Stop waiting on “Fix bike light”").tap()
    expect(p.locator(".state-line .badge")).to_have_text("todo")

    p.get_by_label("Add a subtask").fill("Download firmware")
    p.get_by_role("button", name="Add", exact=True).first.tap()
    expect(p.locator(".state-line .badge")).to_have_text("umbrella")
    expect(p.get_by_role("region", name="Subtasks")).to_contain_text("Download firmware")


def test_refusal_is_shown(phone, seeded):
    p = phone
    p.goto(f"/tasks/{seeded['wood']}")
    p.get_by_label("Task this one waits on").select_option(label="Cut boards (blocked)")
    p.get_by_role("button", name="Wait on").tap()
    expect(p.get_by_role("status")).to_contain_text("cycle")


def test_phone_shows_a_reduced_feature_set(phone, seeded, conn, clock):
    p = phone
    p.goto("/now")
    nav = p.get_by_role("navigation", name="Main")
    box = nav.bounding_box()
    vh = p.viewport_size["height"]
    assert box["y"] + box["height"] >= vh - 1, "nav should be pinned to the bottom on phones"
    expect(nav.get_by_role("link", name="Add many")).to_be_hidden()

    bid = store.create_block(conn, starts_at=clock(), ends_at=clock().replace(hour=11), now=clock())
    store.add_to_block(conn, bid, seeded["bike"], now=clock())
    store.add_to_block(conn, bid, seeded["wled"], now=clock())
    p.goto(f"/time-blocks/{bid}")
    expect(p.get_by_role("button", name="Move “Fix bike light” down")).to_be_hidden()
    expect(p.get_by_role("button", name="Take “Fix bike light” out of this block")).to_be_visible()

    # the bulk page still works when reached directly
    p.goto("/tasks/bulk")
    p.get_by_label("One task per line").fill("Order screws\n  M4x20")
    p.get_by_role("button", name="Add tasks").tap()
    expect(p.get_by_role("status")).to_have_text("Added 2 tasks")
