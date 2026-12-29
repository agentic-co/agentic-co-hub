"""Memory over HTTP when the store and the registry are ONE SQLite file.

That is what `AGENTCO_DB` gives a hub. The store writes on its own connection
and the change feed on the registry's, so an announcement made inside the
store's write transaction waits out the busy timeout against itself. Synthetic
data only.
"""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from agentco import auth, events
from agentco.app import create_app
from agentco.clearance import Clearance
from agentco.memory import SqlMemoryStore

KEYS = {"dana": "dana-secret"}
GRANT = {"acme": "internal"}
LEVELS = ("all", "internal", "confidential", "private")
PROV = {"kind": "run", "ref": "run:w-0001"}


def build(tmp_path, monkeypatch):
    path = str(tmp_path / "hub.sqlite3")
    monkeypatch.setenv("AGENTCO_DB", path)
    app = create_app(db_path=path, keys=KEYS, operator="dana", hub_id="hub-a", humans=["dana"],
                     memory_enabled=True, hub_clearance=GRANT, clearances={"dana": GRANT},
                     spaces={"dana": "agency/delivery"})
    return path, TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def hub(tmp_path, monkeypatch):
    return build(tmp_path, monkeypatch)


def call(client, method, path, body=None):
    raw = json.dumps(body).encode() if body is not None else b""
    ts = str(int(time.time()))
    route, _, query = path.partition("?")
    return client.request(method, path, content=raw or None, headers={
        "X-AgentCo-Actor": "dana", "X-AgentCo-Timestamp": ts,
        "X-AgentCo-Signature": auth.sign(KEYS["dana"], method, route, ts, raw, query=query or None),
        "Content-Type": "application/json"})


def changes(client):
    rows = call(client, "GET", "/events?kind=MemoryChanged").json()["events"]
    return [(e["payload"]["action"], e["payload"]["version"]) for e in rows]


def create(client):
    return call(client, "POST", "/memory", {
        "label": {"owner": "acme", "level": "internal"}, "layer": "shared",
        "title": "Retry the export once", "body": "A stalled export resumes.", "provenance": PROV})


def test_create_revise_pin_retire_space_on_sqlite(hub):
    _, client = hub
    seen: list = []

    def timed(path, body):
        started = time.monotonic()
        response = call(client, "POST", path, body)
        took = time.monotonic() - started
        assert response.status_code == 200, (path, response.status_code, response.text)
        assert took < 2, (path, took)
        item = response.json()["item"]
        seen.append(item["version"])
        assert [v for _, v in changes(client)] == seen, (path, changes(client))
        return item

    item = timed("/memory", {
        "label": {"owner": "acme", "level": "internal"}, "layer": "shared",
        "title": "Retry the export once", "body": "A stalled export resumes.", "provenance": PROV})
    base = f"/memory/{item['item_id']}"
    timed(f"{base}/revise", {"body": "It resumes after one retry.", "expected_version": 1})
    timed(f"{base}/pin", {"review_by": "2031-01-01", "expected_version": 2})
    timed(f"{base}/pin", {"pinned": False, "expected_version": 3})
    timed(f"{base}/space", {"to": "agency", "expected_version": 4})
    timed(f"{base}/retire", {"expected_version": 5})
    assert [a for a, _ in changes(client)] == ["create", "revise", "pin", "unpin", "space", "retire"]


def direct_store(path, hub_id):
    """A second handle on the same file, recording what it announces and whether
    it was still inside its write transaction at the time."""
    store = SqlMemoryStore(path, hub_id=hub_id)
    heard: list = []
    store.announce = lambda kind, actor, payload: heard.append((payload["action"], store._in_tx))
    return store, heard


def test_a_replica_is_announced_after_its_commit(hub):
    path, client = hub
    record = create(client).json()["item"]
    store, heard = direct_store(path, "hub-b")
    store.apply_replica({**record, "item_id": "mem-replica00001"}, actor="dana",
                        hub_clearance=Clearance(GRANT, LEVELS))
    assert heard == [("replicate", False)]


def test_a_rolled_back_write_announces_nothing(hub):
    path, client = hub
    item_id = create(client).json()["item"]["item_id"]
    store, heard = direct_store(path, "hub-a")
    with pytest.raises(RuntimeError):
        with store._locked():
            item = store._load(item_id)
            item.version += 1
            store._record(item, "revise", "dana")
            raise RuntimeError("abort")
    assert heard == []
    # ...and nothing is left queued to ride out with the next commit.
    store.retire(item_id, actor="dana", human=True, clearance=Clearance(GRANT, LEVELS, space="agency/delivery"))
    assert heard == [("retire", False)]


def test_announce_failure_keeps_the_write(tmp_path, monkeypatch):
    def broken(kind, actor, payload):
        raise RuntimeError("feed unavailable")

    monkeypatch.setattr(events, "announcer", lambda conn: broken)
    _, client = build(tmp_path, monkeypatch)
    created = create(client)
    assert created.status_code == 200, created.text
    item_id = created.json()["item"]["item_id"]
    revised = call(client, "POST", f"/memory/{item_id}/revise", {"body": "b2", "expected_version": 1})
    assert revised.status_code == 200, revised.text
    assert call(client, "GET", f"/memory/{item_id}").json()["item"]["version"] == 2
    history = call(client, "GET", f"/memory/{item_id}/history").json()["history"]
    assert [h["action"] for h in history] == ["create", "revise"]
