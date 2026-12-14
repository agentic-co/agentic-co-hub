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

import json
import os
import stat
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from agentco.auth import AGENT_LABEL_MAX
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
              label: Optional[str] = None) -> dict:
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
        row.update(status="unreachable", error="malformed response: not a /views/me body")
        return row
    row.update(
        hubId=body["hubId"],
        status="ok",
        fetchedAt=now().isoformat(),
        ageSeconds=0,
        view={k: v for k, v in body.items() if k != "state"},
    )
    return row


def fan_out(
    config: UmbrellaConfig,
    *,
    viewer: Optional[str] = None,
    fetch: Fetch = _fetch_live,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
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
    futures = [pool.submit(_read_one, m, fetch, config.timeout, now, label) for m in config.members]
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
