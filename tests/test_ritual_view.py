"""`GET /views/ritual` (ADR 0018): the signer's ritual lens, and what makes it safe.

What would fail if the feature were dishonest: a viewer seeing another actor's
items; a `since` that is missing or unparseable being guessed at; an item closed
before `since` being reported as done since; a body, a result or any metadata
key beyond `summary`/`options` leaking; an unbounded string or option list;
a decision item not surfacing with its options; /views/me being widened.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from agentco import auth, views
from agentco.app import create_app
from agentco.work import Queue, WorkItem, WorkStatus

SECRETS = {"dana": "dana-secret", "eli": "eli-secret", "operator": "op-secret"}
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
SINCE = NOW - timedelta(hours=24)


class Fixed:
    def __init__(self, items):
        self.items = items

    def list(self):
        return self.items


def _stamp(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).isoformat()


def _item(id, title, status=WorkStatus.PENDING, agent="dana", closed_hours_ago=None, **kw):
    return WorkItem(id=id, title=title, status=status, assigned_agent=agent,
                    created_at=_stamp(100),
                    updated_at=_stamp(closed_hours_ago if closed_hours_ago is not None else 100), **kw)


# --- the projection ---------------------------------------------------------

def test_done_since_is_the_window_and_only_the_viewers():
    q = Fixed([
        _item("a", "Closed inside", WorkStatus.DONE, closed_hours_ago=3),
        _item("b", "Closed before", WorkStatus.DONE, closed_hours_ago=30),
        _item("c", "Declined inside", WorkStatus.FAILED, closed_hours_ago=5),
        _item("d", "Someone else's", WorkStatus.DONE, agent="eli", closed_hours_ago=1),
        _item("e", "Still open"),
    ])
    body = views.ritual(q, viewer="dana", since=SINCE, now=NOW)
    assert [(r["title"], r["status"]) for r in body["done"]] == [
        ("Closed inside", "done"), ("Declined inside", "failed")]
    assert body["done"][0]["closedAt"] == _stamp(3)
    assert [r["title"] for r in body["open"]["mine"]] == ["Still open"]
    assert body["counts"] == {"open": 1, "askedOfMe": 0, "mine": 1, "needsDecision": 0,
                              "done": 1, "declined": 1}
    assert body["since"] == SINCE.isoformat() and body["viewer"] == "dana"


def test_the_open_panels_are_exactly_the_me_lens():
    q = Fixed([_item("a", "Old"), _item("b", "Gate")])
    me = views.lens(q, viewer="dana", now=NOW)
    assert views.ritual(q, viewer="dana", since=SINCE, now=NOW)["open"] == {
        "askedOfMe": me["askedOfMe"], "mine": me["mine"]}


def test_a_decision_surfaces_with_summary_and_options_and_nothing_else():
    meta = {
        "kind": "decision",
        "summary": "Pick a rollout order",
        "options": [{"label": "Big bang", "pros": ["fast"], "cons": ["risky", "no rollback"]},
                    {"label": "Staged", "pros": "safe", "cons": []}],
        "body": "SECRET BODY", "notes": "SECRET NOTES",
    }
    q = Fixed([_item("a", "Decide rollout", metadata=meta, result="SECRET RESULT"),
               _item("b", "Plain")])
    body = views.ritual(q, viewer="dana", since=SINCE, now=NOW)
    (d,) = body["needsDecision"]
    assert d["title"] == "Decide rollout" and d["summary"] == "Pick a rollout order"
    assert d["options"] == [
        {"label": "Big bang", "pros": ["fast"], "cons": ["risky", "no rollback"]},
        {"label": "Staged", "pros": ["safe"], "cons": []}]
    assert "SECRET" not in json.dumps(body)
    assert body["counts"]["needsDecision"] == 1


def test_a_tag_also_marks_a_decision_and_a_bare_one_has_no_options():
    q = Fixed([_item("a", "Tagged", metadata={"tags": ["needs-decision"]}),
               _item("b", "Wrong kind", metadata={"kind": "task"})])
    (d,) = views.ritual(q, viewer="dana", since=SINCE, now=NOW)["needsDecision"]
    assert d["title"] == "Tagged" and d["summary"] == "" and d["options"] == []


def test_work_kind_decision_also_marks_a_decision():
    """The runtime's work sync and `umbrella file` stamp `work_kind`, not `kind` (ADR 0019)."""
    q = Fixed([_item("w-1", "Pick a vendor", metadata={"work_kind": "decision", "summary": "two bids",
                                                       "options": [{"label": "A", "pros": ["cheap"]}]}),
               _item("w-2", "Plain task", metadata={"work_kind": "task"})])
    body = views.ritual(q, viewer="dana", since=SINCE, now=NOW)
    assert [r["id"] for r in body["needsDecision"]] == ["w-1"]
    assert body["needsDecision"][0]["options"][0]["label"] == "A"


def test_a_closed_decision_is_done_not_a_pending_decision():
    q = Fixed([_item("a", "Decided", WorkStatus.DONE, closed_hours_ago=2, metadata={"kind": "decision"})])
    body = views.ritual(q, viewer="dana", since=SINCE, now=NOW)
    assert body["needsDecision"] == [] and len(body["done"]) == 1


