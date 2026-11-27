def test_health(client):
    assert client.get("/api/health").json() == {"ok": True}


def test_task_crud_and_errors(client):
    r = client.post("/api/tasks", json={"title": "Fix bike", "extra": {"area": "shed"}})
    assert r.status_code == 201
    t = r.json()
    assert t["title"] == "Fix bike" and t["ready"] and t["extra"] == {"area": "shed"}

    r = client.patch(f"/api/tasks/{t['id']}", json={"status": "doing", "notes": "tyre"})
    assert r.json()["status"] == "doing" and r.json()["notes"] == "tyre"

    detail = client.get(f"/api/tasks/{t['id']}").json()
    assert {e["kind"] for e in detail["history"]} >= {"created", "status"}

    assert client.post("/api/tasks", json={"title": ""}).status_code == 400
    assert client.post("/api/tasks", content=b"nope").status_code == 400
    assert client.post("/api/tasks", json=["x"]).status_code == 400
    assert client.patch("/api/tasks/999", json={"title": "x"}).status_code == 404
    assert client.patch(f"/api/tasks/{t['id']}", json={"status": "later"}).status_code == 400
    assert client.get("/api/tasks/abc").status_code == 400

    assert client.delete(f"/api/tasks/{t['id']}").status_code == 204
    assert client.get(f"/api/tasks/{t['id']}").status_code == 404


def test_edges_and_filters(client):
    ids = client.post("/api/tasks/bulk", json={"text": "shelf\n  wood\n  cut\nbike"}).json()["ids"]
    shelf, wood, cut, bike = ids
    assert client.post("/api/edges", json={"src": wood, "dst": cut, "kind": "blocks"}).status_code == 201
    r = client.post("/api/edges", json={"src": cut, "dst": wood, "kind": "blocks"})
    assert r.status_code == 400 and "cycle" in r.json()["error"]

    ready = {t["id"] for t in client.get("/api/tasks?ready=1").json()["tasks"]}
    assert ready == {wood, bike}
    states = {t["id"]: t["state"] for t in client.get("/api/tasks").json()["tasks"]}
    assert states == {shelf: "umbrella", wood: "todo", cut: "blocked", bike: "todo"}
    assert [t["id"] for t in client.get("/api/tasks?q=BIK").json()["tasks"]] == [bike]

    client.patch(f"/api/tasks/{bike}", json={"parent_id": shelf})
    assert client.get(f"/api/tasks/{bike}").json()["parent_id"] == shelf
    client.patch(f"/api/tasks/{bike}", json={"parent_id": None})
    assert client.get(f"/api/tasks/{bike}").json()["parent_id"] is None

    r = client.request("DELETE", "/api/edges", json={"src": wood, "dst": cut, "kind": "blocks"})
    assert r.status_code == 204
    assert client.get(f"/api/tasks/{cut}").json()["ready"]


def test_time_blocks(client, clock):
    a = client.post("/api/tasks", json={"title": "a"}).json()["id"]
    r = client.post("/api/time-blocks", json={"minutes": 90, "title": "morning", "task_ids": [a]})
    assert r.status_code == 201
    blk = r.json()
    assert blk["state"] == "current" and blk["task_ids"] == [a]

    client.patch(f"/api/tasks/{a}", json={"status": "done"})
    clock.advance(minutes=10)
    assert client.post(f"/api/time-blocks/{blk['id']}/end").json()["state"] == "past"
    detail = client.get(f"/api/time-blocks/{blk['id']}").json()
    assert detail["closed_during"] == {str(a): "done"}
    assert client.get("/api/time-blocks?state=current").json()["time_blocks"] == []

    r = client.post("/api/time-blocks", json={"starts_at": "2026-11-22T09:00:00+01:00",
                                              "ends_at": "2026-11-22T12:00:00+01:00"})
    assert r.json()["starts_at"] == "2026-11-22T08:00:00Z" and r.json()["state"] == "upcoming"
    assert client.post("/api/time-blocks", json={"starts_at": "2026-11-22T09:00"}).status_code == 400
    assert client.post("/api/time-blocks", json={"minutes": 0}).status_code == 400
    assert client.post("/api/time-blocks/999/tasks", json={"task_id": a}).status_code == 404
