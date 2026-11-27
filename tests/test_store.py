from datetime import timedelta

import pytest

from blenku import store
from blenku.store import Graph, NotFound, StoreError


def mk(conn, clock, title, **kw):
    return store.create_task(conn, title, now=clock(), **kw)


def test_migrate_is_idempotent(db_path):
    from blenku import db
    assert db.migrate(db_path) == len(db.MIGRATIONS)
    assert db.migrate(db_path) == len(db.MIGRATIONS)


def test_create_and_update_task(conn, clock):
    tid = mk(conn, clock, "  Fix   the bike  ")
    t = Graph.load(conn).get(tid)
    assert t.title == "Fix the bike"
    assert t.status == "todo" and t.ready and t.closed_at is None

    clock.advance(minutes=5)
    store.update_task(conn, tid, now=clock(), status="done", notes="new tyre")
    t = Graph.load(conn).get(tid)
    assert t.status == "done" and t.closed_at == store.ts(clock()) and not t.ready
    assert t.notes == "new tyre"

    store.update_task(conn, tid, now=clock(), status="todo")
    assert Graph.load(conn).get(tid).closed_at is None


def test_rejects_bad_input(conn, clock):
    with pytest.raises(StoreError):
        mk(conn, clock, "   ")
    with pytest.raises(StoreError):
        mk(conn, clock, "x", status="maybe")
    with pytest.raises(NotFound):
        store.update_task(conn, 999, now=clock(), title="x")
    with pytest.raises(NotFound):
        mk(conn, clock, "orphan", parent_id=999)


def test_extra_fields_merge(conn, clock):
    tid = mk(conn, clock, "t", extra={"area": "garage", "minutes": 30})
    store.update_task(conn, tid, now=clock(), extra={"minutes": None, "tool": "saw"})
    assert Graph.load(conn).get(tid).extra == {"area": "garage", "tool": "saw"}


def test_blockers_make_tasks_not_ready(conn, clock):
    a, b = mk(conn, clock, "buy wood"), mk(conn, clock, "cut wood")
    store.add_blocker(conn, a, b, now=clock())
    g = Graph.load(conn)
    assert g.get(b).blocked and not g.get(b).ready and g.get(b).state == "blocked"
    assert g.get(a).blocks == [b]

    store.update_task(conn, a, now=clock(), status="done")
    assert Graph.load(conn).get(b).ready

    # a dropped blocker no longer blocks either
    store.update_task(conn, a, now=clock(), status="dropped")
    assert Graph.load(conn).get(b).ready


def test_umbrella_waits_for_children_and_shares_blockers(conn, clock):
    shelf = mk(conn, clock, "shelf")
    wood = mk(conn, clock, "wood", parent_id=shelf)
    cut = mk(conn, clock, "cut", parent_id=shelf)
    permit = mk(conn, clock, "ask landlord")
    store.add_blocker(conn, permit, shelf, now=clock())

    g = Graph.load(conn)
    assert g.get(shelf).is_umbrella and g.get(shelf).open_children == 2
    assert not g.get(shelf).ready
    # children inherit the umbrella's blocker
    assert g.get(wood).inherited_blockers == [permit] and not g.get(wood).ready

    store.update_task(conn, permit, now=clock(), status="done")
    g = Graph.load(conn)
    assert g.get(wood).ready and g.get(cut).ready and g.get(shelf).state == "umbrella"

    for c in (wood, cut):
        store.update_task(conn, c, now=clock(), status="done")
    assert Graph.load(conn).get(shelf).ready  # all subtasks closed: ready to close


def test_cycles_are_refused(conn, clock):
    a, b, c = (mk(conn, clock, x) for x in "abc")
    store.add_blocker(conn, a, b, now=clock())
    store.add_blocker(conn, b, c, now=clock())
    with pytest.raises(StoreError, match="cycle"):
        store.add_blocker(conn, c, a, now=clock())
    with pytest.raises(StoreError):
        store.add_blocker(conn, a, a, now=clock())


def test_parent_rules(conn, clock):
    p = mk(conn, clock, "p")
    c = mk(conn, clock, "c", parent_id=p)
    g = mk(conn, clock, "g", parent_id=c)
    with pytest.raises(StoreError, match="cycle"):
        store.set_parent(conn, p, g, now=clock())  # p under its own grandchild
    with pytest.raises(StoreError):
        store.set_parent(conn, p, p, now=clock())
    # a parent cannot block its own subtask (it waits for the subtask)
    with pytest.raises(StoreError, match="cycle"):
        store.add_blocker(conn, p, g, now=clock())
    # a subtask blocked by something that waits on its umbrella: deadlock
    x = mk(conn, clock, "x")
    store.add_blocker(conn, p, x, now=clock())
    with pytest.raises(StoreError, match="cycle"):
        store.add_blocker(conn, x, g, now=clock())

    # moving a task replaces its single parent
    other = mk(conn, clock, "other")
    store.set_parent(conn, g, other, now=clock())
    gr = Graph.load(conn)
    assert gr.get(g).parent_id == other and g not in gr.get(c).children
    store.set_parent(conn, g, None, now=clock())
    assert Graph.load(conn).get(g).parent_id is None


def test_generic_edges(conn, clock):
    a, b = mk(conn, clock, "a"), mk(conn, clock, "b")
    store.add_edge(conn, a, b, "parent", now=clock())
    assert Graph.load(conn).get(b).parent_id == a
    store.remove_edge(conn, a, b, "parent", now=clock())
    assert Graph.load(conn).get(b).parent_id is None
    with pytest.raises(StoreError):
        store.add_edge(conn, a, b, "likes", now=clock())


