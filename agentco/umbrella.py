"""The umbrella read: one hub centralizing the views of its member hubs (ADR 0017).

An umbrella hub is any hub that lists other hubs as members. This module is the
whole of step 1: read each member's `GET /views/me`, signed with a credential
the MEMBER issued for this viewer, label every result with its source and age,
and hand the lot back. Nothing here writes: no file, no database row, no cache.
The result is rendered by the caller and dropped (ADR 0010 section 3).

Fail-closed at every edge. No members file, no read. A members file that other
users can read or write is refused, and so is a secret file that is. A member
that is down, slow, refusing us or answering nonsense becomes ONE row with a
status; it never fails the read of the others.

The fan-out is one hop by construction: it calls `/views/me`, which is a lens
over that hub's own queue and itself fans out to nobody.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from agentco.auth import AGENT_LABEL_MAX
from agentco import views
from agentco.publish import Registry, RegistryError

MEMBERS_ENV_VAR = "AGENTCO_UMBRELLA_MEMBERS"
DEFAULT_TIMEOUT_SECONDS = 5.0
MAX_TIMEOUT_SECONDS = 30.0
MAX_MEMBERS = 50


class UmbrellaConfigError(ValueError):
    """The members file, or a secret it points to, cannot be trusted."""


@dataclass(frozen=True)
class Member:
    label: str
    url: str
    actor: str
    secret: str = ""

    def __repr__(self) -> str:  # never print a credential, even by accident
        return f"Member(label={self.label!r}, url={self.url!r}, actor={self.actor!r})"


@dataclass(frozen=True)
class UmbrellaConfig:
    viewers: frozenset[str]
    members: tuple[Member, ...]
    timeout: float = DEFAULT_TIMEOUT_SECONDS


def _private_file(path: Path, what: str) -> str:
    try:
        mode = path.stat().st_mode
    except OSError as exc:
        raise UmbrellaConfigError(f"cannot read {what} {path.name!r}: {exc.strerror}") from exc
    if not stat.S_ISREG(mode):
        raise UmbrellaConfigError(f"{what} {path.name!r} is not a regular file")
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise UmbrellaConfigError(
            f"{what} {path.name!r} is readable or writable by other users "
            f"(mode {stat.S_IMODE(mode):04o}); run `chmod 600` on it"
        )
    return path.read_text(encoding="utf-8")


def _secret_from(text: str, label: str, actor: str) -> str:
    """The secret in a member's secret file: the bare secret, or the credential
    JSON `hubctl add-actor` prints (`{"hub", "actor", "secret"}`), so the file the
    member handed over can be used as it is. A credential minted for a different
    actor is refused rather than sent under the wrong name."""
    text = text.strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise UmbrellaConfigError(f"secret file of member {label!r} is not valid JSON") from exc
        if not isinstance(data, dict) or not isinstance(data.get("secret"), str):
            raise UmbrellaConfigError(f"secret file of member {label!r} has no \"secret\"")
        named = data.get("actor")
        if named is not None and named != actor:
            raise UmbrellaConfigError(
                f"secret file of member {label!r} is a credential for {named!r}, not {actor!r}")
        text = data["secret"].strip()
    if not text:
        raise UmbrellaConfigError(f"secret file of member {label!r} is empty")
    return text


def load_config(path: Optional[str | Path] = None) -> Optional[UmbrellaConfig]:
    """The umbrella's declaration, or None when this hub declares none.

    `None` is not an error: it is the fail-closed default, and the route
    answers it with a refusal. A file that EXISTS but is unsafe or malformed
    raises, because silently serving a half-read declaration is worse.
    """
    target = path or os.environ.get(MEMBERS_ENV_VAR)
    if not target:
        return None
    p = Path(target)
    try:
        data = json.loads(_private_file(p, "members file"))
    except json.JSONDecodeError as exc:
        raise UmbrellaConfigError(f"members file is not JSON: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise UmbrellaConfigError("members file must be a JSON object")

    viewers = data.get("viewers")
    if not isinstance(viewers, list) or not viewers or not all(isinstance(v, str) and v for v in viewers):
        raise UmbrellaConfigError('"viewers" must be a non-empty list of actor names')
    raw_members = data.get("members")
    if not isinstance(raw_members, list):
        raise UmbrellaConfigError('"members" must be a list')
    if len(raw_members) > MAX_MEMBERS:
        raise UmbrellaConfigError(f"more than {MAX_MEMBERS} members; split the umbrella")
    timeout = data.get("timeoutSeconds", DEFAULT_TIMEOUT_SECONDS)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 < timeout <= MAX_TIMEOUT_SECONDS:
        raise UmbrellaConfigError(f'"timeoutSeconds" must be above 0 and at most {MAX_TIMEOUT_SECONDS:g}')

    members: list[Member] = []
    seen: set[str] = set()
    for i, raw in enumerate(raw_members):
        if not isinstance(raw, dict):
            raise UmbrellaConfigError(f"member {i} must be an object")
        if "secret" in raw:
            raise UmbrellaConfigError(
                f"member {i} carries an inline secret; point to it with \"secret_file\" instead"
            )
        fields = {k: raw.get(k) for k in ("label", "url", "actor", "secret_file")}
        bad = [k for k, v in fields.items() if not isinstance(v, str) or not v]
        if bad:
            raise UmbrellaConfigError(f"member {i} is missing {', '.join(bad)}")
        label, url, actor, secret_file = (str(fields[k]) for k in ("label", "url", "actor", "secret_file"))
        if label in seen:
            raise UmbrellaConfigError(f"two members are labelled {label!r}")
        seen.add(label)
        if not url.startswith(("http://", "https://")):
            raise UmbrellaConfigError(f"member {label!r}: url must be http(s)")
        secret_path = Path(secret_file)
        if not secret_path.is_absolute():
            secret_path = p.parent / secret_path
        secret = _secret_from(_private_file(secret_path, f"secret file of member {label!r}"), label, actor)
        members.append(Member(label, url, actor, secret))
    return UmbrellaConfig(frozenset(viewers), tuple(members), float(timeout))


Fetch = Callable[[Member, float, Optional[str]], dict]

#: Prefix of the label an umbrella sends with each member read.
VIEWER_LABEL_PREFIX = "umbrella/"


def viewer_label(viewer: Optional[str]) -> Optional[str]:
    """The label a member records for a read made on `viewer`'s behalf.

    One credential per member serves every viewer, so without this the member's
    call log would say only "the umbrella read me". The label names who asked.
    It is self-reported, as every agent label is: the member can trust it as far
    as it trusts the umbrella that holds its credential, and no further.
    """
    if not viewer:
        return None
    return (VIEWER_LABEL_PREFIX + viewer)[:AGENT_LABEL_MAX]


def _fetch_live(member: Member, timeout: float, label: Optional[str] = None) -> dict:
    # `timeout` bounds each socket operation, not the whole call; `fan_out`
    # bounds the whole call separately.
    registry = Registry(member.actor, member.secret, member.url,
                        timeout=max(1, int(timeout + 0.999)), agent_label=label)
    return registry._call("GET", "/views/me")


def _short(exc: BaseException) -> str:
    return str(exc)[:300]


def _read_one(member: Member, fetch: Fetch, timeout: float, now: Callable[[], datetime],
              label: Optional[str] = None,
              project: Optional[Callable[[dict], Optional[dict]]] = None) -> dict:
    row: dict = {"label": member.label}
    try:
        body = fetch(member, timeout, label)
    except RegistryError as exc:
        refused = exc.status in (401, 403)
        row.update(status="refused" if refused else "unreachable", error=_short(exc))
        return row
    except Exception as exc:  # a member must never fail the whole read
        row.update(status="unreachable", error=_short(exc))
        return row
    if not isinstance(body, dict) or body.get("state") != "accepted" or not isinstance(body.get("hubId"), str):
        row.update(status="unreachable", error="malformed response: not a view body")
        return row
    shown = {k: v for k, v in body.items() if k != "state"}
    if project is not None:
        shown = project(shown)  # type: ignore[assignment]
        if shown is None:
            row.update(status="unreachable", error="malformed response: not a ritual body")
            return row
    row.update(
        hubId=body["hubId"],
        status="ok",
        fetchedAt=now().isoformat(),
        ageSeconds=0,
        view=shown,
    )
    return row


def fan_out(
    config: UmbrellaConfig,
    *,
    viewer: Optional[str] = None,
    fetch: Fetch = _fetch_live,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    project: Optional[Callable[[dict], Optional[dict]]] = None,
) -> list[dict]:
    """Read every member in parallel. Order follows the declaration.

    Each member also has an overall deadline (the per-member timeout plus a
    little), because a socket timeout does not bound a peer that drips bytes.
    A thread that overruns is abandoned, not killed; its result is discarded.
    """
    if not config.members:
        return []
    pool = ThreadPoolExecutor(max_workers=min(len(config.members), 16), thread_name_prefix="umbrella")
    started = time.monotonic()
    deadline = config.timeout + 1.0
    label = viewer_label(viewer)
    futures = [pool.submit(_read_one, m, fetch, config.timeout, now, label, project) for m in config.members]
    rows: list[dict] = []
    try:
        for member, future in zip(config.members, futures):
            left = max(0.0, deadline - (time.monotonic() - started))
            try:
                rows.append(future.result(timeout=left))
            except FutureTimeout:
                rows.append({
                    "label": member.label,
                    "status": "unreachable",
                    "error": f"no answer within {config.timeout:g}s",
                })
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return rows


def view(
    config: UmbrellaConfig,
    *,
    umbrella: dict,
    own_lens: dict,
    viewer: Optional[str] = None,
    fetch: Fetch = _fetch_live,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> dict:
    """The whole picture for one viewer: this hub's own lens and every member's."""
    return {
        "umbrella": umbrella,
        "self": own_lens,
        "members": fan_out(config, viewer=viewer, fetch=fetch, now=now),
    }



# --- the ritual read (ADR 0018) ------------------------------------------------
#
# The same fan-out as `view`, pointed at each member's `GET /views/ritual`. The one
# thing a member is told is the window (`since`) and who asked (the viewer label);
# nothing a member returns is ever passed to another member, because every call
# is built from the member's own entry and the window alone.


def _ritual_fetch(since_iso: str) -> Fetch:
    query = "?since=" + urllib.parse.quote(since_iso, safe="")

    def fetch(member: Member, timeout: float, label: Optional[str] = None) -> dict:
        registry = Registry(member.actor, member.secret, member.url,
                            timeout=max(1, int(timeout + 0.999)), agent_label=label)
        return registry._call("GET", "/views/ritual", query=query)

    return fetch


def ritual_view(
    config: UmbrellaConfig,
    *,
    umbrella: dict,
    own_ritual: dict,
    since: str,
    viewer: Optional[str] = None,
    fetch: Optional[Fetch] = None,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> dict:
    """The ritual picture for one viewer: this hub's own ritual and every member's, live.

    Each member answer is rebuilt from a whitelist (`views.scrub_ritual`) before it
    is kept in the row, so a member that returns more than the contract allows
    cannot make the umbrella carry a body.
    """
    return {
        "umbrella": umbrella,
        "since": since,
        "self": own_ritual,
        "members": fan_out(config, viewer=viewer, fetch=fetch or _ritual_fetch(since), now=now,
                           project=views.scrub_ritual),
    }


def _one_line(value: object, limit: int = views.TITLE_MAX) -> str:
    return views._flat(value if isinstance(value, str) else str(value), limit)


def _age(seconds: object) -> str:
    n = seconds if isinstance(seconds, int) and not isinstance(seconds, bool) else 0
    if n >= 86400:
        return f"{n // 86400}d"
    if n >= 3600:
        return f"{n // 3600}h"
    return f"{max(n, 0) // 60}m"


def _decision_lines(d: dict) -> list[str]:
    head = f"- **{_one_line(d.get('title'))}** ({_one_line(d.get('status'), 30)}, {_age(d.get('ageSeconds'))})"
    lines = [head]
    if d.get("summary"):
        lines.append(f"  - Summary: {_one_line(d['summary'], views.SUMMARY_MAX)}")
    options = d.get("options") or []
    if options:
        lines.append("  - Options:")
    for n, o in enumerate(options, 1):
        parts = [f"{n}. {_one_line(o.get('label'), views.LABEL_MAX)}"]
        for name, key in (("Pros", "pros"), ("Cons", "cons")):
            pts = [_one_line(p, views.POINT_MAX) for p in o.get(key) or []]
            parts.append(f"{name}: {'; '.join(pts) if pts else '-'}")
        lines.append("    " + " | ".join(parts))
    return lines


def _group_lines(ritual_body: dict) -> list[str]:
    counts = ritual_body.get("counts") or {}
    openp = ritual_body.get("open") or {}
    decisions = ritual_body.get("needsDecision") or []
    decision_ids = {d.get("id") for d in decisions}
    done = ritual_body.get("done") or []
    lines = [f"### Needs your decision ({len(decisions)})"]
    for d in decisions:
        lines += _decision_lines(d)
    if not decisions:
        lines.append("(none)")
    lines += ["", f"### Done since ({len(done)})"]
    for r in done:
        word = "done" if r.get("status") == "done" else "declined"
        lines.append(f"- {_one_line(r.get('title'))} ({word}, {_one_line(r.get('closedAt'), 40)})")
    if not done:
        lines.append("(none)")
    # A decision is listed once, under its own heading, not again as open work.
    rows = [("asked of you", r) for r in openp.get("askedOfMe") or []] + \
           [("yours", r) for r in openp.get("mine") or []]
    rows = [(k, r) for k, r in rows if r.get("id") not in decision_ids]
    lines += ["", f"### Open ({len(rows)})"]
    for kind, r in rows:
        lines.append(f"- [{kind}] {_one_line(r.get('title'))} "
                     f"({_one_line(r.get('status'), 30)}, {_age(r.get('ageSeconds'))})")
    if not rows:
        lines.append("(none)")
    def n(key: str) -> int:
        v = counts.get(key)
        return v if isinstance(v, int) and not isinstance(v, bool) else 0

    lines += ["", "### Counts",
              f"open {n('open')} (asked of you {n('askedOfMe')}, yours {n('mine')}) | "
              f"decisions {n('needsDecision')} | done {n('done')} | declined {n('declined')}"]
    return lines


def render_ritual_markdown(body: dict) -> str:
    """ONE concatenated summary, grouped by member. Only whitelisted fields are printed,
    each flattened to one line, so member text cannot open a heading or a list."""
    head = body.get("umbrella") or {}
    out = [f"# Umbrella ritual since {_one_line(body.get('since'), 40)}", ""]
    own = body.get("self")
    if isinstance(own, dict) and own:
        out += [f"## {_one_line(head.get('label') or 'this hub', views.LABEL_MAX)} (this hub)", ""]
        out += _group_lines(own) + [""]
    for m in body.get("members") or []:
        label = _one_line(m.get("label"), views.LABEL_MAX)
        if m.get("status") != "ok":
            err = f": {_one_line(m['error'], 200)}" if m.get("error") else ""
            out += [f"## {label}", "", f"Member {m.get('status')}{err}. Nothing is known about it from this read.", ""]
            continue
        out += [f"## {label}", ""] + _group_lines(m.get("view") or {}) + [""]
    return "\n".join(out).rstrip() + "\n"


# --- sending a decision down (ADR 0019 section 2) --------------------------

#: What an umbrella may send down. A decision waits for a person; a task is work for
#: whoever it is assigned to. Both are ordinary work items on the member.
FILE_KINDS = ("decision", "task")
MAX_BODY_CHARS = 20_000

Send = Callable[[Member, dict, Optional[str]], dict]


def _send_live(member: Member, body: dict, label: Optional[str] = None) -> dict:
    registry = Registry(member.actor, member.secret, member.url, agent_label=label)
    return registry.work_create(**body)


def file_to_member(
    config: UmbrellaConfig,
    member_label: str,
    title: str,
    *,
    viewer: str,
    kind: str = "decision",
    assign: Optional[str] = None,
    body: Optional[str] = None,
    natural_key: Optional[str] = None,
    send: Optional[Send] = None,
) -> dict:
    """File one work item on a member hub, signed with the credential THAT member issued.

    This is the "decision down" path. It reaches the member by an ordinary
    `POST /work`, so everything the member enforces about filing applies to it
    exactly as to any other credential: its route allowlist, its scope, its
    natural-key rule. The umbrella gains no verb it did not already hold.

    Fail closed: the viewer must be listed in the members file, the member must
    exist, and the kind must be one an umbrella may send. The item is filed
    unassigned unless `assign` names who it is for, and carries `origin:
    umbrella` and the viewer, so the member can see where it came from. The
    natural key is derived from the content, so sending the same decision twice
    is one item, not two.
    """
    if viewer not in config.viewers:
        raise UmbrellaConfigError(f"{viewer!r} is not a viewer of this umbrella; the members file lists who may act for it")
    member = next((m for m in config.members if m.label == member_label), None)
    if member is None:
        known = ", ".join(m.label for m in config.members) or "none"
        raise UmbrellaConfigError(f"no member labelled {member_label!r} (members: {known})")
    if kind not in FILE_KINDS:
        raise ValueError(f"kind must be one of {', '.join(FILE_KINDS)}, got {kind!r}")
    if not title.strip():
        raise ValueError("a work item needs a title")
    if body is not None and len(body) > MAX_BODY_CHARS:
        raise ValueError(f"the body is {len(body)} characters; keep it under {MAX_BODY_CHARS} and point to the rest")
    digest = hashlib.sha256(f"{member_label}\n{kind}\n{title}\n{body or ''}".encode()).hexdigest()[:16]
    metadata: dict = {"work_kind": kind, "origin": "umbrella", "umbrella_viewer": viewer}
    if body:
        metadata["description"] = body
    payload: dict = {"title": title.strip(), "naturalKey": natural_key or f"umbrella:{digest}", "metadata": metadata}
    if assign:
        payload["assignedAgent"] = assign
    return (send or _send_live)(member, payload, viewer_label(viewer))
