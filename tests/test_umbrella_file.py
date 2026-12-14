"""An umbrella sends a decision down to a member hub as a work item (ADR 0019 section 2).

What would fail if the feature were dishonest: the item being signed with anything
but the credential THAT member issued; a viewer the members file does not list being
able to file; an unknown member being guessed at; running the command twice filing
twice; the secret reaching output.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentco import auth, cli, umbrella
from agentco.app import create_app

MEMBER_ACTOR = "umbrella-lens"
SECRETS = {MEMBER_ACTOR: "team-a-secret", "dana": "dana-secret", "operator": "op-secret"}


def _write(path: Path, text: str, mode: int = 0o600) -> Path:
    path.write_text(text)
    path.chmod(mode)
    return path


@pytest.fixture()
def member_hub(tmp_path, monkeypatch):
    """A real member hub, whose key table is the only place the credential is valid."""
    keys = _write(tmp_path / "keys.json", json.dumps(
        {MEMBER_ACTOR: {"secret": SECRETS[MEMBER_ACTOR], "owner": "dana"}, "dana": SECRETS["dana"],
         "operator": SECRETS["operator"]}))
    monkeypatch.setenv(auth.KEYS_ENV_VAR, str(keys))
    return TestClient(create_app(
        db_path=str(tmp_path / "api.sqlite3"), operator="operator",
        work_store=str(tmp_path / "work.jsonl"), sop_store=str(tmp_path / "sops.jsonl")))


@pytest.fixture()
def config(tmp_path):
    _write(tmp_path / "team-a.secret", "team-a-secret\n")
    members = _write(tmp_path / "members.json", json.dumps({
        "viewers": ["dana"],
        "members": [{"label": "team-a", "url": "http://member.invalid", "actor": MEMBER_ACTOR,
                     "secret_file": "team-a.secret"}]}))
    return umbrella.load_config(members)


def _via(client):
    """A transport that signs with whatever credential it is handed, exactly as `Registry` does."""
    seen = []

    def send(member, body, label):
        seen.append((member.actor, member.secret, label))
        raw = json.dumps(body).encode()
        ts = str(int(time.time()))
        headers = {"X-AgentCo-Actor": member.actor, "X-AgentCo-Timestamp": ts,
                   "Content-Type": "application/json",
                   "X-AgentCo-Signature": auth.sign(member.secret, "POST", "/work", ts, raw)}
        r = client.post("/work", content=raw, headers=headers)
        assert r.status_code == 200, r.text
        return r.json()

    send.seen = seen
    return send


def test_a_decision_lands_on_the_member_signed_as_that_member(config, member_hub):
    send = _via(member_hub)
    out = umbrella.file_to_member(config, "team-a", "Approve the vendor", viewer="dana",
                                  kind="decision", assign="dana", body="Two quotes attached.", send=send)
    item = out["item"]
    assert item["title"] == "Approve the vendor"
    assert item["assigned_agent"] == "dana"
    assert item["metadata"]["work_kind"] == "decision"
    assert item["metadata"]["description"] == "Two quotes attached."
    assert item["metadata"]["filed_by"] == MEMBER_ACTOR
    assert item["metadata"]["origin"] == "umbrella"
    assert send.seen == [(MEMBER_ACTOR, "team-a-secret", "umbrella/dana")]


def test_filing_the_same_decision_twice_is_one_item(config, member_hub):
    send = _via(member_hub)
    a = umbrella.file_to_member(config, "team-a", "Approve", viewer="dana", kind="decision", send=send)
    b = umbrella.file_to_member(config, "team-a", "Approve", viewer="dana", kind="decision", send=send)
    assert a["item"]["id"] == b["item"]["id"]
    assert len(member_hub.get("/work", headers=_h(member_hub)).json()["items"]) == 1


def _h(client):
    ts = str(int(time.time()))
    return {"X-AgentCo-Actor": "operator", "X-AgentCo-Timestamp": ts,
            "X-AgentCo-Signature": auth.sign(SECRETS["operator"], "GET", "/work", ts, b"")}


def test_a_viewer_the_file_does_not_list_cannot_file(config, member_hub):
    with pytest.raises(umbrella.UmbrellaConfigError, match="not a viewer"):
        umbrella.file_to_member(config, "team-a", "x", viewer="mallory", kind="decision", send=_via(member_hub))


def test_an_unknown_member_is_refused_not_guessed(config, member_hub):
    with pytest.raises(umbrella.UmbrellaConfigError, match="no member labelled 'team-z'"):
        umbrella.file_to_member(config, "team-z", "x", viewer="dana", kind="decision", send=_via(member_hub))


def test_only_decisions_and_tasks_may_be_sent_down(config, member_hub):
    with pytest.raises(ValueError, match="kind"):
        umbrella.file_to_member(config, "team-a", "x", viewer="dana", kind="order", send=_via(member_hub))


def test_the_command_files_and_never_prints_the_secret(tmp_path, config, member_hub, monkeypatch, capsys):
    members = tmp_path / "members.json"
    monkeypatch.setenv(umbrella.MEMBERS_ENV_VAR, str(members))
    monkeypatch.setattr(umbrella, "_send_live", _via(member_hub))
    body = _write(tmp_path / "body.md", "Context for the decision.\n", 0o644)
    code = cli.main(["umbrella", "file", "team-a", "Approve the vendor", "--kind", "decision",
                     "--as", "dana", "--assign", "dana", "--body-file", str(body), "--json"])
    out = capsys.readouterr()
    assert code == 0, out.err
    assert json.loads(out.out)["item"]["metadata"]["description"] == "Context for the decision."
    assert "team-a-secret" not in out.out + out.err


def test_the_command_refuses_a_viewer_the_file_does_not_list(tmp_path, config, member_hub, monkeypatch, capsys):
    monkeypatch.setenv(umbrella.MEMBERS_ENV_VAR, str(tmp_path / "members.json"))
    monkeypatch.setattr(umbrella, "_send_live", _via(member_hub))
    code = cli.main(["umbrella", "file", "team-a", "x", "--kind", "decision", "--as", "mallory"])
    assert code == 2
    assert "not a viewer" in capsys.readouterr().err
