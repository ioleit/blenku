"""The JSON API: the quest model over HTTP, personal API keys, the OpenAPI description."""
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from conftest import FakeIdp
from blenku.app import Config, create_app

BASE = "https://blenku.test"


def test_health(client):
    assert client.get("/api/health").json() == {"ok": True}


def test_a_quest_from_start_to_complete(client):
    """What an assistant does when the user sighs 'let's make a side quest for this'."""
    r = client.post("/api/quests", json={"title": "Repair the sink", "kind": "side",
                                         "objectives": ["Find a plumber", "Pay the invoice"], "track": True})
    assert r.status_code == 201
    q = r.json()
    qid = q["id"]
    assert q["kind"] == "side" and q["tracked"] and q["status"] == "open"
    assert [o["state"] for o in q["objectives"]] == ["open", "open"]

    q = client.post(f"/api/quests/{qid}/updates",
                    json={"text": "Called, no answer", "next_move": "call"}).json()
    assert q["next_move"]["move"] == "call" and q["line"] == "Called, no answer"
    assert q["journal"][0]["kind"] == "update" and q["journal"][0]["next_move"] == "call"

    log = client.get("/api/quests").json()
    assert [x["title"] for x in log["side"]] == ["Repair the sink"] and log["story"] == []
    assert log["tracked"] == qid and log["player"]["level"] == 1

    r = client.post(f"/api/quests/{qid}/complete")
    assert r.status_code == 400 and "objectives still open" in r.json()["error"]
    assert client.post(f"/api/quests/{qid}/advance").json()["finished"] == "objective"
    oid = q["objectives"][1]["id"]
    q = client.patch(f"/api/quests/{qid}/objectives/{oid}", json={"state": "done"}).json()
    assert q["objectives_done"] == 2
    r = client.post(f"/api/quests/{qid}/advance").json()
    assert r["finished"] == "quest" and r["quest"]["status"] == "complete"
    assert client.get("/api/quests?section=completed").json()["completed"] == []  # still recent
    assert client.post(f"/api/quests/{qid}/reopen").json()["status"] == "open"


def test_requirements_lock_and_unlock(client):
    photos = client.post("/api/quests", json={"title": "Get passport photos"}).json()["id"]
    passport = client.post("/api/quests", json={"title": "Renew passport", "requires": [photos]}).json()
    assert passport["locked"] and passport["requires"][0]["id"] == photos
    r = client.post(f"/api/quests/{passport['id']}/complete")
    assert r.status_code == 400 and "locked" in r.json()["error"]
    assert client.put(f"/api/quests/{photos}/requirements/{passport['id']}").status_code == 400  # cycle
    client.post(f"/api/quests/{photos}/complete")
    q = client.get(f"/api/quests/{passport['id']}").json()
    assert not q["locked"] and q["newly_unlocked"]
    q = client.delete(f"/api/quests/{passport['id']}/requirements/{photos}").json()
    assert q["requires"] == []


def test_objectives_are_not_quests_and_errors_explain(client):
    q = client.post("/api/quests", json={"title": "Find a job", "kind": "story",
                                         "objectives": ["Update the CV"]}).json()
    oid = q["objectives"][0]["id"]
    r = client.get(f"/api/quests/{oid}")
    assert r.status_code == 400 and "objective of quest" in r.json()["error"]
    assert client.get("/api/quests/999").status_code == 404
    assert client.get("/api/quests/abc").status_code == 400
    assert client.post("/api/quests", json={"title": "x", "kind": "epic"}).status_code == 400
    assert client.post("/api/quests", content=b"nope").status_code == 400
    assert client.post(f"/api/quests/{q['id']}/updates", json={"text": "x", "next_move": "dance"}).status_code == 400
    assert client.get("/api/quests?section=nope").status_code == 400
    assert client.delete(f"/api/quests/{q['id']}/objectives/{oid}").json()["objectives"] == []


def test_edit_track_and_delete(client):
    a = client.post("/api/quests", json={"title": "A"}).json()["id"]
    b = client.post("/api/quests", json={"title": "B"}).json()["id"]
    q = client.patch(f"/api/quests/{a}", json={"title": "A!", "kind": "story", "tracked": True}).json()
    assert (q["title"], q["kind"], q["tracked"]) == ("A!", "story", True)
    client.patch(f"/api/quests/{b}", json={"tracked": True})
    assert client.get("/api/quests").json()["tracked"] == b
    client.patch(f"/api/quests/{b}", json={"tracked": False})
    assert client.get("/api/quests").json()["tracked"] is None
    u = client.post(f"/api/quests/{a}/updates", json={"text": "typo"}).json()["journal"][0]["update_id"]
    assert client.delete(f"/api/quests/{a}/updates/{u}").json()["next_move"] is None
    assert client.delete(f"/api/quests/{a}").json() == {"deleted": {"id": a, "title": "A!"}}
    assert client.get(f"/api/quests/{a}").status_code == 404


