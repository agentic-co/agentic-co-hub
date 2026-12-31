"""`POST /work/{id}/revise`: the filer rewrites an open item's title and description.

What would fail if the feature were dishonest: somebody who did not file the item
rewriting it; a closed item taking a new text; an earlier text lost; a replay
counted twice; a late revision overwriting a newer one; a failed announcement
losing the write. Cases using `client` run on the JSONL stores and on one SQLite
file. Synthetic data only.
"""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from agentco import auth, events
from agentco.app import ROUTE_BODIES, create_app
from agentco.errors import Refusal
from agentco.outbox import PUSH_VERBS, WORK_REVISE_KEYS, Outbox, drain, registry_publisher
from agentco.publish import Registry, RegistryError

SECRETS = {"node": "node-secret", "dana": "dana-secret", "sibling": "sib-secret", "operator": "op-secret"}


@pytest.fixture(params=["jsonl", "sqlite"])
def build(request, tmp_path, monkeypatch):
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps({
        "node": {"secret": SECRETS["node"], "owner": "dana"},
        "sibling": {"secret": SECRETS["sibling"], "owner": "dana"},
        "dana": SECRETS["dana"], "operator": SECRETS["operator"],
    }))
    keys.chmod(0o600)
    monkeypatch.setenv(auth.KEYS_ENV_VAR, str(keys))
    path = str(tmp_path / "hub.sqlite3")
    if request.param == "sqlite":
        monkeypatch.setenv("AGENTCO_DB", path)

    def make() -> TestClient:
        return TestClient(create_app(
            db_path=path, operator="operator", humans=["dana"],
            work_store=str(tmp_path / "work.jsonl"), sop_store=str(tmp_path / "sops.jsonl")))

    return make


@pytest.fixture()
def client(build):
    return build()


