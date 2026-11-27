"""Quests: arc, tracking, updates, the quest log, journal and completion, and their pages."""
import pytest

from blenku import quests, store
from blenku.store import StoreError


def test_arc_defaults_to_side_and_can_change(conn, clock):
    tid = store.create_task(conn, "Find a job", now=clock(), arc="story")
    assert store.Graph.load(conn).get(tid).arc == "story"
    store.update_task(conn, tid, now=clock(), arc="side")
    assert store.Graph.load(conn).get(tid).arc == "side"
    other = store.create_task(conn, "x", now=clock())
    assert store.Graph.load(conn).get(other).arc == "side"
    with pytest.raises(StoreError):
        store.update_task(conn, tid, now=clock(), arc="epic")


def test_one_tracked_quest_and_closing_untracks(conn, clock):
    a = store.create_task(conn, "A", now=clock())
    b = store.create_task(conn, "B", now=clock())
    store.track(conn, a, now=clock())
    store.track(conn, b, now=clock())
    g = store.Graph.load(conn)
    assert g.get(a).tracked_at is None and g.get(b).tracked_at is not None
    store.update_task(conn, b, now=clock(), status="done")
    assert store.Graph.load(conn).get(b).tracked_at is None
    with pytest.raises(StoreError):
        store.track(conn, b, now=clock())


def test_updates_newest_first_and_latest_per_task(conn, clock):
    tid = store.create_task(conn, "Repair the sink", now=clock())
    store.add_update(conn, tid, "Two quotes", now=clock(), move="note")
    clock.advance(hours=1)
    uid = store.add_update(conn, tid, "Call back the plumber", now=clock(), move="call")
    assert [u.text for u in store.list_updates(conn, tid)] == ["Call back the plumber", "Two quotes"]
    assert store.latest_updates(conn)[tid].move == "call"
    store.delete_update(conn, tid, uid)
    assert store.latest_updates(conn)[tid].move == "note"
    with pytest.raises(StoreError):
        store.add_update(conn, tid, "  ", now=clock())
    with pytest.raises(StoreError):
        store.add_update(conn, tid, "x", now=clock(), move="dance")


def test_icon_and_line_follow_lock_then_update_then_objective(conn, clock):
    now = clock()
    sink = store.create_task(conn, "Repair the sink", now=now)
    store.bulk_add(conn, "Find a plumber\nPay", now=now, parent_id=sink)
    photos = store.create_task(conn, "Get photos", now=now)
    passport = store.create_task(conn, "Renew passport", now=now)
    store.add_blocker(conn, photos, passport, now=now)

    log = quests.quest_log(conn, now, store.ts(now))
    by_title = {q.task.title: q for q in log.side}
    assert (by_title["Repair the sink"].icon, by_title["Repair the sink"].line) == \
        ("quest", "Objective 1 of 2 · Find a plumber")
    assert by_title["Renew passport"].icon == "lock"
    assert by_title["Renew passport"].line == "Locked · needs “Get photos”"
    assert by_title["Get photos"].line == "Unlocks “Renew passport”"
    assert log.side[-1].task.title == "Renew passport", "locked quests sort last"
    assert "Find a plumber" not in by_title, "objectives are not quests of their own"

    store.add_update(conn, sink, "Call back", now=now, move="call")
    q = {q.task.id: q for q in quests.quest_log(conn, now, store.ts(now)).side}[sink]
    assert (q.icon, q.line) == ("call", "Call back")


def test_newly_unlocked_for_a_day(conn, clock):
    a = store.create_task(conn, "A", now=clock())
    b = store.create_task(conn, "B", now=clock())
    store.add_blocker(conn, a, b, now=clock())
    store.update_task(conn, a, now=clock(), status="done")
    q = lambda: {q.task.id: q for q in quests.quest_log(conn, clock(), store.ts(clock())).side}[b]  # noqa: E731
    assert q().new
    clock.advance(hours=25)
    assert not q().new