def test_delete_keeps_subtasks(conn, clock):
    p = mk(conn, clock, "p")
    c = mk(conn, clock, "c", parent_id=p)
    store.delete_task(conn, p)
    g = Graph.load(conn)
    assert p not in g.tasks and g.get(c).parent_id is None


def test_parse_outline():
    # tabs count as 4 columns; blank lines are skipped
    text = "- Build shelf\n    - [ ] buy wood\n    * cut\n\t\t1. measure\n\n[x] Fix bike\n"
    assert store.parse_outline(text) == [
        (0, "Build shelf"), (1, "buy wood"), (1, "cut"), (2, "measure"), (0, "Fix bike"),
    ]
    # a jump of several levels still nests just one level deeper
    assert store.parse_outline("a\n        b\n  c") == [(0, "a"), (1, "b"), (1, "c")]


def test_bulk_add_builds_tree(conn, clock):
    root = mk(conn, clock, "garage")
    ids = store.bulk_add(conn, "shelf\n  wood\n  cut\nbike", now=clock(), parent_id=root)
    g = Graph.load(conn)
    shelf, wood, cut, bike = (g.get(i) for i in ids)
    assert shelf.parent_id == root and bike.parent_id == root
    assert wood.parent_id == shelf.id and cut.parent_id == shelf.id
    with pytest.raises(StoreError):
        store.bulk_add(conn, "  \n\n", now=clock())


def test_bulk_add_is_atomic(conn, clock):
    with pytest.raises(StoreError):
        store.bulk_add(conn, "ok\n" + "x" * 600, now=clock())
    assert Graph.load(conn).tasks == {}


def test_graph_tree_keeps_ancestors_for_context(conn, clock):
    p = mk(conn, clock, "p")
    c = mk(conn, clock, "c", parent_id=p)
    store.update_task(conn, p, now=clock(), status="done")
    rows = Graph.load(conn).tree(lambda t: t.is_open)
    assert [(t.id, d) for t, d in rows] == [(p, 0), (c, 1)]


# ------------------------------------------------------------------ time blocks


def test_time_block_lifecycle(conn, clock):
    a, b, c = (mk(conn, clock, x) for x in "abc")
    bid = store.create_block(conn, starts_at=clock(), ends_at=clock() + timedelta(hours=2),
                             now=clock(), title="  morning ")
    for t in (a, b, c):
        store.add_to_block(conn, bid, t, now=clock())
    store.add_to_block(conn, bid, a, now=clock())  # adding twice is harmless
    blk = store.get_block(conn, bid)
    assert blk.title == "morning" and blk.task_ids == [a, b, c]
    assert blk.state(clock()) == "current"
    assert [x.id for x in store.current_blocks(conn, clock())] == [bid]

    store.move_in_block(conn, bid, c, -1)
    store.move_in_block(conn, bid, a, -1)  # already first: no-op
    assert store.get_block(conn, bid).task_ids == [a, c, b]
    store.remove_from_block(conn, bid, c)
    assert store.get_block(conn, bid).task_ids == [a, b]

    clock.advance(minutes=30)
    store.update_task(conn, a, now=clock(), status="done")
    clock.advance(minutes=10)
    store.end_block(conn, bid, now=clock())
    blk = store.get_block(conn, bid)
    assert blk.state(clock()) == "past" and blk.ends_at == store.ts(clock())
    assert store.current_blocks(conn, clock()) == []

    # kept forever: reopening the task later does not rewrite what happened in the block
    clock.advance(days=1)
    store.update_task(conn, a, now=clock(), status="todo")
    assert store.closed_during(conn, store.get_block(conn, bid)) == {a: "done"}
    with pytest.raises(StoreError):
        store.end_block(conn, bid, now=clock())


def test_block_validation(conn, clock):
    with pytest.raises(StoreError):
        store.create_block(conn, starts_at=clock(), ends_at=clock(), now=clock())
    bid = store.create_block(conn, starts_at=clock() + timedelta(hours=1),
                             ends_at=clock() + timedelta(hours=2), now=clock())
    assert store.get_block(conn, bid).state(clock()) == "upcoming"
    with pytest.raises(StoreError):
        store.end_block(conn, bid, now=clock())  # not running yet
    with pytest.raises(StoreError):
        store.update_block(conn, bid, ends_at=clock())
    with pytest.raises(NotFound):
        store.add_to_block(conn, 999, 1, now=clock())


def test_end_block_in_first_second(conn, clock):
    bid = store.create_block(conn, starts_at=clock(), ends_at=clock() + timedelta(hours=1), now=clock())
    store.end_block(conn, bid, now=clock())
    blk = store.get_block(conn, bid)
    assert blk.ends_at > blk.starts_at


def test_closed_during_ignores_outside_and_reopened(conn, clock):
    a, b = mk(conn, clock, "a"), mk(conn, clock, "b")
    store.update_task(conn, b, now=clock(), status="done")  # before the block
    bid = store.create_block(conn, starts_at=clock() + timedelta(minutes=1),
                             ends_at=clock() + timedelta(hours=1), now=clock())
    clock.advance(minutes=5)
    store.update_task(conn, a, now=clock(), status="done")
    clock.advance(minutes=5)
    store.update_task(conn, a, now=clock(), status="doing")  # reopened within the block
    assert store.closed_during(conn, store.get_block(conn, bid)) == {}


def test_history_records_changes(conn, clock):
    tid = mk(conn, clock, "t")
    store.update_task(conn, tid, now=clock(), status="doing", title="t2")
    kinds = [e["kind"] for e in store.task_history(conn, tid)]
    assert set(kinds) == {"created", "status", "edited"}
