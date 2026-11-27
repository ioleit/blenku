"""Form handling without a browser: redirects, flashes, safety of `next`."""
from urllib.parse import unquote

from blenku import store
from blenku.store import Graph


def test_pages_render_empty(client):
    for url in ["/", "/tasks", "/tasks?view=closed", "/tasks/bulk", "/time-blocks"]:
        assert client.get(url).status_code == 200, url
    assert client.get("/tasks/1").status_code == 404
    assert client.get("/time-blocks/1").status_code == 404
    assert client.get("/tasks/abc").status_code == 404
    assert client.get("/nowhere").status_code == 404


def test_quick_add_redirects_back(client, conn):
    r = client.post("/tasks", data={"title": "Fix bike", "next": "/tasks?view=ready"})
    assert r.status_code == 303 and r.headers["location"] == "/tasks?view=ready"
    assert [t.title for t in Graph.load(conn).tasks.values()] == ["Fix bike"]


def test_refusals_are_flashed(client):
    r = client.post("/tasks", data={"title": "  ", "next": "/tasks?view=open#x"})
    loc = r.headers["location"]
    assert loc.startswith("/tasks?view=open&flash=") and loc.endswith("#x")
    assert "title is empty" in unquote(loc)
    page = client.get(loc.split("#")[0])
    assert "title is empty" in page.text


def test_next_cannot_leave_the_site(client):
    for evil in ["https://evil.example/", "//evil.example/", "/\\evil.example"]:
        r = client.post("/tasks", data={"title": "x", "next": evil})
        assert r.headers["location"] == "/tasks", evil


def test_block_preset_and_report(client, conn, clock):
    r = client.post("/time-blocks", data={"preset": "today"})
    bid = int(r.headers["location"].rsplit("/", 1)[1])
    blk = store.get_block(conn, bid)
    # clock is 10:00 Berlin; "rest of today" ends at local midnight (23:00 UTC)
    assert blk.ends_at == "2026-11-21T23:00:00Z"

    client.post(f"/time-blocks/{bid}/tasks", data={"title": "sweep"})
    tid = store.get_block(conn, bid).task_ids[0]
    clock.advance(minutes=20)
    client.post(f"/tasks/{tid}/status", data={"status": "done"})
    client.post(f"/time-blocks/{bid}/end", data={})
    page = client.get(f"/time-blocks/{bid}").text
    assert "1 task closed during it" in page


def test_custom_block_uses_local_time(client, conn):
    client.post("/time-blocks", data={"starts_at": "2026-11-22T09:00", "ends_at": "2026-11-22T11:30"})
    blk = store.list_blocks(conn)[0]
    assert (blk.starts_at, blk.ends_at) == ("2026-11-22T08:00:00Z", "2026-11-22T10:30:00Z")
    r = client.post("/time-blocks", data={"starts_at": "2026-11-22T09:00", "ends_at": "2026-11-22T08:00"})
    assert "flash=" in r.headers["location"]


def test_relation_forms(client, conn, clock):
    a = store.create_task(conn, "a", now=clock())
    b = store.create_task(conn, "b", now=clock())
    client.post(f"/tasks/{b}/relations", data={"role": "blocked", "other_id": str(a)})
    assert Graph.load(conn).get(b).blocked_by == [a]
    r = client.post(f"/tasks/{a}/relations", data={"role": "blocked", "other_id": str(b)})
    assert "cycle" in unquote(r.headers["location"])
    client.post(f"/tasks/{a}/relations", data={"role": "blocker", "other_id": str(b), "op": "remove"})
    assert Graph.load(conn).get(b).blocked_by == []
