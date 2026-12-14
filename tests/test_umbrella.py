"""Umbrella hubs, step 1 (ADR 0017): `agentco/umbrella.py` and `GET /views/umbrella`.

What would fail if the feature were dishonest: a member failure taking the whole
read down; a member's content being kept anywhere after the read; a viewer the
umbrella did not declare getting the picture; a members file or secret file
other users can read being accepted; a secret written inline; a slow member
holding the read hostage.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentco import auth, umbrella
from agentco.app import create_app
from agentco.publish import RegistryError
from agentco.work import Queue

SECRETS = {"dana": "dana-secret", "eli": "eli-secret", "operator": "op-secret"}


def _write(path: Path, text: str, mode: int = 0o600) -> Path:
    path.write_text(text)
    path.chmod(mode)
    return path


def _members_file(tmp: Path, members: list[dict], viewers=("dana",), **extra) -> Path:
    for m in members:
        _write(tmp / f"{m['label']}.secret", f"{m['label']}-secret\n")
        m["secret_file"] = f"{m['label']}.secret"
    return _write(tmp / "members.json", json.dumps({"viewers": list(viewers), "members": members, **extra}))


def _m(label: str, url: str = "http://member.invalid") -> dict:
    return {"label": label, "url": url, "actor": "viewer-of-umbrella"}


def _view(hub: str) -> dict:
    return {"state": "accepted", "hubId": f"uid-{hub}", "label": hub, "viewer": "viewer-of-umbrella",
            "askedOfMe": [], "mine": [{"id": "1", "ref": "1", "title": f"{hub} task", "status": "pending",
                                        "ageSeconds": 5}]}


@pytest.fixture()
def paths(tmp_path, monkeypatch):
    keys = _write(tmp_path / "keys.json", json.dumps(SECRETS))
    monkeypatch.setenv(auth.KEYS_ENV_VAR, str(keys))
    monkeypatch.delenv(umbrella.MEMBERS_ENV_VAR, raising=False)
    return tmp_path


# --- configuration ---------------------------------------------------------


def test_load_reads_members_and_secrets_by_reference(paths):
    cfg = umbrella.load_config(_members_file(paths, [_m("team-a"), _m("team-b")]))
    assert cfg is not None
    assert [m.label for m in cfg.members] == ["team-a", "team-b"]
    assert cfg.members[0].secret == "team-a-secret"
    assert "team-a-secret" not in repr(cfg.members[0])


def test_no_declaration_is_none_not_a_default(paths):
    assert umbrella.load_config() is None


def test_a_members_file_other_users_can_read_is_refused(paths):
    f = _members_file(paths, [_m("team-a")])
    f.chmod(0o644)
    with pytest.raises(umbrella.UmbrellaConfigError, match="chmod 600"):
        umbrella.load_config(f)


def test_a_secret_file_other_users_can_read_is_refused(paths):
    f = _members_file(paths, [_m("team-a")])
    (paths / "team-a.secret").chmod(0o640)
    with pytest.raises(umbrella.UmbrellaConfigError, match="secret file of member 'team-a'"):
        umbrella.load_config(f)


def test_an_inline_secret_is_refused(paths):
    bad = {**_m("team-a"), "secret": "x"}
    f = _write(paths / "members.json", json.dumps({"viewers": ["dana"], "members": [bad]}))
    with pytest.raises(umbrella.UmbrellaConfigError, match="inline secret"):
        umbrella.load_config(f)


@pytest.mark.parametrize("data", [
    {"members": []},                                   # no viewers declared
    {"viewers": [], "members": []},
    {"viewers": ["dana"], "members": "x"},
    {"viewers": ["dana"], "members": [], "timeoutSeconds": 0},
    {"viewers": ["dana"], "members": [], "timeoutSeconds": 999},
])
def test_malformed_declarations_are_refused(paths, data):
    f = _write(paths / "members.json", json.dumps(data))
    with pytest.raises(umbrella.UmbrellaConfigError):
        umbrella.load_config(f)


def test_duplicate_labels_and_bad_urls_are_refused(paths):
    with pytest.raises(umbrella.UmbrellaConfigError, match="labelled"):
        umbrella.load_config(_members_file(paths, [_m("team-a"), _m("team-a")]))
    with pytest.raises(umbrella.UmbrellaConfigError, match="http"):
        umbrella.load_config(_members_file(paths, [_m("team-a", "ftp://x")]))


# --- the fan-out -----------------------------------------------------------


def _cfg(paths, labels, timeout=5):
    return umbrella.load_config(_members_file(paths, [_m(l) for l in labels], timeoutSeconds=timeout))


def test_one_failing_member_never_fails_the_read(paths):
    cfg = _cfg(paths, ["ok", "down", "denied", "garbage", "boom"])

    def fetch(member, timeout, label=None):
        if member.label == "ok":
            return _view("ok")
        if member.label == "down":
            raise RegistryError(None, {"message": "cannot reach http://member.invalid"})
        if member.label == "denied":
            raise RegistryError(401, {"code": "bad_signature", "message": "no", "remediation": "ask"})
        if member.label == "garbage":
            return {"hello": "world"}
        raise RuntimeError("unexpected")

    rows = {r["label"]: r for r in umbrella.fan_out(cfg, fetch=fetch)}
    assert [rows[k]["status"] for k in ("ok", "down", "denied", "garbage", "boom")] == [
        "ok", "unreachable", "refused", "unreachable", "unreachable"]
    assert rows["ok"]["hubId"] == "uid-ok" and rows["ok"]["view"]["mine"][0]["title"] == "ok task"
    assert rows["ok"]["fetchedAt"] and rows["ok"]["ageSeconds"] == 0
    assert "view" not in rows["down"] and "view" not in rows["denied"] and "view" not in rows["garbage"]
    assert "malformed" in rows["garbage"]["error"]


def test_a_slow_member_times_out_and_the_rest_still_answer(paths):
    cfg = _cfg(paths, ["slow", "fast"], timeout=0.2)

    def fetch(member, timeout, label=None):
        if member.label == "slow":
            time.sleep(3)
        return _view(member.label)

    started = time.monotonic()
    rows = umbrella.fan_out(cfg, fetch=fetch)
    assert time.monotonic() - started < 2.5
    assert [(r["label"], r["status"]) for r in rows] == [("slow", "unreachable"), ("fast", "ok")]
    assert "no answer within" in rows[0]["error"]


def test_members_are_read_in_parallel(paths):
    cfg = _cfg(paths, ["a", "b", "c"], timeout=5)

    def fetch(member, timeout, label=None):
        time.sleep(0.4)
        return _view(member.label)

    started = time.monotonic()
    rows = umbrella.fan_out(cfg, fetch=fetch)
    assert time.monotonic() - started < 1.0
    assert all(r["status"] == "ok" for r in rows)


def test_nothing_is_written_anywhere(paths, monkeypatch):
    cfg = _cfg(paths, ["a"])
    before = {p: p.stat().st_mtime_ns for p in paths.iterdir()}
    umbrella.view(cfg, umbrella={"hubId": "u", "label": "hub"}, own_lens={"mine": []},
                  fetch=lambda m, t, label=None: _view(m.label))
    after = {p: p.stat().st_mtime_ns for p in paths.iterdir()}
    assert before == after


# --- the route -------------------------------------------------------------


@pytest.fixture()
def client(paths):
    return TestClient(create_app(
        db_path=str(paths / "api.sqlite3"), operator="operator",
        work_store=str(paths / "work.jsonl"), sop_store=str(paths / "sops.jsonl")))


def call(client, actor, path="/views/umbrella", query=""):
    ts = str(int(time.time()))
    headers = {"X-AgentCo-Actor": actor, "X-AgentCo-Timestamp": ts,
               "X-AgentCo-Signature": auth.sign(SECRETS[actor], "GET", path, ts, b"", query=query)}
    return client.get(path + (f"?{query}" if query else ""), headers=headers)


def test_a_hub_with_no_members_file_is_not_an_umbrella(client):
    response = call(client, "dana")
    assert response.status_code == 404 and response.json()["code"] == "not_an_umbrella"


def test_only_declared_viewers_may_read_even_the_operator(client, paths, monkeypatch):
    monkeypatch.setenv(umbrella.MEMBERS_ENV_VAR, str(_members_file(paths, [_m("team-a")])))
    for actor in ("eli", "operator"):
        response = call(client, actor)
        assert response.status_code == 403, actor
        assert response.json()["code"] == "umbrella_viewer_only"


def test_a_declared_viewer_gets_self_and_members(client, paths, monkeypatch):
    monkeypatch.setenv(umbrella.MEMBERS_ENV_VAR, str(_members_file(paths, [_m("team-a"), _m("team-b")])))
    monkeypatch.setattr(umbrella, "view", _bind_fetch(umbrella.view))
    Queue(paths / "work.jsonl").create("Dana's own", assigned_agent="dana")
    body = call(client, "dana").json()
    assert body["state"] == "accepted"
    assert body["umbrella"]["hubId"] and body["self"]["viewer"] == "dana"
    assert [r["title"] for r in body["self"]["mine"]] == ["Dana's own"]
    assert [(m["label"], m["status"]) for m in body["members"]] == [("team-a", "ok"), ("team-b", "ok")]


def _bind_fetch(real):
    def patched(config, **kw):
        kw["fetch"] = lambda m, t, label=None: _view(m.label)
        return real(config, **kw)
    return patched


def test_an_unreachable_member_is_a_row_not_an_error_over_http(client, paths, monkeypatch):
    # No monkeypatching of the fetch: the member URL is a reserved, unroutable name.
    monkeypatch.setenv(umbrella.MEMBERS_ENV_VAR,
                       str(_members_file(paths, [_m("team-a", "http://127.0.0.1:9")], timeoutSeconds=1)))
    response = call(client, "dana")
    assert response.status_code == 200
    assert response.json()["members"][0]["status"] == "unreachable"


def test_the_route_refuses_parameters_and_unsafe_config(client, paths, monkeypatch):
    f = _members_file(paths, [_m("team-a")])
    monkeypatch.setenv(umbrella.MEMBERS_ENV_VAR, str(f))
    assert call(client, "dana", query="agent=eli").status_code == 400
    f.chmod(0o644)
    response = call(client, "dana")
    assert response.status_code == 500 and response.json()["code"] == "umbrella_config_invalid"


def test_the_route_leaves_no_trace_of_member_content(client, paths, monkeypatch):
    monkeypatch.setenv(umbrella.MEMBERS_ENV_VAR, str(_members_file(paths, [_m("team-a")])))
    monkeypatch.setattr(umbrella, "view", _bind_fetch(umbrella.view))
    assert call(client, "dana").status_code == 200
    for p in paths.rglob("*"):
        if p.is_file() and p.name != "members.json":
            assert b"team-a task" not in p.read_bytes(), p.name


def test_cli_text_rendering():
    from agentco.cli import _umbrella_text
    text = _umbrella_text({
        "umbrella": {"label": "org"}, "self": {"askedOfMe": [], "mine": []},
        "members": [{"label": "bu-west", "status": "ok", "ageSeconds": 0, "view": _view("bu-west")},
                    {"label": "bu-east", "status": "refused", "error": "401"}],
    })
    assert "member bu-west: ok" in text and "bu-west task" in text and "member bu-east: refused" in text


# --- who asked (one member credential serves every viewer) -----------------


def test_every_member_read_carries_the_viewer(paths):
    cfg = umbrella.UmbrellaConfig(frozenset({"dana"}),
                                  (umbrella.Member("a", "http://a.invalid", "u", "s"),
                                   umbrella.Member("b", "http://b.invalid", "u", "s")), 5.0)
    seen = []

    def fetch(member, timeout, label=None):
        seen.append(label)
        return _view(member.label)

    umbrella.fan_out(cfg, viewer="dana", fetch=fetch)
    assert seen == ["umbrella/dana", "umbrella/dana"]
    assert umbrella.viewer_label(None) is None
    assert len(umbrella.viewer_label("x" * 200)) == auth.AGENT_LABEL_MAX


def test_the_route_reads_members_as_the_signing_viewer(client, paths, monkeypatch):
    monkeypatch.setenv(umbrella.MEMBERS_ENV_VAR,
                       str(_members_file(paths, [_m("team-a")], viewers=("dana", "eli"))))
    seen = []
    real = umbrella.view

    def patched(config, **kw):
        kw["fetch"] = lambda m, t, label=None: (seen.append(label), _view(m.label))[1]
        return real(config, **kw)

    monkeypatch.setattr(umbrella, "view", patched)
    assert call(client, "eli").status_code == 200
    assert seen == ["umbrella/eli"]


def test_the_client_sends_the_label_header(monkeypatch):
    import urllib.request
    from agentco.publish import Registry
    captured = {}

    class _Resp:
        status = 200
        def read(self): return b'{"state": "accepted"}'
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(request, timeout=None):
        captured.update({k.lower(): v for k, v in request.header_items()})
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    Registry("u", "s", "http://m.invalid", agent_label="umbrella/dana")._call("GET", "/views/me")
    assert captured["x-agentco-agent-label"] == "umbrella/dana"
    captured.clear()
    Registry("u", "s", "http://m.invalid")._call("GET", "/views/me")
    assert "x-agentco-agent-label" not in captured


def test_a_member_records_who_the_umbrella_read_for(client, paths):
    import sqlite3
    ts = str(int(time.time()))
    headers = {"X-AgentCo-Actor": "dana", "X-AgentCo-Timestamp": ts,
               "X-AgentCo-Signature": auth.sign(SECRETS["dana"], "GET", "/views/me", ts, b""),
               "X-AgentCo-Agent-Label": "umbrella/eli"}
    assert client.get("/views/me", headers=headers).status_code == 200
    rows = sqlite3.connect(paths / "api.sqlite3").execute(
        "SELECT actor, agent_label FROM calls WHERE verb = 'view_me'").fetchall()
    assert rows == [("dana", "umbrella/eli")]


def test_a_hubctl_credential_file_is_accepted_as_it_is(paths):
    f = _members_file(paths, [_m("team-a")])
    _write(paths / "team-a.secret", json.dumps({"hub": "team-a", "actor": "viewer-of-umbrella", "secret": "s3"}))
    assert umbrella.load_config(f).members[0].secret == "s3"


def test_a_credential_for_another_actor_is_refused(paths):
    f = _members_file(paths, [_m("team-a")])
    _write(paths / "team-a.secret", json.dumps({"hub": "team-a", "actor": "someone-else", "secret": "s3"}))
    with pytest.raises(umbrella.UmbrellaConfigError, match="credential for 'someone-else'"):
        umbrella.load_config(f)