def test_lengths_and_counts_are_capped_and_control_text_is_flattened():
    meta = {"kind": "decision", "summary": "s" * 5000 + "\n# injected",
            "options": [{"label": f"o{i}\nx" + "l" * 500, "pros": [f"p{j}" * 100 for j in range(20)],
                         "cons": ["c"]} for i in range(20)]}
    q = Fixed([_item("a", "t" * 900 + "\nnext line", metadata=meta)])
    (d,) = views.ritual(q, viewer="dana", since=SINCE, now=NOW)["needsDecision"]
    assert len(d["title"]) <= views.TITLE_MAX and "\n" not in d["title"]
    assert len(d["summary"]) <= views.SUMMARY_MAX and "\n" not in d["summary"]
    assert len(d["options"]) == views.OPTIONS_MAX
    first = d["options"][0]
    assert len(first["label"]) <= views.LABEL_MAX and "\n" not in first["label"]
    assert len(first["pros"]) == views.POINTS_MAX
    assert all(len(p) <= views.POINT_MAX for p in first["pros"])


def test_malformed_option_metadata_is_dropped_not_raised():
    for bad in ({"options": "nope"}, {"options": [1, None, {"nolabel": 1}]}, {"summary": 7}):
        q = Fixed([_item("a", "x", metadata={"kind": "decision", **bad})])
        (d,) = views.ritual(q, viewer="dana", since=SINCE, now=NOW)["needsDecision"]
        assert d["options"] == [] and d["summary"] == ""


def test_the_done_list_is_capped_newest_first():
    q = Fixed([_item(str(i), f"t{i}", WorkStatus.DONE, closed_hours_ago=1 + i / 100)
               for i in range(views.DONE_MAX + 20)])
    body = views.ritual(q, viewer="dana", since=SINCE, now=NOW)
    assert len(body["done"]) == views.DONE_MAX
    assert body["done"][0]["title"] == "t0"
    assert body["counts"]["done"] == views.DONE_MAX + 20  # counts stay true when the list is capped


def test_scrub_rebuilds_a_foreign_body_from_the_whitelist():
    dirty = {"viewer": "dana", "since": "x", "open": {"askedOfMe": [], "mine": [
        {"id": "1", "ref": "1", "title": "T", "status": "pending", "ageSeconds": 5, "body": "RAW"}]},
        "needsDecision": [{"id": "2", "ref": "2", "title": "D", "status": "pending", "ageSeconds": 1,
                           "summary": "s", "options": [{"label": "L", "pros": ["a"], "cons": [], "x": "RAW"}],
                           "body": "RAW"}],
        "done": [{"id": "3", "ref": "3", "title": "Z", "status": "done", "closedAt": "t", "result": "RAW"}],
        "counts": {"open": 1}, "extra": "RAW"}
    clean = views.scrub_ritual(dirty)
    assert "RAW" not in json.dumps(clean)
    assert clean["open"]["mine"][0]["title"] == "T"
    assert views.scrub_ritual("garbage") is None


# --- since parsing ---------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("2026-12-13T08:00:00Z", datetime(2026, 12, 13, 8, tzinfo=timezone.utc)),
    ("2026-12-13T08:00:00+02:00", datetime(2026, 12, 13, 6, tzinfo=timezone.utc)),
    ("2026-12-13T08:00:00", datetime(2026, 12, 13, 8, tzinfo=timezone.utc)),
])
def test_since_parses_iso8601(raw, expected):
    assert views.parse_since(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "yesterday", "12/13/2026", "2026-13-40", "x" * 200])
def test_since_must_be_iso8601(raw):
    with pytest.raises(ValueError):
        views.parse_since(raw)


# --- the route --------------------------------------------------------------

@pytest.fixture()
def paths(tmp_path, monkeypatch):
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps(SECRETS))
    keys.chmod(0o600)
    monkeypatch.setenv(auth.KEYS_ENV_VAR, str(keys))
    return tmp_path


@pytest.fixture()
def client(paths):
    return TestClient(create_app(
        db_path=str(paths / "api.sqlite3"), operator="operator",
        work_store=str(paths / "work.jsonl"), sop_store=str(paths / "sops.jsonl")))


def call(client, actor, path, query=""):
    ts = str(int(time.time()))
    headers = {"X-AgentCo-Actor": actor, "X-AgentCo-Timestamp": ts,
               "X-AgentCo-Signature": auth.sign(SECRETS[actor], "GET", path, ts, b"", query=query)}
    return client.get(path + (f"?{query}" if query else ""), headers=headers)


def test_the_route_serves_the_signers_ritual(client, paths):
    q = Queue(paths / "work.jsonl")
    q.create("Pick", assigned_agent="dana",
             metadata={"kind": "decision", "summary": "which", "options": [{"label": "A"}]})
    done = q.create("Shipped", assigned_agent="dana")
    q.report_result(done.id, q.claim(done.id, "dana").lease_attempt, WorkStatus.DONE, result="RAW RESULT")
    q.create("Not dana's", assigned_agent="eli")
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    response = call(client, "dana", "/views/ritual", query=f"since={since}")
    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "accepted" and body["hubId"] and body["viewer"] == "dana"
    assert [d["title"] for d in body["needsDecision"]] == ["Pick"]
    assert [r["title"] for r in body["done"]] == ["Shipped"]
    assert "RAW RESULT" not in response.text and "Not dana" not in response.text


def test_the_route_requires_a_valid_since_and_refuses_other_parameters(client):
    missing = call(client, "dana", "/views/ritual")
    assert missing.status_code == 400 and missing.json()["code"] == "ritual_since_invalid"
    bad = call(client, "dana", "/views/ritual", query="since=yesterday")
    assert bad.status_code == 400 and bad.json()["code"] == "ritual_since_invalid"
    extra = call(client, "dana", "/views/ritual", query="since=2026-12-13T00:00:00Z&agent=eli")
    assert extra.status_code == 400 and extra.json()["code"] == "view_takes_no_parameter"


def test_views_me_is_not_widened(client):
    response = call(client, "dana", "/views/me", query="since=2026-12-13T00:00:00Z")
    assert response.status_code == 400
    assert response.json()["code"] == "view_takes_no_parameter"