def test_closed_quests_stay_briefly_then_move_to_completed(conn, clock):
    a = store.create_task(conn, "A", now=clock())
    store.update_task(conn, a, now=clock(), status="done")
    log = quests.quest_log(conn, clock(), store.ts(clock()))
    assert [q.task.id for q in log.side] == [a] and log.completed == []
    clock.advance(hours=3)
    log = quests.quest_log(conn, clock(), store.ts(clock()))
    assert log.side == [] and [q.task.id for q in log.completed] == [a]
    assert log.player.done == 1 and log.player.this_week == 1 and log.player.level == 1


def test_journal_mixes_updates_and_milestones(conn, clock):
    now = clock()
    sink = store.create_task(conn, "Repair the sink", now=now)
    [plumber] = store.bulk_add(conn, "Find a plumber", now=now, parent_id=sink)
    clock.advance(minutes=1)
    store.update_task(conn, plumber, now=clock(), status="done")
    clock.advance(minutes=1)
    store.add_update(conn, sink, "Call back", now=clock(), move="call")
    g = store.Graph.load(conn)
    entries = quests.journal(conn, g, g.get(sink))
    assert [(e.label, e.text) for e in entries] == [
        ("Call", "Call back"), ("Objective done", "Find a plumber"), ("Quest started", "")]


# ------------------------------------------------------------------- pages


def test_quest_flow_through_pages(client, conn, clock):
    r = client.post("/quests", data={"title": "Repair the sink", "arc": "side",
                                      "objectives": "Find a plumber\nPay", "track": "1"})
    assert r.status_code == 303
    url = r.headers["location"]
    tid = int(url.rsplit("/", 1)[1])
    page = client.get(url).text
    assert "Repair the sink" in page and "Tracked" in page and "Objective done" in page

    r = client.post(f"/quests/{tid}/updates", data={"text": "Call back the plumber", "move": "call"})
    assert r.headers["location"] == url
    log = client.get("/").text
    assert "Call back the plumber" in log and "Tracked" in log

    client.post(f"/quests/{tid}/advance", data={"next": url})
    client.post(f"/quests/{tid}/advance", data={"next": url})
    assert "Complete quest" in client.get(url).text
    r = client.post(f"/quests/{tid}/advance", data={"next": url})
    assert r.headers["location"] == f"/quests/{tid}/complete"
    done = client.get(f"/quests/{tid}/complete").text
    assert "Quest<br>complete" in done and "2 / 2" in done


def test_locked_quest_cannot_be_completed(client, conn, clock):
    a = store.create_task(conn, "Get photos", now=clock())
    b = store.create_task(conn, "Renew passport", now=clock())
    store.add_blocker(conn, a, b, now=clock())
    assert "Complete quest" not in client.get(f"/quests/{b}").text
    r = client.post(f"/quests/{b}/advance", data={"next": f"/quests/{b}"})
    assert "flash=" in r.headers["location"]
    assert store.Graph.load(conn).get(b).is_open


def test_objective_url_goes_to_its_quest_and_bad_input_is_flashed(client, conn, clock):
    q = store.create_task(conn, "Shelf", now=clock())
    [o] = store.bulk_add(conn, "Buy wood", now=clock(), parent_id=q)
    assert client.get(f"/quests/{o}").headers["location"] == f"/quests/{q}"
    assert client.get("/quests/999").status_code == 404
    r = client.post(f"/quests/{q}/updates", data={"text": "", "next": f"/quests/{q}"})
    assert "flash=" in r.headers["location"]
    for path in ("/", "/quests/new", f"/quests/{q}", f"/quests/{q}/update", "/now"):
        assert client.get(path).status_code == 200, path
    assert client.get(f"/quests/{q}/complete").headers["location"] == f"/quests/{q}"


def test_api_exposes_arc_tracked_and_updates(client, conn, clock):
    r = client.post("/api/tasks", json={"title": "Find a job", "arc": "story"})
    tid = r.json()["id"]
    assert r.json()["arc"] == "story" and r.json()["tracked"] is False
    r = client.post(f"/api/tasks/{tid}/updates", json={"text": "Sent CV to Acme", "move": "wait"})
    assert r.status_code == 201 and r.json()["move"] == "wait"
    assert [u["text"] for u in client.get(f"/api/tasks/{tid}/updates").json()["updates"]] == \
        ["Sent CV to Acme"]
    assert client.patch(f"/api/tasks/{tid}", json={"arc": "side", "tracked": True}).json()["tracked"]
