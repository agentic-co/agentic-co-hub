"""`tag=` on `GET /memory` and `/memory/search`: repeatable, all must match, exact.

The property that matters most: a tag filter only ever narrows. It runs after
the clearance wall, so it cannot show, count or hint at an item the caller could
not already list. Both stores. Synthetic data only.
"""

from __future__ import annotations

import json
import time
import urllib.parse

import pytest
from fastapi.testclient import TestClient

from agentco import auth
from agentco.app import create_app
from agentco.clearance import Clearance
from agentco.memory import MemoryItem, MemoryStore

KEYS = {"dana": "dana-secret", "kofi": "kofi-secret"}
CLEARANCES = {"dana": {"acme": "confidential"}, "kofi": {"acme": "internal"}}
LEVELS = ("all", "internal", "confidential", "private")


@pytest.fixture(params=["jsonl", "sqlite"])
def client(request, tmp_path, monkeypatch):
    path = str(tmp_path / "hub.sqlite3")
    if request.param == "sqlite":
        monkeypatch.setenv("AGENTCO_DB", path)
    return TestClient(create_app(
        db_path=path, keys=KEYS, operator="dana", hub_id="hub-a", humans=["dana"],
        work_store=str(tmp_path / "work.jsonl"), sop_store=str(tmp_path / "sops.jsonl"),
        memory_store=str(tmp_path / "memory.jsonl"), memory_enabled=True,
        hub_clearance={"acme": "confidential"}, clearances=CLEARANCES, memory_levels=LEVELS))


def call(client, actor, method, path, body=None):
    raw = json.dumps(body).encode() if body is not None else b""
    ts = str(int(time.time()))
    route, _, query = path.partition("?")
    return client.request(method, path, content=raw or None, headers={
        "X-AgentCo-Actor": actor, "X-AgentCo-Timestamp": ts, "Content-Type": "application/json",
        "X-AgentCo-Signature": auth.sign(KEYS[actor], method, route, ts, raw, query=query or None)})


def put(client, title, tags, *, level="internal", kind="lesson", actor="dana") -> str:
    r = call(client, actor, "POST", "/memory", {
        "label": {"owner": "acme", "level": level}, "layer": "shared", "kind": kind,
        "title": title, "body": "export notes", "tags": tags,
        "provenance": {"kind": "run", "ref": "run:w-0001"}})
    assert r.status_code == 200, r.text
    return r.json()["item"]["item_id"]


def found(client, params, actor="dana", path="/memory") -> list[str]:
    r = call(client, actor, "GET", f"{path}?{urllib.parse.urlencode(params)}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == len(body["items"])
    return sorted(i["title"] for i in body["items"])


@pytest.fixture()
def world(client):
    put(client, "a", ["export", "retry"])
    put(client, "b", ["export"])
    put(client, "c", ["Export", "exports"])
    put(client, "walled", ["export", "retry", "secret"], level="confidential")
    return client


@pytest.mark.parametrize("path,extra", [("/memory", []), ("/memory/search", [("q", "export")])])
@pytest.mark.parametrize("tags,titles", [
    (["export"], ["a", "b", "walled"]),
    (["export", "retry"], ["a", "walled"]),
    (["Export"], ["c"]),
    (["expor"], []),
    (["export", "missing"], []),
    ([""], []),
])
def test_tags_must_all_match_exactly(world, path, extra, tags, titles):
    assert found(world, extra + [("tag", t) for t in tags], path=path) == titles


@pytest.mark.parametrize("path,extra", [("/memory", []), ("/memory/search", [("q", "export")])])
def test_a_tag_never_widens_what_the_caller_is_cleared_to_see(world, path, extra):
    assert found(world, extra + [("tag", "export")], actor="kofi", path=path) == ["a", "b"]
    # A tag only a walled item carries answers like a tag nothing carries.
    hidden = call(world, "kofi", "GET", f"{path}?{urllib.parse.urlencode(extra + [('tag', 'secret')])}")
    absent = call(world, "kofi", "GET", f"{path}?{urllib.parse.urlencode(extra + [('tag', 'nothing')])}")
    assert hidden.json() == absent.json() and hidden.json()["count"] == 0


def test_tag_combines_with_the_other_filters(client):
    keep = put(client, "lesson", ["export"])
    put(client, "other-kind", ["export"], kind="fact")
    assert found(client, [("tag", "export"), ("kind", "lesson"), ("layer", "shared")]) == ["lesson"]
    call(client, "dana", "POST", f"/memory/{keep}/retire", {})
    assert found(client, [("tag", "export"), ("kind", "lesson")]) == []
    assert found(client, [("tag", "export"), ("kind", "lesson"), ("retired", "1")]) == ["lesson"]


def test_search_filters_by_tag_before_the_limit():
    """The limit cuts the filtered ranking, so a match is not lost behind items
    the tag excludes."""
    store = MemoryStore.__new__(MemoryStore)
    clearance = Clearance({"acme": "internal"}, LEVELS)
    items = [MemoryItem(item_id=f"mem-{n}", owner="acme", level="internal", layer="shared", authority="h",
                        version=1, kind="lesson", title="export " * (3 - n), body="b",
                        provenance={"kind": "run", "ref": "r"}, tags=["rare"] if n == 2 else [],
                        applies_to=None, created_by="a", created_at="t", updated_by="a", updated_at="t")
             for n in range(3)]
    store._all, store._states = lambda: items, lambda: {}
    assert [i.item_id for i in store.search(clearance, "export", limit=1, tags=["rare"])] == ["mem-2"]


def test_search_without_words_is_still_empty(world):
    assert found(world, [("tag", "export")], path="/memory/search") == []
