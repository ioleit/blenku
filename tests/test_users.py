"""Users: every user sees and changes only their own data; Google sign-in; accounts."""
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from conftest import FakeIdp
from blenku import db, quests, store
from blenku.app import Config, create_app
from blenku.store import NotFound


@pytest.fixture
def two(db_path, clock):
    """Connections for two signed-up users, each with a quest."""
    db.migrate(db_path)
    admin = db.connect(db_path)
    a = store.sign_in(admin, external_id="t:a", email="a@example.com", name="A", now=clock())
    b = store.sign_in(admin, external_id="t:b", email="b@example.com", name="B", now=clock())
    admin.close()
    ca, cb = db.connect(db_path, user=a.id), db.connect(db_path, user=b.id)
    ta = store.create_task(ca, "A's quest", now=clock())
    tb = store.create_task(cb, "B's quest", now=clock())
    yield ca, cb, ta, tb
    ca.close()
    cb.close()


def test_users_only_see_their_own_tasks(two, clock):
    ca, cb, ta, tb = two
    assert [t.id for t in store.Graph.load(ca).tasks.values()] == [ta]
    assert [t.id for t in store.Graph.load(cb).tasks.values()] == [tb]
    for change in (
        lambda: store.update_task(cb, ta, now=clock(), title="mine now"),
        lambda: store.delete_task(cb, ta),
        lambda: store.add_update(cb, ta, "hi", now=clock()),
        lambda: store.list_updates(cb, ta),
        lambda: store.task_history(cb, ta),
        lambda: store.track(cb, ta, now=clock()),
        lambda: store.add_blocker(cb, ta, tb, now=clock()),
        lambda: store.add_blocker(cb, tb, ta, now=clock()),
        lambda: store.set_parent(cb, tb, ta, now=clock()),
        lambda: store.create_task(cb, "sub", now=clock(), parent_id=ta),
        lambda: store.bulk_add(cb, "sub", now=clock(), parent_id=ta),
        lambda: store.remove_blocker(cb, tb, ta, now=clock()),
    ):
        with pytest.raises(NotFound):
            change()
    assert store.Graph.load(ca).get(ta).title == "A's quest"


def test_updates_tracking_and_blocks_stay_per_user(two, clock):
    ca, cb, ta, tb = two
    store.add_update(ca, ta, "secret", now=clock(), move="call")
    assert ta in store.latest_updates(ca) and store.latest_updates(cb) == {}
    store.track(ca, ta, now=clock())
    store.track(cb, tb, now=clock())
    assert store.Graph.load(ca).get(ta).tracked_at is not None, "B tracking must not untrack A"
    block = store.create_block(ca, starts_at=clock(), ends_at=clock().replace(hour=11), now=clock())
    store.add_to_block(ca, block, ta, now=clock())
    store.update_task(ca, ta, now=clock(), status="done")
    assert store.list_blocks(cb) == [] and store.current_blocks(cb, clock()) == []
    with pytest.raises(NotFound):
        store.get_block(cb, block)
    with pytest.raises(NotFound):
        store.add_to_block(cb, block, tb, now=clock())
    with pytest.raises(NotFound):
        store.remove_from_block(cb, block, ta)
    log = quests.quest_log(cb, clock(), store.ts(clock()))
    assert [q.task.id for q in log.side] == [tb]


def test_delete_user_removes_everything_they_own(two, db_path, clock):
    ca, cb, ta, tb = two
    store.add_update(ca, ta, "x", now=clock())
    sub = store.create_task(ca, "objective", now=clock(), parent_id=ta)
    admin = db.connect(db_path)
    store.delete_user(admin, ca.user_id)
    left = {r[0] for r in admin.execute("SELECT id FROM tasks")}
    assert left == {tb} and sub not in left
    assert admin.execute("SELECT COUNT(*) FROM updates").fetchone()[0] == 0
    assert admin.execute("SELECT COUNT(*) FROM users WHERE id = ?", (ca.user_id,)).fetchone()[0] == 0
    admin.close()


def test_connection_without_user_is_refused(db_path, clock):
    db.migrate(db_path)
    c = db.connect(db_path)
    with pytest.raises(RuntimeError):
        store.create_task(c, "x", now=clock())
    c.close()


# --------------------------------------------------------------------- sign-in


@pytest.fixture
def hosted(db_path, clock):
    idp = FakeIdp()
    app = create_app(Config(db_path=db_path, idp=idp, secret_key="k" * 32,
                            public_url="https://blenku.test"), now=clock)

    def client_for(code=None, **over):
        c = TestClient(app, base_url="https://blenku.test", follow_redirects=False)
        if code:
            idp.add(code, **over)
            r = c.get("/auth/start?next=/quests/new")
            q = parse_qs(urlsplit(r.headers["location"]).query)
            assert q["redirect_uri"] == ["https://blenku.test/auth/callback"]
            r = c.get(f"/auth/callback?state={q['state'][0]}&code={code}")
            assert r.status_code == 303, r.text
            assert r.headers["location"] == "/quests/new"
        return c

    return client_for


def test_pages_and_api_need_sign_in(hosted):
    anon = hosted()
    r = anon.get("/")
    assert r.status_code == 303 and r.headers["location"].startswith("/signin?next=")
    assert anon.get("/signin").status_code == 200
    for public in ("/privacy", "/terms", "/docs"):
        assert anon.get(public).status_code == 200, public
    assert anon.get("/api/quests").status_code == 401
    assert anon.get("/api/health").status_code == 200
    assert anon.post("/quests", data={"title": "x"}).headers["location"].startswith("/signin")


def test_each_signed_in_user_has_their_own_log(hosted):
    alice, bob = hosted("alice"), hosted("bob")
    r = alice.post("/quests", data={"title": "Alices secret quest", "arc": "side"})
    qid = int(r.headers["location"].rsplit("/", 1)[1])
    assert "Alices secret quest" in alice.get("/").text
    assert "Alices secret quest" not in bob.get("/").text
    assert bob.get(f"/quests/{qid}").status_code == 404
    assert bob.get(f"/api/quests/{qid}").status_code == 404
    r = bob.post(f"/quests/{qid}/updates", data={"text": "hijack", "next": "/"})
    assert "flash=" in r.headers["location"]
    assert "hijack" not in alice.get(f"/quests/{qid}").text


def test_unverified_email_and_bad_state_are_refused(hosted):
    c = hosted()
    assert c.get("/auth/callback?state=nope&code=x").status_code == 400
    with pytest.raises(AssertionError):
        hosted("mallory", email_verified=False)


def test_cross_site_post_is_refused(hosted):
    alice = hosted("alice")
    r = alice.post("/quests", data={"title": "x"}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    r = alice.post("/quests", data={"title": "x"}, headers={"origin": "https://blenku.test"})
    assert r.status_code == 303


def test_delete_account(hosted, db_path):
    alice = hosted("alice")
    alice.post("/quests", data={"title": "gone soon"})
    assert alice.post("/account/delete", data={"confirm": "nope"}).headers["location"].startswith("/account")
    r = alice.post("/account/delete", data={"confirm": "delete"})
    assert r.headers["location"].startswith("/signin")
    assert alice.get("/").status_code == 303
    admin = db.connect(db_path)
    assert admin.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    admin.close()