def test_openapi_describes_every_route(client):
    spec = client.get("/api/openapi.json").json()
    assert spec["openapi"].startswith("3.1") and "side quest" in spec["info"]["description"]
    ops = {(path, m) for path, item in spec["paths"].items() for m in item}
    for path, method in [("/quests", "post"), ("/quests/{id}/advance", "post"),
                         ("/quests/{id}/objectives/{objective_id}", "patch"),
                         ("/quests/{id}/requirements/{required_id}", "put")]:
        assert (path, method) in ops
    ids = [op["operationId"] for item in spec["paths"].values() for op in item.values()]
    assert len(ids) == len(set(ids))


# ------------------------------------------------------------------ API keys


@pytest.fixture
def hosted(db_path, clock):
    idp = FakeIdp()
    app = create_app(Config(db_path=db_path, idp=idp, secret_key="k" * 32, public_url=BASE), now=clock)

    def signed_in(who):
        idp.add(who)
        c = TestClient(app, base_url=BASE, follow_redirects=False)
        state = parse_qs(urlsplit(c.get("/auth/start").headers["location"]).query)["state"][0]
        c.get(f"/auth/callback?state={state}&code={who}")
        return c

    return app, signed_in


def _make_key(c: TestClient, name: str, scope: str, expires: str = "90") -> str:
    r = c.post("/account/keys", data={"name": name, "scope": scope, "expires": expires},
               headers={"origin": BASE})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    return re.search(r"blk_[A-Za-z0-9_-]+", r.text).group(0)


def test_api_keys_act_for_their_owner_until_revoked(hosted, clock):
    app, signed_in = hosted
    alice = signed_in("alice")
    key = _make_key(alice, "My assistant", "write")
    assert key not in alice.get("/account").text, "a key is shown only once"

    bot = TestClient(app, base_url=BASE, headers={"authorization": f"Bearer {key}"})
    r = bot.post("/api/quests", json={"title": "Made by the assistant"})
    assert r.status_code == 201
    assert "Made by the assistant" in alice.get("/").text
    assert "used today" in alice.get("/account").text

    bob = signed_in("bob")
    assert "Made by the assistant" not in bob.get("/").text

    kid = re.search(r'/account/keys/(\d+)/revoke', alice.get("/account").text).group(1)
    alice.post(f"/account/keys/{kid}/revoke", headers={"origin": BASE})
    assert bot.get("/api/quests").status_code == 401


def test_read_only_key_can_only_read(hosted):
    app, signed_in = hosted
    alice = signed_in("alice")
    key = _make_key(alice, "Reader", "read")
    bot = TestClient(app, base_url=BASE, headers={"authorization": f"Bearer {key}"})
    assert bot.get("/api/quests").status_code == 200
    r = bot.post("/api/quests", json={"title": "nope"})
    assert r.status_code == 403 and r.json()["error"] == "this API key is read-only"


def test_api_keys_do_not_open_the_mcp_endpoint(hosted):
    app, signed_in = hosted
    key = _make_key(signed_in("alice"), "x", "write")
    with TestClient(app, base_url=BASE) as c:
        r = c.post("/mcp", headers={"authorization": f"Bearer {key}", "content-type": "application/json",
                                    "accept": "application/json, text/event-stream"},
                   json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 401


def test_key_needs_a_name(hosted):
    app, signed_in = hosted
    r = signed_in("alice").post("/account/keys", data={"name": " ", "scope": "write"},
                                headers={"origin": BASE})
    assert r.status_code == 400 and "give the key a name" in r.text


def test_keys_are_read_only_by_default_and_expire(hosted, clock):
    app, signed_in = hosted
    alice = signed_in("alice")
    r = alice.post("/account/keys", data={"name": "Default"}, headers={"origin": BASE})
    key = re.search(r"blk_[A-Za-z0-9_-]+", r.text).group(0)
    bot = TestClient(app, base_url=BASE, headers={"authorization": f"Bearer {key}"})
    assert bot.post("/api/quests", json={"title": "x"}).status_code == 403, "read only by default"
    assert "expires 19 Feb 2027" in alice.get("/account").text, "90 days by default"

    short = _make_key(alice, "Trial", "write", expires="30")
    never = _make_key(alice, "Forever", "read", expires="never")
    clock.advance(days=31)
    assert TestClient(app, base_url=BASE, headers={"authorization": f"Bearer {short}"}) \
        .get("/api/quests").status_code == 401
    assert TestClient(app, base_url=BASE, headers={"authorization": f"Bearer {never}"}) \
        .get("/api/quests").status_code == 200
    page = alice.get("/account").text
    assert "expired" in page and "never expires" in page
    assert alice.post("/account/keys", data={"name": "x", "expires": "7"},
                      headers={"origin": BASE}).status_code == 400
