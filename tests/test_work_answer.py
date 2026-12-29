"""`POST /work/{id}/answer`: the holder writes an answer and the item stays open.

What would fail if the feature were dishonest: an answer that closes or moves the
item; a replay that records it twice; somebody else answering; a closed item
taking an answer; an option the item never offered; a failed announcement losing
the write. Every case runs on the JSONL stores and on one SQLite file. Synthetic
data only.
"""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from agentco import auth, events
from agentco.app import ROUTE_BODIES, create_app
from agentco.errors import Refusal
from agentco.outbox import PUSH_VERBS, Outbox, drain, registry_publisher
from agentco.publish import Registry, RegistryError

SECRETS = {"dana": "dana-secret", "operator": "op-secret", "rt": "rt-secret", "stranger": "stranger-secret"}
OPTIONS = [{"label": "Vendor A", "pros": ["cheaper"]}, {"label": "Vendor B"}]


@pytest.fixture(params=["jsonl", "sqlite"])
def build(request, tmp_path, monkeypatch):
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps({
        "dana": SECRETS["dana"], "operator": SECRETS["operator"],
        "rt": {"secret": SECRETS["rt"], "owner": "dana"}, "stranger": SECRETS["stranger"],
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


def filed(client, *, decision=True, **extra) -> str:
    metadata = {"work_kind": "decision", "options": OPTIONS} if decision else {"work_kind": "task"}
    body = {"title": "which vendor", "assignedAgent": "dana", "metadata": metadata, **extra}
    return call(client, "operator", "POST", "/work", body).json()["item"]["id"]


def answer(client, item_id, body, actor="dana"):
    return call(client, actor, "POST", f"/work/{item_id}/answer", body)


def held(client, item_id) -> dict:
    return call(client, "operator", "GET", f"/work/{item_id}").json()["item"]


def answers(client, item_id) -> list:
    return held(client, item_id)["metadata"].get("answers", [])


def test_an_answer_is_recorded_and_the_item_stays_open(client):
    item_id = filed(client)
    before = held(client, item_id)
    r = answer(client, item_id, {"text": "Go with A, for one year.", "option": "Vendor A"})
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert (item["status"], item["assigned_agent"], item["result"]) == ("pending", "dana", None)
    (entry,) = item["metadata"]["answers"]
    assert entry == {"text": "Go with A, for one year.", "option": "Vendor A", "by": "dana", "at": entry["at"]}
    assert item["metadata"]["answered_at"] == entry["at"]
    assert item["updated_at"] > before["updated_at"]
    assert held(client, item_id) == item


def test_answers_accumulate_and_the_assignees_party_may_answer(client):
    item_id = filed(client)
    answer(client, item_id, {"text": "first"})
    assert answer(client, item_id, {"text": "second"}, actor="rt").status_code == 200
    assert [(a["text"], a["by"], a["option"]) for a in answers(client, item_id)] == [
        ("first", "dana", None), ("second", "rt", None)]


def test_the_same_idempotency_key_is_one_answer(client):
    item_id = filed(client)
    body = {"text": "yes", "idempotencyKey": "k-1"}
    first, second = answer(client, item_id, body), answer(client, item_id, body)
    assert first.status_code == second.status_code == 200
    assert second.json()["item"]["updated_at"] == first.json()["item"]["updated_at"], "a replay writes nothing"
    assert len(answers(client, item_id)) == 1
    # ...and is still the recorded outcome after the item has closed.
    assert call(client, "dana", "POST", f"/work/{item_id}/resolve", {"outcome": "done"}).status_code == 200
    assert answer(client, item_id, body).status_code == 200
    assert len(answers(client, item_id)) == 1


def test_one_actors_key_is_not_anothers(client):
    item_id = filed(client)
    answer(client, item_id, {"text": "a", "idempotencyKey": "k"})
    answer(client, item_id, {"text": "b", "idempotencyKey": "k"}, actor="rt")
    assert [a["text"] for a in answers(client, item_id)] == ["a", "b"]


@pytest.mark.parametrize("actor", ["stranger", "operator"])
def test_only_the_assignees_party_answers(client, actor):
    item_id = filed(client)
    r = answer(client, item_id, {"text": "mine now"}, actor=actor)
    assert r.status_code == 403 and r.json()["code"] == "not_the_assignee", r.text
    assert answers(client, item_id) == []


def test_an_unassigned_or_unknown_item_takes_no_answer(client):
    item_id = filed(client, assignedAgent=None)
    assert answer(client, item_id, {"text": "x"}).status_code == 403
    assert answer(client, "w-nope", {"text": "x"}).status_code == 404


def test_a_closed_item_is_refused_as_done_refuses_it(client):
    item_id = filed(client, decision=False)
    call(client, "dana", "POST", f"/work/{item_id}/resolve", {"outcome": "done"})
    r = answer(client, item_id, {"text": "late"})
    assert r.status_code == 409 and r.json()["code"] == "work_conflict", r.text
    assert "already done" in r.json()["message"]
    assert answers(client, item_id) == []


@pytest.mark.parametrize("decision,option", [(True, "Vendor C"), (True, "vendor a"), (False, "Vendor A"), (True, "")])
def test_an_option_the_item_does_not_offer_is_refused(client, decision, option):
    item_id = filed(client, decision=decision)
    r = answer(client, item_id, {"text": "x", "option": option})
    assert r.status_code == 400 and r.json()["code"] == "answer_invalid", r.text
    assert answers(client, item_id) == []


@pytest.mark.parametrize("body", [
    {}, {"text": ""}, {"text": "   "}, {"text": 5}, {"text": "x" * 2001}, {"text": "x", "option": 3},
])
def test_a_text_out_of_bounds_is_refused(client, body):
    item_id = filed(client)
    r = answer(client, item_id, body)
    assert r.status_code == 400 and r.json()["code"] == "answer_invalid", r.text
    assert answers(client, item_id) == []


def test_the_longest_text_is_taken(client):
    assert answer(client, filed(client), {"text": "x" * 2000}).status_code == 200


def test_an_item_holds_a_bounded_number_of_answers(client):
    item_id = filed(client)
    for n in range(50):
        assert answer(client, item_id, {"text": str(n)}).status_code == 200
    r = answer(client, item_id, {"text": "one more"})
    assert r.status_code == 409 and r.json()["code"] == "answers_full", r.text
    assert len(answers(client, item_id)) == 50


@pytest.mark.parametrize("key", ["answers", "answered_at", "answer_keys"])
def test_a_filer_cannot_plant_an_answer(client, key):
    r = call(client, "operator", "POST", "/work", {"title": "t", "metadata": {key: []}})
    assert r.status_code == 422 and r.json()["code"] == "metadata_reserved", r.text


def test_the_feed_says_an_item_was_answered_and_never_what(client):
    item_id = filed(client)
    answer(client, item_id, {"text": "zanzibar", "idempotencyKey": "k"})
    answer(client, item_id, {"text": "zanzibar", "idempotencyKey": "k"})
    r = call(client, "stranger", "GET", "/events?kind=WorkAnswered")
    (event,) = r.json()["events"]
    assert event["payload"]["itemId"] == item_id and event["actor"] == "dana"
    assert "zanzibar" not in r.text


def test_announce_failure_keeps_the_write(build, monkeypatch):
    def broken(kind, actor, payload):
        raise RuntimeError("feed unavailable")

    monkeypatch.setattr(events, "announcer", lambda conn: broken)
    client = build()
    item_id = filed(client)
    r = answer(client, item_id, {"text": "still counts"})
    assert r.status_code == 200, r.text
    assert [a["text"] for a in answers(client, item_id)] == ["still counts"]


def test_the_views_carry_answers(client):
    item_id = filed(client)
    untouched = filed(client, title="other")
    answer(client, item_id, {"text": "line one\nline two", "option": "Vendor B"})
    for path in ("/views/me", "/views/ritual?since=2000-01-01T00:00:00Z"):
        body = call(client, "dana", "GET", path).json()
        panel = body.get("open", body)
        rows = {r["id"]: r for r in panel["mine"]}
        assert rows[untouched]["answers"] == [] and rows[untouched]["answeredAt"] is None
        (entry,) = rows[item_id]["answers"]
        assert (entry["text"], entry["option"], entry["by"]) == ("line one line two", "Vendor B", "dana")
        assert rows[item_id]["answeredAt"] == entry["at"]
    needs = {r["id"]: r for r in body["needsDecision"]}
    assert needs[item_id]["answeredAt"]
    call(client, "dana", "POST", f"/work/{item_id}/resolve", {"outcome": "done"})
    done = call(client, "dana", "GET", "/views/ritual?since=2000-01-01T00:00:00Z").json()["done"]
    assert done[0]["answers"][0]["option"] == "Vendor B" and done[0]["answeredAt"]


def test_the_umbrella_scrub_keeps_answers_and_nothing_else():
    from agentco import views

    row = {"id": "1", "ref": "1", "title": "T", "status": "pending", "ageSeconds": 1,
           "answeredAt": "2030-01-01T00:00:00+00:00",
           "answers": [{"text": "a\nb", "option": None, "by": "dana", "at": "2030-01-01T00:00:00+00:00",
                        "body": "RAW"}, "junk"]}
    out = views.scrub_ritual({"open": {"mine": [row]}, "done": [row]})
    for kept in (out["open"]["mine"][0], out["done"][0]):
        assert kept["answers"] == [{"text": "a b", "option": None, "by": "dana",
                                    "at": "2030-01-01T00:00:00+00:00"}]
        assert kept["answeredAt"] == "2030-01-01T00:00:00+00:00"
    old = views.scrub_ritual({"open": {"mine": [{"id": "1"}]}})["open"]["mine"][0]
    assert old["answers"] == [] and old["answeredAt"] is None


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


def test_a_work_answer_line_is_one_answer_however_often_it_is_sent(client, box):
    assert "work_answer" in PUSH_VERBS
    item_id = filed(client)
    publish = registry_publisher(Loopback("rt", client))
    line = box.push("work_answer", {"itemId": item_id, "text": "A", "option": "Vendor A"}, agent_label="board")
    result = drain(box, publish)
    assert (result["published"], result["refused"], result["retryable"]) == (1, 0, 0)
    assert result["receipts"][0]["result"]["id"] == item_id
    publish(line)
    assert [(a["by"], a["option"]) for a in answers(client, item_id)] == [("rt", "Vendor A")]


def test_a_refused_work_answer_line_is_final(client, box):
    item_id = filed(client)
    box.push("work_answer", {"itemId": item_id, "text": "x", "option": "Vendor C"})
    result = drain(box, registry_publisher(Loopback("dana", client)))
    assert result["receipts"][0]["code"] == "answer_invalid" and box.pending() == []


@pytest.mark.parametrize("payload,named", [
    ({"text": "x"}, "itemId"),
    ({"itemId": "a/resolve", "text": "x"}, "itemId"),
    ({"itemId": "w-1"}, "text"),
    ({"itemId": "w-1", "text": "x", "by": "dana"}, "by"),
    ({"itemId": "w-1", "text": "x", "idempotencyKey": "k"}, "idempotencyKey"),
])
def test_a_bad_work_answer_line_is_refused_at_the_write_boundary(box, payload, named):
    with pytest.raises(Refusal) as caught:
        box.push("work_answer", payload)
    assert named in caught.value.message and box.pending() == []


def test_the_outbox_keys_are_the_wire_body():
    from agentco.outbox import WORK_ANSWER_KEYS

    wire = set(ROUTE_BODIES[("POST", "/work/{item_id}/answer")].keys)
    assert set(WORK_ANSWER_KEYS) == wire - {"idempotencyKey"}
