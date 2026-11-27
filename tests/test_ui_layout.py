"""Every page, on both form factors: renders without errors and fits the screen.
Phone-only: touch targets are big enough and inputs do not trigger iOS zoom-on-focus."""
import pytest
from playwright.sync_api import expect

from blenku import store

PAGES = ["/", "/quests/{shelf}", "/quests/{shelf}/update", "/quests/new", "/quests/{bike}", "/quests/{boiler}", "/now", "/tasks", "/tasks?view=ready", "/tasks?view=closed", "/tasks/bulk",
         "/time-blocks", "/time-blocks/{block}", "/tasks/{shelf}", "/tasks/{boiler}", "/tasks/{cut}"]


@pytest.fixture
def ids(seeded, conn, clock):
    block = store.create_block(conn, starts_at=clock(), ends_at=clock().replace(hour=11),
                               now=clock(), title="Saturday garage session")
    for k in ("boiler", "bike", "cut"):
        store.add_to_block(conn, block, seeded[k], now=clock())
    return {**seeded, "block": block}


@pytest.mark.parametrize("path", PAGES)
def test_page_fits_screen(any_page, ids, path):
    p = any_page
    p.goto(path.format(**ids))
    expect(p.locator("main")).to_be_visible()
    overflow = p.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 0, f"page scrolls sideways by {overflow}px"
    # nothing visible pokes out of the viewport horizontally
    wide = p.evaluate("""() => [...document.querySelectorAll('main *')]
        .filter(e => e.offsetParent && e.getBoundingClientRect().right > innerWidth + 1)
        .map(e => e.tagName + '.' + e.className).slice(0, 5)""")
    assert not wide, f"elements past the right edge: {wide}"
    # ...nor past the edge of the card they sit in
    spill = p.evaluate("""() => [...document.querySelectorAll('.card *')]
        .filter(e => e.offsetParent && !e.closest('summary'))
        .filter(e => e.getBoundingClientRect().right > e.closest('.card').getBoundingClientRect().right + 1)
        .map(e => e.tagName + ' ' + (e.textContent || '').trim().slice(0, 40)).slice(0, 5)""")
    assert not spill, f"elements spilling out of their card: {spill}"


@pytest.mark.parametrize("path", PAGES)
def test_phone_touch_targets_and_inputs(phone, ids, path):
    p = phone
    p.goto(path.format(**ids))
    small = p.evaluate("""() => [...document.querySelectorAll('button, select, input:not([type=hidden]), textarea, .nav a, .tabs a')]
        .filter(e => e.offsetParent)
        .map(e => [e.getAttribute('aria-label') || e.textContent.trim() || e.name, e.getBoundingClientRect()])
        .filter(([, r]) => r.height < 44 || r.width < 44)
        .map(([n, r]) => `${n} (${Math.round(r.width)}x${Math.round(r.height)})`)""")
    assert not small, f"touch targets under 44px: {small}"
    tiny_font = p.evaluate("""() => [...document.querySelectorAll('input:not([type=hidden]), select, textarea')]
        .filter(e => e.offsetParent && parseFloat(getComputedStyle(e).fontSize) < 16)
        .map(e => e.name)""")
    assert not tiny_font, f"inputs under 16px make iOS zoom in on focus: {tiny_font}"


def test_long_title_wraps_on_phone(phone, ids):
    p = phone
    p.goto("/tasks")
    row = p.locator(".row", has_text="pellet boiler")
    box = row.bounding_box()
    assert box["width"] <= p.viewport_size["width"]
    assert box["height"] > 60, "long title should wrap onto several lines"
    # status buttons stay full size next to it
    btn = row.get_by_role("button", name="Done “" + p.locator(".row .title", has_text="pellet").inner_text() + "”")
    assert btn.bounding_box()["width"] >= 44
