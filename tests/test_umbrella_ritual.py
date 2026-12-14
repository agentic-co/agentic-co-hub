"""`GET /views/umbrella/ritual` and `agentco umbrella ritual` (ADR 0018).

What would fail if the feature were dishonest: one member's material reaching
another member; a body or unknown key from a member getting through the scrub;
an unreachable or refusing member vanishing from the summary instead of showing
as such; a stranger (not a declared viewer) getting the picture; anything kept
after the read; a rendered summary that lets member text open a new heading.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentco import auth, umbrella
from agentco.app import create_app
from agentco.publish import RegistryError
from agentco.work import Queue

from tests.test_umbrella import SECRETS, _m, _members_file, _write  # noqa: F401  (shared fixtures)

SINCE = "2026-12-13T08:00:00+00:00"


def _ritual(hub: str, **over) -> dict:
    body = {
        "state": "accepted", "hubId": f"uid-{hub}", "label": hub, "viewer": "viewer-of-umbrella",
        "since": SINCE,
        "open": {"askedOfMe": [{"id": "g1", "ref": "verify:x:0", "title": f"{hub} gate", "status": "pending",
                                "ageSeconds": 7200}],
                 "mine": [{"id": "m1", "ref": "m1", "title": f"{hub} open task", "status": "in_progress",
                           "ageSeconds": 90000}]},
        "needsDecision": [{"id": "d1", "ref": "d1", "title": f"{hub} pick a vendor", "status": "pending",
                           "ageSeconds": 3600, "summary": f"{hub} needs a vendor",
                           "options": [{"label": "Vendor A", "pros": ["cheap"], "cons": ["slow"]},
                                       {"label": "Vendor B", "pros": ["fast", "supported"], "cons": []}]}],
        "done": [{"id": "x1", "ref": "x1", "title": f"{hub} shipped", "status": "done",
                  "closedAt": "2026-12-13T15:00:00+00:00"}],
        "counts": {"open": 2, "askedOfMe": 1, "mine": 1, "needsDecision": 1, "done": 1, "declined": 0},
    }
    body.update(over)
    return body


@pytest.fixture()
def paths(tmp_path, monkeypatch):
    keys = _write(tmp_path / "keys.json", json.dumps(SECRETS))
    monkeypatch.setenv(auth.KEYS_ENV_VAR, str(keys))
    monkeypatch.delenv(umbrella.MEMBERS_ENV_VAR, raising=False)
    return tmp_path


def _cfg(paths, labels, timeout=5):
    cfg = umbrella.load_config(_members_file(paths, [_m(x) for x in labels], timeoutSeconds=timeout))
    assert cfg is not None
    return cfg


def _run(cfg, fetch):
    return umbrella.ritual_view(cfg, umbrella={"hubId": "u", "label": "personal"},
                                own_ritual=_ritual("personal"), since=SINCE, viewer="dana", fetch=fetch)


# --- the fan-out -------------------------------------------------------------

def test_every_member_is_read_with_only_the_window_and_its_own_credential(paths):
    cfg = _cfg(paths, ["team-a", "team-b"])
    seen = []

    def fetch(member, timeout, label):
        seen.append((member.label, member.secret, label))
        return _ritual(member.label)

    body = _run(cfg, fetch)
    assert [(m["label"], m["status"]) for m in body["members"]] == [("team-a", "ok"), ("team-b", "ok")]
    # one call per member, with that member's own secret and the viewer label, nothing of the other's
    assert sorted(seen) == [("team-a", "team-a-secret", "umbrella/dana"), ("team-b", "team-b-secret", "umbrella/dana")]
    assert "team-b" not in json.dumps(body["members"][0]) and "team-a" not in json.dumps(body["members"][1])


def test_the_live_fetch_asks_the_member_for_the_ritual_with_since(paths, monkeypatch):
    calls = []

    class FakeRegistry:
        def __init__(self, actor, secret, url, timeout=0, agent_label=None):
            calls.append(("init", actor, url, agent_label))

        def _call(self, method, path, body=None, query=""):
            calls.append((method, path, query))
            return _ritual("team-a")

    monkeypatch.setattr(umbrella, "Registry", FakeRegistry)
    cfg = _cfg(paths, ["team-a"])
    row = umbrella.ritual_view(cfg, umbrella={}, own_ritual={}, since="2026-12-13T08:00:00+00:00",
                               viewer="dana")["members"][0]
    assert row["status"] == "ok"
    assert ("GET", "/views/ritual", "?since=2026-12-13T08%3A00%3A00%2B00%3A00") in calls


def test_unreachable_and_refusing_members_are_rows_and_the_rest_still_answer(paths):
    cfg = _cfg(paths, ["up", "down", "refused", "junk"])

    def fetch(member, timeout, label):
        if member.label == "down":
            raise RegistryError(None, {"message": "cannot reach member"})
        if member.label == "refused":
            raise RegistryError(403, {"code": "no", "message": "not allowed", "remediation": "ask"})
        if member.label == "junk":
            return {"state": "accepted", "hubId": "u", "nothing": "useful"}
        return _ritual("up")

    rows = {m["label"]: m for m in _run(cfg, fetch)["members"]}
    assert [rows[k]["status"] for k in ("up", "down", "refused", "junk")] == [
        "ok", "unreachable", "refused", "unreachable"]
    assert "error" in rows["down"] and "view" not in rows["down"]


def test_a_member_body_is_scrubbed_to_the_whitelist(paths):
    cfg = _cfg(paths, ["team-a"])
    dirty = _ritual("team-a", secretKey="RAW", result="RAW")
    dirty["open"]["mine"][0]["body"] = "RAW BODY"
    dirty["needsDecision"][0]["options"][0]["notes"] = "RAW"
    dirty["done"][0]["result"] = "RAW"
    body = _run(cfg, lambda m, t, l: dirty)
    assert "RAW" not in json.dumps(body["members"][0]["view"])


def test_nothing_is_written_anywhere(paths):
    cfg = _cfg(paths, ["team-a"])
    before = {p: p.read_bytes() for p in paths.rglob("*") if p.is_file()}
    _run(cfg, lambda m, t, l: _ritual(m.label))
    after = {p: p.read_bytes() for p in paths.rglob("*") if p.is_file()}
    assert before == after


# --- the route ---------------------------------------------------------------

@pytest.fixture()
def client(paths):
    return TestClient(create_app(
        db_path=str(paths / "api.sqlite3"), operator="operator",
        work_store=str(paths / "work.jsonl"), sop_store=str(paths / "sops.jsonl")))


def call(client, actor, query=""):
    path = "/views/umbrella/ritual"
    ts = str(int(time.time()))
    headers = {"X-AgentCo-Actor": actor, "X-AgentCo-Timestamp": ts,
               "X-AgentCo-Signature": auth.sign(SECRETS[actor], "GET", path, ts, b"", query=query)}
    return client.get(path + (f"?{query}" if query else ""), headers=headers)


def _patch(monkeypatch, fetch=None):
    real = umbrella.ritual_view

    def patched(config, **kw):
        kw["fetch"] = fetch or (lambda m, t, label=None: _ritual(m.label))
        return real(config, **kw)

    monkeypatch.setattr(umbrella, "ritual_view", patched)


def test_the_route_gives_self_and_members_for_a_declared_viewer(client, paths, monkeypatch):
    monkeypatch.setenv(umbrella.MEMBERS_ENV_VAR, str(_members_file(paths, [_m("team-a"), _m("team-b")])))
    _patch(monkeypatch)
    Queue(paths / "work.jsonl").create("Dana's own", assigned_agent="dana")
    body = call(client, "dana", "since=2026-12-13T08:00:00Z").json()
    assert body["state"] == "accepted" and body["since"].startswith("2026-12-13T08:00:00")
    assert body["self"]["viewer"] == "dana"
    assert [t["title"] for t in body["self"]["open"]["mine"]] == ["Dana's own"]
    assert [(m["label"], m["status"]) for m in body["members"]] == [("team-a", "ok"), ("team-b", "ok")]


def test_the_route_is_fail_closed(client, paths, monkeypatch):
    since = "since=2026-12-13T08:00:00Z"
    assert call(client, "dana", since).json()["code"] == "not_an_umbrella"
    f = _members_file(paths, [_m("team-a")])
    monkeypatch.setenv(umbrella.MEMBERS_ENV_VAR, str(f))
    for actor in ("eli", "operator"):
        r = call(client, actor, since)
        assert r.status_code == 403 and r.json()["code"] == "umbrella_viewer_only"
    assert call(client, "dana").json()["code"] == "ritual_since_invalid"
    assert call(client, "dana", since + "&x=1").json()["code"] == "view_takes_no_parameter"
    f.chmod(0o644)
    assert call(client, "dana", since).json()["code"] == "umbrella_config_invalid"


def test_the_umbrella_never_forwards_one_members_material_to_another(client, paths, monkeypatch):
    monkeypatch.setenv(umbrella.MEMBERS_ENV_VAR, str(_members_file(paths, [_m("team-a"), _m("team-b")])))
    sent = {}

    def fetch(member, timeout, label=None):
        sent[member.label] = (member.label, label)
        return _ritual(member.label)

    _patch(monkeypatch, fetch)
    assert call(client, "dana", "since=2026-12-13T08:00:00Z").status_code == 200
    assert sent == {"team-a": ("team-a", "umbrella/dana"), "team-b": ("team-b", "umbrella/dana")}


# --- the markdown ------------------------------------------------------------

def _body(paths, extra=None):
    cfg = _cfg(paths, ["team-a", "team-b", "team-c"])

    def fetch(member, timeout, label):
        if member.label == "team-b":
            raise RegistryError(None, {"message": "cannot reach member"})
        if member.label == "team-c":
            raise RegistryError(403, {"code": "no", "message": "forbidden", "remediation": "ask"})
        return _ritual("team-a", **(extra or {}))

    return _run(cfg, fetch)


def test_markdown_groups_by_member_with_all_sections(paths):
    text = umbrella.render_ritual_markdown(_body(paths))
    assert text.startswith("# Umbrella ritual")
    for needle in ("## personal", "## team-a", "## team-b", "## team-c"):
        assert needle in text
    a = text[text.index("## team-a"):text.index("## team-b")]
    order = [a.index(h) for h in ("### Needs your decision", "### Done since", "### Open", "### Counts")]
    assert order == sorted(order)
    assert "team-a pick a vendor" in a and "team-a needs a vendor" in a
    assert "Vendor A" in a and "Pros: cheap" in a and "Cons: slow" in a
    assert "Vendor B" in a and "Pros: fast; supported" in a
    assert "team-a shipped" in a and "team-a open task" in a and "team-a gate" in a
    assert "decisions 1" in a and "done 1" in a
    assert "unreachable" in text[text.index("## team-b"):text.index("## team-c")]
    assert "refused" in text[text.index("## team-c"):]


def test_markdown_member_text_cannot_open_a_heading_or_a_line(paths):
    evil = _ritual("team-a")
    evil["needsDecision"][0]["title"] = "ok\n## Forged heading"
    evil["needsDecision"][0]["summary"] = "line1\n\n### Needs your decision\n- fake"
    text = umbrella.render_ritual_markdown(_body(paths, {
        "needsDecision": evil["needsDecision"]}))
    assert "\n## Forged heading" not in text
    assert "\n### Needs your decision\n- fake" not in text


def test_markdown_empty_sections_say_so(paths):
    cfg = _cfg(paths, ["team-a"])
    quiet = _ritual("team-a", needsDecision=[], done=[], open={"askedOfMe": [], "mine": []},
                    counts={"open": 0, "askedOfMe": 0, "mine": 0, "needsDecision": 0, "done": 0, "declined": 0})
    text = umbrella.render_ritual_markdown(_run(cfg, lambda m, t, l: quiet))
    a = text[text.index("## team-a"):]
    assert a.count("(none)") == 3


# --- the CLI -----------------------------------------------------------------

def _cli(monkeypatch, capsys, argv, body):
    from agentco import cli

    seen = {}

    class FakeRegistry:
        def __init__(self, *a, **k):
            pass

        def _call(self, method, path, body_=None, query=""):
            seen["call"] = (method, path, query)
            return body

    monkeypatch.setattr(cli, "Registry", FakeRegistry)
    for k, v in (("AGENTCO_ACTOR", "dana"), ("AGENTCO_SECRET", "s"), ("AGENTCO_URL", "http://hub.invalid")):
        monkeypatch.setenv(k, v)
    code = cli.main(argv)
    return code, capsys.readouterr(), seen


def test_cli_markdown_is_the_default_and_passes_since(monkeypatch, capsys, paths):
    body = {"state": "accepted", **_body(paths)}
    code, out, seen = _cli(monkeypatch, capsys, ["umbrella", "ritual", "--since", "2026-12-13T08:00:00Z"], body)
    assert code == 0 and out.out.startswith("# Umbrella ritual")
    assert seen["call"][:2] == ("GET", "/views/umbrella/ritual")
    assert seen["call"][2].startswith("?since=2026-12-13T08%3A00%3A00")


def test_cli_json_and_since_hours(monkeypatch, capsys, paths):
    body = {"state": "accepted", **_body(paths)}
    code, out, seen = _cli(monkeypatch, capsys, ["umbrella", "ritual", "--since-hours", "12", "--json"], body)
    assert code == 0 and json.loads(out.out)["members"][0]["label"] == "team-a"
    since = datetime.fromisoformat(__import__("urllib.parse").parse.unquote(seen["call"][2][len("?since="):]))
    assert 11.9 * 3600 < (datetime.now(timezone.utc) - since).total_seconds() < 12.1 * 3600


def test_cli_refuses_a_bad_or_double_since(monkeypatch, capsys, paths):
    body = {"state": "accepted", **_body(paths)}
    assert _cli(monkeypatch, capsys, ["umbrella", "ritual", "--since", "soon"], body)[0] == 2
    assert _cli(monkeypatch, capsys, ["umbrella", "ritual", "--since", "2026-12-13T00:00:00Z",
                                      "--since-hours", "3"], body)[0] == 2