def call(client, actor, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else b""
    ts = str(int(time.time()))
    route, _, query = path.partition("?")
    headers = {"X-AgentCo-Actor": actor, "X-AgentCo-Timestamp": ts, "Content-Type": "application/json",
               "X-AgentCo-Signature": auth.sign(SECRETS[actor], method, route, ts, data, query=query or None)}
    return client.request(method, path, content=data or None, headers=headers)


def filed(client, *, actor="node", **extra) -> str:
    body = {"title": "reply to the thread", "assignedAgent": "dana",
            "metadata": {"work_kind": "task", "description": "first text"}, **extra}
    return call(client, actor, "POST", "/work", body).json()["item"]["id"]


def revise(client, item_id, body, actor="node"):
    return call(client, actor, "POST", f"/work/{item_id}/revise", body)


def held(client, item_id) -> dict:
    return call(client, "operator", "GET", f"/work/{item_id}").json()["item"]


def test_the_filer_revises_and_both_versions_are_kept(client):
    item_id = filed(client)
    before = held(client, item_id)
    r = revise(client, item_id, {"title": "second title", "description": "second text", "expected_version": 1})
    assert r.status_code == 200, r.text
    item = held(client, item_id)
    assert item == r.json()["item"]
    meta = item["metadata"]
    assert (item["title"], meta["description"], meta["text_version"]) == ("second title", "second text", 2)
    assert meta["text_revised_by"] == "node"
    (old,) = meta["text_history"]
    assert old == {"version": 1, "title": "reply to the thread", "description": "first text",
                   "replaced_by": "node", "replaced_at": meta["text_revised_at"]}
    for untouched in ("status", "assigned_agent", "lease_attempt", "verify", "result", "natural_key"):
        assert item[untouched] == before[untouched]
    assert item["updated_at"] > before["updated_at"]

    revise(client, item_id, {"description": "third text"})
    meta = held(client, item_id)["metadata"]
    assert [(h["version"], h["title"], h["description"]) for h in meta["text_history"]] == [
        (1, "reply to the thread", "first text"), (2, "second title", "second text")]
    assert held(client, item_id)["title"] == "second title", "a field not sent is kept"


@pytest.mark.parametrize("actor", ["dana", "sibling", "operator"])
def test_only_the_actor_that_filed_revises(client, actor):
    """The assignee, another credential of the same party and the operator are all refused."""
    item_id = filed(client)
    before = held(client, item_id)
    r = revise(client, item_id, {"title": "mine now", "idempotencyKey": "k"}, actor=actor)
    assert r.status_code == 403 and r.json()["code"] == "not_the_filer", r.text
    assert held(client, item_id) == before


def test_an_item_with_no_recorded_filer_is_revised_by_nobody(client):
    item = client.app.state.queue.create("filed in process")
    r = revise(client, item.id, {"title": "x"})
    assert r.status_code == 403 and r.json()["code"] == "not_the_filer", r.text


def test_an_unknown_item_is_404(client):
    r = revise(client, "w-nope", {"title": "x"})
    assert r.status_code == 404 and r.json()["code"] == "work_item_unknown", r.text


def test_a_closed_item_is_refused(client):
    item_id = filed(client)
    call(client, "dana", "POST", f"/work/{item_id}/resolve", {"outcome": "done"})
    before = held(client, item_id)
    r = revise(client, item_id, {"title": "late"})
    assert r.status_code == 409 and r.json()["code"] == "work_conflict", r.text
    assert held(client, item_id) == before


@pytest.mark.parametrize("extra", [{"status": "done"}, {"metadata": {}}, {"assignedAgent": "x"}, {"titel": "x"}])
def test_an_unknown_field_is_refused(client, extra):
    item_id = filed(client)
    before = held(client, item_id)
    r = revise(client, item_id, {"title": "x", **extra})
    assert r.status_code == 422, r.text
    assert held(client, item_id) == before


@pytest.mark.parametrize("body", [
    {}, {"title": ""}, {"title": "  "}, {"title": 5}, {"title": "x" * 501},
    {"description": 5}, {"description": "x" * 20_001},
    {"title": "x", "expected_version": "1"}, {"title": "x", "expected_version": 0},
])
def test_an_invalid_value_is_refused(client, body):
    item_id = filed(client)
    before = held(client, item_id)
    r = revise(client, item_id, body)
    assert r.status_code == 400 and r.json()["code"] == "revision_invalid", r.text
    assert held(client, item_id) == before


def test_a_stale_version_is_refused_and_the_item_is_unchanged(client):
    item_id = filed(client)
    revise(client, item_id, {"title": "newer"})
    before = held(client, item_id)
    r = revise(client, item_id, {"title": "from an old read", "expected_version": 1})
    assert r.status_code == 409 and r.json()["code"] == "work_conflict", r.text
    assert held(client, item_id) == before


def test_the_same_text_again_is_no_new_version(client):
    item_id = filed(client)
    before = held(client, item_id)
    r = revise(client, item_id, {"title": "reply to the thread", "description": "first text"})
    assert r.status_code == 200, r.text
    assert held(client, item_id) == before


def test_the_same_idempotency_key_is_one_revision(client):
    item_id = filed(client)
    body = {"title": "once", "expected_version": 1, "idempotencyKey": "k-1"}
    assert revise(client, item_id, body).status_code == 200
    revise(client, item_id, {"title": "later"})
    # The replay is not a stale refusal and does not bring the old text back,
    # before or after the item closes.
    assert revise(client, item_id, body).json()["item"]["title"] == "later"
    call(client, "dana", "POST", f"/work/{item_id}/resolve", {"outcome": "done"})
    assert revise(client, item_id, body).status_code == 200
    assert held(client, item_id)["metadata"]["text_version"] == 3


def test_an_item_keeps_a_bounded_number_of_versions_and_drops_none(client):
    item_id = filed(client)
    for n in range(100):
        assert revise(client, item_id, {"title": f"t{n}"}).status_code == 200
    r = revise(client, item_id, {"title": "one more"})
    assert r.status_code == 409 and r.json()["code"] == "revisions_full", r.text
    history = held(client, item_id)["metadata"]["text_history"]
    assert len(history) == 100 and history[0]["title"] == "reply to the thread"


@pytest.mark.parametrize("key", ["text_version", "text_history", "text_keys", "text_revised_at", "text_revised_by"])
def test_a_filer_cannot_plant_a_history(client, key):
    r = call(client, "node", "POST", "/work", {"title": "t", "metadata": {key: []}})
    assert r.status_code == 422 and r.json()["code"] == "metadata_reserved", r.text


def test_the_views_show_the_current_title(client):
    item_id = filed(client)
    revise(client, item_id, {"title": "current"})
    rows = call(client, "dana", "GET", "/views/me").json()["mine"]
    assert [r["title"] for r in rows if r["id"] == item_id] == ["current"]


def test_the_feed_says_an_item_was_revised_and_never_the_text(client):
    item_id = filed(client)
    body = {"title": "zanzibar", "idempotencyKey": "k"}
    revise(client, item_id, body)
    revise(client, item_id, body)
    r = call(client, "operator", "GET", "/events?kind=WorkRevised")
    (event,) = r.json()["events"]
    assert (event["payload"]["itemId"], event["payload"]["version"], event["actor"]) == (item_id, 2, "node")
    assert "zanzibar" not in r.text


def test_announce_failure_keeps_the_write(build, monkeypatch):
    def broken(kind, actor, payload):
        raise RuntimeError("feed unavailable")

    monkeypatch.setattr(events, "announcer", lambda conn: broken)
    client = build()
    item_id = filed(client)
    r = revise(client, item_id, {"title": "still counts"})
    assert r.status_code == 200, r.text
    assert held(client, item_id)["title"] == "still counts"


# --- the outbox --------------------------------------------------------------


class Loopback(Registry):
    """A real `Registry` whose transport is the real app, in process."""

    def __init__(self, actor: str, client: TestClient):
        super().__init__(actor, SECRETS[actor], "http://registry.test", via="outbox")
        self.client = client

    def _call(self, method, path, body=None, query=""):
        response = call(self.client, self.actor, method, path, body)
        if response.status_code >= 400:
            raise RegistryError(response.status_code, response.json())
        return response.json()


@pytest.fixture()
def box(tmp_path) -> Outbox:
    return Outbox(tmp_path / "box" / ".agentco")


def test_a_replayed_outbox_line_is_one_change(client, box):
    assert "work_revise" in PUSH_VERBS
    item_id = filed(client)
    publish = registry_publisher(Loopback("node", client))
    line = box.push("work_revise", {"itemId": item_id, "expected_version": 1, "description": "moved on"})
    result = drain(box, publish)
    assert (result["published"], result["refused"], result["retryable"]) == (1, 0, 0)
    assert result["receipts"][0]["result"]["id"] == item_id
    publish(line)
    meta = held(client, item_id)["metadata"]
    assert (meta["description"], meta["text_version"], len(meta["text_history"])) == ("moved on", 2, 1)


def test_a_refused_outbox_line_is_final(client, box):
    item_id = filed(client)
    box.push("work_revise", {"itemId": item_id, "expected_version": 1, "title": "x"})
    result = drain(box, registry_publisher(Loopback("dana", client)))
    assert result["receipts"][0]["code"] == "not_the_filer" and box.pending() == []


@pytest.mark.parametrize("payload,named", [
    ({"expected_version": 1, "title": "x"}, "itemId"),
    ({"itemId": "a/resolve", "expected_version": 1, "title": "x"}, "itemId"),
    ({"itemId": "w-1", "title": "x"}, "expected_version"),
    ({"itemId": "w-1", "expected_version": 1}, "nothing"),
    ({"itemId": "w-1", "expected_version": 1, "title": "x", "by": "node"}, "by"),
])
def test_a_bad_outbox_line_is_refused_at_the_write_boundary(box, payload, named):
    with pytest.raises(Refusal) as caught:
        box.push("work_revise", payload)
    assert named in caught.value.message and box.pending() == []


def test_the_outbox_keys_are_the_wire_body():
    wire = set(ROUTE_BODIES[("POST", "/work/{item_id}/revise")].keys)
    assert set(WORK_REVISE_KEYS) == wire - {"idempotencyKey", "expected_version"}
