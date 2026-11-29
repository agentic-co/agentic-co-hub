"""A provenance pointer on `sop_revise` (hub 1.1; ADR 0015 "What the hub lacks today" item 3).

A procedure change from the harness has to say where it came from as data, not prose. The
pointer is `{kind, ref}`, the same shape a memory item carries. It is stored per version (never
carried forward), on all three stores (JSONL, SQLite, Postgres when `AGENTCO_TEST_PG` is set),
returned on every read, and refused when malformed with the store left untouched.
"""

from __future__ import annotations

import json
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from agentco import auth, migrations
from agentco.app import create_app
from agentco.sop import SopLibrary
from agentco.sqlstore import SqlSopLibrary

from tests.test_sop import an_asop, feature_dev_body

POINTER = {"kind": "run", "ref": "run:w-0001"}


def test_a_revision_records_its_pointer_and_every_read_returns_it(library):
    v1 = an_asop(library)
    v2 = library.revise(v1.asop_id, purpose="a lesson from a run", provenance=POINTER)
    assert v2.provenance == POINTER
    assert library.get(v1.asop_id, version=2).provenance == POINTER
    assert getattr(library.get(v1.asop_id, version=1), "provenance", None) is None


def test_the_pointer_describes_one_version_and_is_not_carried_forward(library):
    v1 = an_asop(library)
    library.revise(v1.asop_id, purpose="from a run", provenance=POINTER)
    v3 = library.revise(v1.asop_id, purpose="by hand")
    assert getattr(v3, "provenance", None) is None
    assert library.get(v1.asop_id, version=2).provenance == POINTER


def test_activating_a_version_keeps_its_pointer(library):
    v1 = an_asop(library)
    library.revise(v1.asop_id, purpose="from a run", provenance=POINTER)
    library.activate(v1.asop_id, 2)
    assert library.get(v1.asop_id, version=2).provenance == POINTER


@pytest.mark.parametrize("bad", [
    "run:w-0001", {"kind": "run"}, {"kind": "run", "ref": "x", "extra": 1},
    {"kind": "", "ref": "x"}, {"kind": "run", "ref": 5}, {"kind": "k" * 65, "ref": "x"}, [],
])
def test_a_malformed_pointer_is_refused_and_the_store_is_untouched(library, bad):
    v1 = an_asop(library)
    with pytest.raises(ValueError, match="provenance"):
        library.revise(v1.asop_id, purpose="x", provenance=bad)
    assert library.get(v1.asop_id, version=2) is None


def test_the_jsonl_line_carries_the_pointer_and_a_plain_line_is_unchanged(tmp_path):
    path = tmp_path / "sops.jsonl"
    library = SopLibrary(path)
    v1 = an_asop(library)
    assert b"provenance" not in path.read_bytes()
    library.revise(v1.asop_id, purpose="from a run", provenance=POINTER)
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert [ln.get("provenance") for ln in lines] == [None, POINTER]
    assert SopLibrary(path).get(v1.asop_id, version=2).provenance == POINTER


def test_migration_19_adds_a_nullable_column_and_old_rows_read_back_without_one(tmp_path):
    path = tmp_path / "r.sqlite3"
    library = SqlSopLibrary(path)
    v1 = an_asop(library)
    conn = sqlite3.connect(path)
    columns = {row[1]: row for row in conn.execute("PRAGMA table_info(asops)")}
    assert "provenance" in columns and columns["provenance"][3] == 0  # nullable
    assert 19 in {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
    assert conn.execute("SELECT provenance FROM asops").fetchall() == [(None,)]
    assert migrations.MIGRATIONS[-1].version == 19
    assert getattr(SqlSopLibrary(path).get(v1.asop_id, version=1), "provenance", None) is None


# ---- over HTTP ---------------------------------------------------------------

KEYS = {"dana": "dana-secret"}


@pytest.fixture()
def client(tmp_path):
    return TestClient(create_app(
        db_path=str(tmp_path / "r.sqlite3"), keys=KEYS, operator="dana", humans=["dana"],
        work_store=str(tmp_path / "w.jsonl"), sop_store=str(tmp_path / "s.jsonl")))


def post(client, path, body):
    raw = json.dumps(body).encode()
    ts = str(int(time.time()))
    return client.post(path, content=raw, headers={
        "X-AgentCo-Actor": "dana", "X-AgentCo-Timestamp": ts,
        "X-AgentCo-Signature": auth.sign(KEYS["dana"], "POST", path, ts, raw),
        "Content-Type": "application/json"})


def get(client, path, query=""):
    ts = str(int(time.time()))
    return client.get(path + (f"?{query}" if query else ""), headers={
        "X-AgentCo-Actor": "dana", "X-AgentCo-Timestamp": ts,
        "X-AgentCo-Signature": auth.sign(KEYS["dana"], "GET", path, ts, b"", query=query or None)})


def test_the_revise_route_accepts_stores_and_returns_the_pointer(client):
    made = post(client, "/sops", {"title": "t", **feature_dev_body()}).json()["sop"]
    path = f"/sops/{made['asop_id']}/revise"
    revised = post(client, path, {"purpose": "from a run", "provenance": POINTER})
    assert revised.status_code == 200, revised.text
    assert revised.json()["sop"]["provenance"] == POINTER
    fetched = get(client, f"/sops/{made['asop_id']}", "version=2").json()["sop"]
    assert fetched["provenance"] == POINTER
    assert "provenance" not in get(client, f"/sops/{made['asop_id']}", "version=1").json()["sop"]


def test_a_malformed_pointer_is_a_client_error_over_http(client):
    made = post(client, "/sops", {"title": "t", **feature_dev_body()}).json()["sop"]
    refused = post(client, f"/sops/{made['asop_id']}/revise", {"provenance": {"kind": "run"}})
    assert 400 <= refused.status_code < 500
    assert "provenance" in refused.text


def test_create_still_refuses_provenance_it_is_a_revision_field(client):
    refused = post(client, "/sops", {"title": "t", "provenance": POINTER, **feature_dev_body()})
    assert refused.status_code == 422
