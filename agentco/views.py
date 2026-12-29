"""`GET /views/me` — the signer's lens on this hub (docs/decisions/0010).

One projection for every level. A person, a UI, the harness switchboard and an
MCP tool all read the same shape, so no level needs a reader of its own that
re-implements the wall. Who the view is FOR is the signature, never a query
parameter — the rule `authz.read_agent` already applies to a ready read
(ADR 0008 §6). A lens that took `?agent=` would be the unfiltered `GET /work`
again under another name.

Two panels today, both pure projections over the queue (no new store):

  * **askedOfMe** — open verification vehicles assigned to the signer: the
    gates waiting on them. This is the list the switchboard renders as
    `{label, ref, title, ageSeconds}` (ADR 0008 §1); the label is the
    partition's, never the hub's, so it is not here.
  * **mine** — open work assigned to the signer that is not a vehicle.

Terminal items are left out: a lens answers "what is mine to do", and a done
item is not. Rows are ordered oldest first, because the oldest open item is
the one most likely to be stranded, and that is the one a person should see
first. Notices and memory panels are later steps of 0010 §6.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from agentco import verifiers
from agentco.work import ANSWER_MAX_CHARS, TERMINAL, Queue, WorkItem, WorkStatus, _parse


def _age_seconds(item: WorkItem, at: datetime) -> int:
    created = _parse(item.created_at)
    if created is None:
        return 0
    return max(0, int((at - created).total_seconds()))


#: Answers a view row carries, newest last. The item itself holds them all.
ANSWERS_SHOWN = 10


def _answers(value: object) -> list[dict]:
    """`metadata.answers` rebuilt from the whitelist, each text on one line."""
    out = []
    for raw in value if isinstance(value, list) else []:
        if not isinstance(raw, dict):
            continue
        option = raw.get("option")
        out.append({"text": _flat(raw.get("text"), ANSWER_MAX_CHARS),
                    "option": _flat(option, LABEL_MAX) if isinstance(option, str) else None,
                    "by": _flat(raw.get("by"), LABEL_MAX), "at": _flat(raw.get("at"), SINCE_MAX_CHARS)})
    return out[-ANSWERS_SHOWN:]


def _answered(answers: object, at: object) -> dict:
    return {"answers": _answers(answers),
            "answeredAt": _flat(at, SINCE_MAX_CHARS) if isinstance(at, str) else None}


def _answered_item(item: WorkItem) -> dict:
    meta = item.metadata if isinstance(item.metadata, dict) else {}
    return _answered(meta.get("answers"), meta.get("answered_at"))


def _row(item: WorkItem, at: datetime) -> dict:
    return {
        "id": item.id,
        # The vehicle key for a gate (`verify:<item>:<attempt>`), else the
        # item's own natural key, else its id: what a caller can hand back.
        "ref": item.natural_key or item.id,
        "title": item.title,
        "status": item.status.value,
        "ageSeconds": _age_seconds(item, at),
        **_answered_item(item),
    }


def lens(queue: Queue, *, viewer: str, now: Optional[datetime] = None) -> dict:
    """The signer's open items on this hub, split into the two panels.

    `viewer` is the authenticated actor. It is never widened to an owner's
    other actors here: a person who signs with one key per partition sees
    each partition's lens from that partition, which is 0008's design.
    """
    at = now or datetime.now(timezone.utc)
    asked: list[WorkItem] = []
    mine: list[WorkItem] = []
    for item in queue.list():
        if item.assigned_agent != viewer or item.status in TERMINAL:
            continue
        (asked if verifiers.is_vehicle(item) else mine).append(item)

    def rows(items: list[WorkItem]) -> list[dict]:
        return [_row(i, at) for i in sorted(items, key=lambda i: _age_seconds(i, at), reverse=True)]

    return {"viewer": viewer, "askedOfMe": rows(asked), "mine": rows(mine)}


# --- the ritual lens (ADR 0018) ---------------------------------------------
#
# `GET /views/ritual?since=` is a SIBLING of `lens`, not a widening of it: 0010
# forbids `/views/me` taking parameters. It adds exactly two things the open-only
# lens cannot say, items closed inside a window and the decisions waiting on the
# signer, and it carries no free text beyond the title and two metadata fields
# (`summary`, `options`). Every string is flattened and capped, so a ritual that
# renders it, or an umbrella that concatenates it, never holds a body.

TITLE_MAX = 200
SUMMARY_MAX = 500
LABEL_MAX = 80
POINT_MAX = 200
OPTIONS_MAX = 5
POINTS_MAX = 5
DONE_MAX = 200
SINCE_MAX_CHARS = 64

#: `metadata.kind` value, or a `metadata.tags` entry, that marks an item as a decision.
DECISION_KINDS = frozenset({"decision"})
DECISION_TAGS = frozenset({"decision", "needs-decision"})


def parse_since(raw: Optional[str]) -> datetime:
    """An ISO 8601 instant, as UTC. A naive value is read as UTC; nothing else is guessed."""
    if not isinstance(raw, str) or not raw.strip() or len(raw) > SINCE_MAX_CHARS:
        raise ValueError("since must be an ISO 8601 timestamp, e.g. 2026-12-14T04:00:00Z")
    text = raw.strip()
    if text[-1] in "zZ":
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("since must be an ISO 8601 timestamp, e.g. 2026-12-14T04:00:00Z") from exc
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _flat(value: object, limit: int) -> str:
    """One line, capped. Whitespace (newlines included) collapses, so a value cannot open a new line."""
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _points(value: object) -> list[str]:
    raw = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    out = [_flat(v, POINT_MAX) for v in raw if isinstance(v, str)]
    return [p for p in out if p][:POINTS_MAX]


def _options(value: object) -> list[dict]:
    out: list[dict] = []
    for raw in value if isinstance(value, list) else []:
        if not isinstance(raw, dict):
            continue
        label = _flat(raw.get("label"), LABEL_MAX)
        if label:
            out.append({"label": label, "pros": _points(raw.get("pros")), "cons": _points(raw.get("cons"))})
    return out[:OPTIONS_MAX]


def is_decision(item: WorkItem) -> bool:
    meta = item.metadata if isinstance(item.metadata, dict) else {}
    tags = meta.get("tags")
    # `work_kind` is what the runtime's work sync and `umbrella file` stamp (ADR 0019); `kind` is
    # the ritual convention (ADR 0018). Both mark a decision, so neither writer has to know the other.
    return meta.get("kind") in DECISION_KINDS or meta.get("work_kind") in DECISION_KINDS or (
        isinstance(tags, list) and any(t in DECISION_TAGS for t in tags if isinstance(t, str)))


def _ritual_row(row: dict) -> dict:
    return {**row, "title": _flat(row["title"], TITLE_MAX)}


def _decision_row(item: WorkItem, at: datetime) -> dict:
    meta = item.metadata if isinstance(item.metadata, dict) else {}
    return {**_ritual_row(_row(item, at)),
            "summary": _flat(meta.get("summary"), SUMMARY_MAX),
            "options": _options(meta.get("options"))}


def ritual(queue: Queue, *, viewer: str, since: datetime, now: Optional[datetime] = None) -> dict:
    """The signer's ritual picture: open (as `lens`), decisions waiting, closed since `since`.

    `closedAt` is the item's `updated_at`: a terminal item is not written again,
    so its last update is its close (ADR 0018 §1 records the approximation).
    """
    at = now or datetime.now(timezone.utc)
    me = lens(queue, viewer=viewer, now=at)
    decisions: list[WorkItem] = []
    closed: list[tuple[datetime, WorkItem]] = []
    for item in queue.list():
        if item.assigned_agent != viewer:
            continue
        if item.status in TERMINAL:
            stamp = _parse(item.updated_at)
            if stamp is not None and stamp >= since:
                closed.append((stamp, item))
        elif is_decision(item):
            decisions.append(item)
    decisions.sort(key=lambda i: _age_seconds(i, at), reverse=True)
    closed.sort(key=lambda pair: pair[0], reverse=True)
    done_rows = [{"id": i.id, "ref": i.natural_key or i.id, "title": _flat(i.title, TITLE_MAX),
                  "status": i.status.value, "closedAt": i.updated_at, **_answered_item(i)} for _, i in closed[:DONE_MAX]]
    return {
        "viewer": viewer,
        "since": since.isoformat(),
        "open": {"askedOfMe": [_ritual_row(r) for r in me["askedOfMe"]],
                 "mine": [_ritual_row(r) for r in me["mine"]]},
        "needsDecision": [_decision_row(i, at) for i in decisions],
        "done": done_rows,
        "counts": {
            "open": len(me["askedOfMe"]) + len(me["mine"]),
            "askedOfMe": len(me["askedOfMe"]),
            "mine": len(me["mine"]),
            "needsDecision": len(decisions),
            "done": sum(1 for _, i in closed if i.status == WorkStatus.DONE),
            "declined": sum(1 for _, i in closed if i.status != WorkStatus.DONE),
        },
    }


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _scrub_row(r: dict, closed: bool = False) -> dict:
    out: dict = {k: _flat(r.get(k), TITLE_MAX) for k in ("id", "ref", "title", "status")}
    if closed:
        out["closedAt"] = _flat(r.get("closedAt"), SINCE_MAX_CHARS)
    else:
        out["ageSeconds"] = _int(r.get("ageSeconds"))
    out.update(_answered(r.get("answers"), r.get("answeredAt")))
    return out


def _dicts(value: object) -> list[dict]:
    return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []


def scrub_ritual(body: object) -> Optional[dict]:
    """Rebuild a ritual body from the whitelist, whatever produced it.

    The umbrella runs this on every member's answer: a member that is older, newer
    or hostile still cannot get a body, a result or any other key through, because
    nothing outside the whitelist is copied. Returns None when it is not a body.
    """
    if not isinstance(body, dict):
        return None
    panel = body.get("open")
    if not isinstance(panel, dict):
        return None
    raw_counts = body.get("counts")
    counts: dict = raw_counts if isinstance(raw_counts, dict) else {}
    names = ("open", "askedOfMe", "mine", "needsDecision", "done", "declined")
    return {
        "viewer": _flat(body.get("viewer"), LABEL_MAX),
        "since": _flat(body.get("since"), SINCE_MAX_CHARS),
        "open": {"askedOfMe": [_scrub_row(r) for r in _dicts(panel.get("askedOfMe"))],
                 "mine": [_scrub_row(r) for r in _dicts(panel.get("mine"))]},
        "needsDecision": [{**_scrub_row(r), "summary": _flat(r.get("summary"), SUMMARY_MAX),
                           "options": _options(r.get("options"))}
                          for r in _dicts(body.get("needsDecision"))],
        "done": [_scrub_row(r, closed=True) for r in _dicts(body.get("done"))][:DONE_MAX],
        "counts": {n: counts[n] for n in names
                   if isinstance(counts.get(n), int) and not isinstance(counts.get(n), bool)},
    }
