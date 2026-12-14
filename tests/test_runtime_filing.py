"""A runtime may file work on its own hub, and settle what is its party's (ADR 0019).

What would fail if the feature were dishonest: a transport or route-restricted
credential filing work; the filer being named by the payload instead of the
signature; a duplicate natural key creating a second item; a credential that is
not the assignee's party settling an item; a gated or leased item being closed
past its gate or its holder; a settled item being re-opened.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentco import auth
from agentco.app import create_app

SECRETS = {"dana": "dana-secret", "operator": "op-secret", "rt": "rt-secret",
           "stranger": "stranger-secret", "relay": "relay-secret", "narrow": "narrow-secret"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps({
        "dana": SECRETS["dana"],
        "operator": SECRETS["operator"],
        # a runtime credential acting for dana
        "rt": {"secret": SECRETS["rt"], "owner": "dana"},
        "stranger": SECRETS["stranger"],
        "relay": {"secret": SECRETS["relay"], "owner": "dana", "class": "transport"},
        "narrow": {"secret": SECRETS["narrow"], "routes": ["work_list"]},
    }))
    keys.chmod(0o600)
    monkeypatch.setenv(auth.KEYS_ENV_VAR, str(keys))
    return TestClient(create_app(
        db_path=str(tmp_path / "api.sqlite3"), operator="operator",
        work_store=str(tmp_path / "work.jsonl"), sop_store=str(tmp_path / "sops.jsonl")))


def call(client, actor, method, path, body=None, query=""):
    data = json.dumps(body).encode() if body is not None else b""
    ts = str(int(time.time()))
    headers = {"X-AgentCo-Actor": actor, "X-AgentCo-Timestamp": ts, "Content-Type": "application/json",
               "X-AgentCo-Signature": auth.sign(SECRETS[actor], method, path, ts, data, query=query)}
    return client.request(method, path + (f"?{query}" if query else ""), content=data, headers=headers)


# --- filing -----------------------------------------------------------------


def test_a_runtime_credential_files_and_is_named_by_its_signature(client):
    r = call(client, "rt", "POST", "/work", {"title": "ring the bank", "assignedAgent": "dana",
                                             "naturalKey": "rt:rt:b1", "metadata": {"work_kind": "task"}})
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert item["metadata"]["filed_by"] == "rt"
    assert item["assigned_agent"] == "dana"


def test_the_filer_cannot_name_itself_in_the_payload(client):
    r = call(client, "rt", "POST", "/work", {"title": "t", "metadata": {"filed_by": "dana"}})
    assert r.status_code == 422 and r.json()["code"] == "metadata_reserved", r.text


def test_filing_twice_under_one_key_is_one_item(client):
    body = {"title": "once", "naturalKey": "rt:rt:b2", "assignedAgent": "dana"}
    first = call(client, "rt", "POST", "/work", body).json()["item"]
    second = call(client, "rt", "POST", "/work", {**body, "title": "retitled"}).json()["item"]
    assert second["id"] == first["id"]
    assert second["title"] == "once"
    assert len(call(client, "operator", "GET", "/work").json()["items"]) == 1


def test_a_non_operator_filing_is_labelled_with_its_source(client):
    item = call(client, "rt", "POST", "/work", {"title": "t", "naturalKey": "rt:rt:b3"}).json()["item"]
    assert item["natural_key"] == "rt:rt:b3"
    assert item["metadata"]["filed_by"] == "rt"


def test_a_transport_credential_cannot_file(client):
    r = call(client, "relay", "POST", "/work", {"title": "t"})
    assert r.status_code == 403 and r.json()["code"] == "route_not_allowed"


def test_a_credential_without_the_verb_cannot_file(client):
    r = call(client, "narrow", "POST", "/work", {"title": "t"})
    assert r.status_code == 403 and r.json()["code"] == "route_not_allowed"


def test_the_filer_still_reads_what_it_filed_for_someone_else(client):
    made = call(client, "rt", "POST", "/work", {"title": "decide", "assignedAgent": "stranger",
                                                "naturalKey": "rt:rt:b4"}).json()["item"]
    mine = call(client, "rt", "GET", "/work").json()["items"]
    assert [i["id"] for i in mine] == [made["id"]]


# --- settling ---------------------------------------------------------------


def _file(client, **extra) -> str:
    body = {"title": "a decision", "assignedAgent": "dana", "metadata": {"work_kind": "decision"}, **extra}
    return call(client, "operator", "POST", "/work", body).json()["item"]["id"]


def test_the_assignees_party_settles_done(client):
    item_id = _file(client)
    r = call(client, "rt", "POST", f"/work/{item_id}/resolve", {"outcome": "done", "result": "approved"})
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert item["status"] == "done" and item["result"] == "approved"
    assert item["metadata"]["resolved_by"] == "rt"


def test_the_assignee_itself_settles(client):
    item_id = _file(client)
    r = call(client, "dana", "POST", f"/work/{item_id}/resolve", {"outcome": "done"})
    assert r.status_code == 200, r.text


def test_declined_returns_the_item_to_the_pool_and_keeps_the_reason(client):
    item_id = _file(client)
    r = call(client, "rt", "POST", f"/work/{item_id}/resolve", {"outcome": "declined", "result": "not mine"})
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert item["status"] == "pending" and item["assigned_agent"] is None
    assert item["metadata"]["declined"][-1]["reason"] == "not mine"
    assert item["metadata"]["declined"][-1]["by"] == "rt"


def test_snoozed_records_the_time_and_leaves_the_item_open(client):
    item_id = _file(client)
    until = "2030-01-01T00:00:00+00:00"
    r = call(client, "rt", "POST", f"/work/{item_id}/resolve", {"outcome": "snoozed", "until": until})
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert item["status"] == "pending" and item["metadata"]["snoozed_until"] == until


def test_snooze_needs_a_time(client):
    item_id = _file(client)
    r = call(client, "rt", "POST", f"/work/{item_id}/resolve", {"outcome": "snoozed"})
    assert r.status_code == 400


def test_someone_outside_the_assignees_party_cannot_settle(client):
    item_id = _file(client)
    r = call(client, "stranger", "POST", f"/work/{item_id}/resolve", {"outcome": "done"})
    assert r.status_code == 403 and r.json()["code"] == "not_the_assignee"
    assert call(client, "operator", "GET", f"/work/{item_id}").json()["item"]["status"] == "pending"


def test_an_unassigned_item_is_nobodys_to_settle(client):
    item_id = call(client, "operator", "POST", "/work", {"title": "pool"}).json()["item"]["id"]
    r = call(client, "rt", "POST", f"/work/{item_id}/resolve", {"outcome": "done"})
    assert r.status_code == 403


def test_a_settled_item_is_not_reopened(client):
    item_id = _file(client)
    assert call(client, "rt", "POST", f"/work/{item_id}/resolve", {"outcome": "done"}).status_code == 200
    again = call(client, "rt", "POST", f"/work/{item_id}/resolve", {"outcome": "declined"})
    assert again.status_code in (409, 400)
    assert call(client, "operator", "GET", f"/work/{item_id}").json()["item"]["status"] == "done"


def test_the_same_outcome_twice_is_a_no_op(client):
    item_id = _file(client)
    call(client, "rt", "POST", f"/work/{item_id}/resolve", {"outcome": "done"})
    again = call(client, "rt", "POST", f"/work/{item_id}/resolve", {"outcome": "done"})
    assert again.status_code == 200 and again.json()["item"]["status"] == "done"


def test_a_gated_item_is_not_closed_past_its_gate(client):
    gate = {"kind": "deterministic", "check": "true", "max_park_seconds": 900, "on_timeout": "fail"}
    item_id = _file(client, verify=gate)
    r = call(client, "rt", "POST", f"/work/{item_id}/resolve", {"outcome": "done"})
    assert r.status_code == 409 and r.json()["code"] == "gate_pinned"


def test_an_item_under_a_live_lease_is_not_settled_under_its_holder(client):
    item_id = call(client, "operator", "POST", "/work", {"title": "t", "assignedAgent": "rt"}).json()["item"]["id"]
    assert call(client, "rt", "POST", "/work/pull", {}).json()["state"] == "leased"
    r = call(client, "rt", "POST", f"/work/{item_id}/resolve", {"outcome": "done"})
    assert r.status_code == 409


def test_an_unknown_outcome_and_unknown_item_are_refused(client):
    item_id = _file(client)
    assert call(client, "rt", "POST", f"/work/{item_id}/resolve", {"outcome": "maybe"}).status_code == 400
    assert call(client, "rt", "POST", "/work/w-nope/resolve", {"outcome": "done"}).status_code == 404


def test_a_transport_credential_cannot_settle(client):
    item_id = _file(client)
    r = call(client, "relay", "POST", f"/work/{item_id}/resolve", {"outcome": "done"})
    assert r.status_code == 403 and r.json()["code"] == "route_not_allowed"
