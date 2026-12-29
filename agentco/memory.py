"""Shared memory items: owner-labeled, layered, one authoritative hub each.

ADR 0006 §1. A memory item is a short authored record — the same class of
object as an ASOP, held next to it — carrying:

  * an **owner label** `(owner, level)`, fixed for the item's life. Moving
    content to another label is a new item, written through the residuals
    path (§3), never a relabel: a relabel is how provenance is lost;
  * a **layer**. This hub holds `personal`, `shared` and `public`; `session`
    and `episodic` stay in the harness and are refused here (§1: episodic
    memory never leaves its hub, and this is not its hub);
  * exactly **one authoritative hub** (`authority`). An item written here is
    authoritative here. An item applied from another hub is a **replica**:
    read-only, versioned, and only ever moved forward by a newer version from
    its authority. A replica never becomes a competing version of the fact;
  * a **provenance** pointer — a hard field, never a comment;
  * a **pinned** flag with a calendar `review_by` date, for the class that
    decay and reinforcement must not touch (§5, the engine arrives later);
  * a `version`, and an append-only audit of every write;
  * a **space** (ADR 0009 §3): a path inside this hub's root, `""`, such as
    `agency/team-delivery`. A reader sees its own space and every ancestor,
    never a sibling's or a child's — a soft wall for relevance, inside what
    the owner label already allows. An item is written in its writer's own
    space; only a declared human moves it, up (widen) or back down (narrow),
    each move a version (`set_space`).

**Nothing is deleted.** `retire` hides an item from retrieval and keeps it,
and its audit, for as long as the store exists (§4: decay never deletes; a
purge is an owner decision the ADR does not make).

**Every read takes a clearance** (`agentco/clearance.py`) and returns only
what it opens. An item the caller is not cleared for and an item that does
not exist produce the SAME refusal, so a read cannot be used to probe for
existence by content. What that does not close — metadata, timing, existence
through other channels — is listed in `docs/memory.md`, not claimed.

Two backends behind one interface, selected like the others (`stores.py`):
JSONL by default, the SQL tables (SQLite or Postgres) when `AGENTCO_DB` is set.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from threading import local as thread_local
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence, TypeGuard

from agentco.clearance import PUBLIC, ROOT_SPACE, Clearance, is_within, not_cleared, parse_space
from agentco.errors import Refusal
from agentco.events import now_iso
from agentco.filelock import lock_exclusive, unlock
from agentco import appendlog, memory_engine as engine

LAYERS = ("session", "episodic", "personal", "shared", "public")
HELD_LAYERS = ("personal", "shared", "public")
KINDS = ("lesson", "constraint", "fact", "note")
STATUSES = ("active", "retired")

HUB_ID_ENV_VAR = "AGENTCO_HUB_ID"
DEFAULT_HUB_ID = "local"
MEMORY_STORE_ENV_VAR = "AGENTCO_MEMORY_STORE"
DEFAULT_MEMORY_STORE = "memory.jsonl"

MAX_TITLE = 200
MAX_BODY = 20_000
MAX_TAGS = 20

#: Fields an authoritative revision may change. The label, the layer and the
#: authority are not among them, by design.
REVISABLE = ("title", "body", "kind", "tags", "applies_to", "provenance")

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


#: Shared memory is OFF unless an operator turns it on (owner decision
#: 2026-10-18): the slices land on main before the whole of ADR 0006 does, and a
#: hub must not start holding and serving owner-labeled items by upgrading.
MEMORY_ENV_VAR = "AGENTCO_MEMORY"
_ON, _OFF = ("on", "true", "1", "yes"), ("off", "false", "0", "no", "")


def memory_enabled(value: Optional[str] = None) -> bool:
    """`AGENTCO_MEMORY=on|off`, default off. Any other value refuses to start:
    a typo that silently left memory off — or on — is the failure this avoids."""
    raw = (os.environ.get(MEMORY_ENV_VAR, "") if value is None else value).strip().lower()
    if raw in _ON:
        return True
    if raw in _OFF:
        return False
    raise ValueError(f"{MEMORY_ENV_VAR}={raw!r}: expected 'on' or 'off' (default off)")


def memory_disabled() -> Refusal:
    """The one answer every memory path gives while the switch is off."""
    return Refusal(
        code="memory_disabled",
        message="shared memory is not enabled on this hub",
        remediation=(
            f"An operator turns it on with {MEMORY_ENV_VAR}=on (docs/memory.md). It is off by "
            f"default; while off, no memory store is opened and nothing is held or served."
        ),
        http_status=404,
    )


def resolve_hub_id(hub_id: Optional[str] = None) -> str:
    return (hub_id or os.environ.get(HUB_ID_ENV_VAR) or DEFAULT_HUB_ID).strip()


def resolve_memory_store(path: Optional[str] = None) -> str:
    return path or os.environ.get(MEMORY_STORE_ENV_VAR) or DEFAULT_MEMORY_STORE


@dataclass
class MemoryItem:
    item_id: str
    owner: str
    level: str
    layer: str
    authority: str
    version: int
    kind: str
    title: str
    body: str
    provenance: dict
    tags: list[str] = field(default_factory=list)
    applies_to: Optional[dict] = None
    pinned: bool = False
    review_by: Optional[str] = None
    status: str = "active"
    created_by: str = ""
    created_at: str = ""
    updated_by: str = ""
    updated_at: str = ""
    space: str = ROOT_SPACE

    @property
    def label(self) -> dict:
        return {"owner": self.owner, "level": self.level}

    def to_dict(self) -> dict:
        out = asdict(self)
        out["label"] = self.label
        return out

    @classmethod
    def from_dict(cls, raw: Mapping) -> "MemoryItem":
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in raw.items() if k in known})


# --------------------------------------------------------------------------- #
# Refusals
# --------------------------------------------------------------------------- #


def unknown_item(item_id: str) -> Refusal:
    """THE answer to a read of an item the caller cannot see — whether or not it
    exists. Same code, same status, same text, so the reply carries no bit."""
    return Refusal(
        code="memory_unknown",
        message=f"no memory item {item_id!r} is visible to you",
        remediation="Check the id. Items you are not cleared for are not visible.",
        http_status=404,
    )


def _space_not_writable(space: str, own: str) -> Refusal:
    return Refusal(
        code="space_not_writable",
        message=f"you write in {own or '(root)'!r}, not {space or '(root)'!r}",
        remediation=("Write the item in your own space. Moving it up is a promotion, which a "
                     "person approves (POST /memory/{id}/space)."),
        http_status=403,
    )


def _invalid(message: str) -> Refusal:
    return Refusal(code="memory_invalid", message=message,
                   remediation="Correct the field and send it again; nothing was stored.",
                   http_status=400)


def _human_only(what: str) -> Refusal:
    # `capability_mismatch`, deliberately unchanged: spec 0.6.1 §10's table of
    # human-only verbs moves only chain_adopt, approve and run_transfer to
    # `human_required` ("No existing code changes"); these hub-only verbs keep
    # the code they shipped with (docs/wire.md, "Renamed refusal codes").
    return Refusal(
        code="capability_mismatch",
        message=f"only a declared human may {what}",
        remediation=(
            "Ask a person the operator declared in AGENTCO_HUMANS. Pinning exempts an "
            "item from decay and retiring hides it; an agent that could do either could "
            "decide what everyone else remembers."
        ),
        http_status=403,
    )


def _replica_read_only(item: MemoryItem) -> Refusal:
    return Refusal(
        code="replica_read_only",
        message=f"{item.item_id} is a replica; its authoritative hub is {item.authority!r}",
        remediation=(
            "Propose the change to the authoritative hub. A replica changes only when "
            "its authority publishes a newer version."
        ),
        http_status=409,
    )


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #


def _text(value: Any, what: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{what} must be a non-empty string")
    if len(value) > limit:
        raise _invalid(f"{what} is {len(value)} characters; the limit is {limit}")
    return value.strip()


def _clean_fields(raw: Mapping) -> dict:
    """The revisable fields, normalised. Raises `memory_invalid`."""
    out: dict = {}
    if "title" in raw:
        out["title"] = _text(raw["title"], "'title'", MAX_TITLE)
    if "body" in raw:
        out["body"] = _text(raw["body"], "'body'", MAX_BODY)
    if "kind" in raw:
        if raw["kind"] not in KINDS:
            raise _invalid(f"'kind' must be one of {list(KINDS)}")
        out["kind"] = raw["kind"]
    if "tags" in raw:
        tags = raw["tags"] or []
        if isinstance(tags, (str, dict)) or not isinstance(tags, (list, tuple)) or len(tags) > MAX_TAGS:
            raise _invalid(f"'tags' must be a list of at most {MAX_TAGS} strings")
        out["tags"] = sorted({_text(t, "a tag", 64) for t in tags})
    if "applies_to" in raw:
        ref = raw["applies_to"]
        if ref is not None:
            if not isinstance(ref, Mapping) or set(ref) - {"asop_id", "step"} or not ref.get("asop_id"):
                raise _invalid("'applies_to' is {asop_id, step?}: the procedure this lesson belongs in")
            step = ref.get("step")
            if step is not None and (isinstance(step, bool) or not isinstance(step, int) or step < 1):
                raise _invalid("'applies_to.step' is a step number, 1 or more")
            ref = {"asop_id": _text(ref["asop_id"], "'applies_to.asop_id'", 128),
                   **({"step": step} if step is not None else {})}
        out["applies_to"] = ref
    if "provenance" in raw:
        prov = raw["provenance"]
        if not isinstance(prov, Mapping) or set(prov) != {"kind", "ref"}:
            raise _invalid(
                "'provenance' is required and is exactly {kind, ref}: where this item came "
                "from, as a pointer. Provenance is a hard field, not a comment (ADR 0006 §3)."
            )
        out["provenance"] = {"kind": _text(prov["kind"], "'provenance.kind'", 64),
                             "ref": _text(prov["ref"], "'provenance.ref'", 2048)}
    return out


def _review_date(value: Any) -> str:
    if not isinstance(value, str):
        raise _invalid("'review_by' is a calendar date, YYYY-MM-DD")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise _invalid("'review_by' is a calendar date, YYYY-MM-DD") from None


# --------------------------------------------------------------------------- #
# The store
# --------------------------------------------------------------------------- #


class MemoryStore:
    """The JSONL backend, and the behaviour both backends share.

    Subclasses replace five storage primitives — `_locked`, `_load`, `_all`,
    `_put`, `_audit` / `_audits` — and inherit every rule. One copy of the
    rules, for the reason `SqlQueue` inherits the lease protocol verbatim.
    """

    def __init__(self, path: Path | str = DEFAULT_MEMORY_STORE, *, hub_id: Optional[str] = None):
        self.path = Path(path)
        self.audit_path = self.path.with_suffix(self.path.suffix + ".audit")
        self.hub_id = resolve_hub_id(hub_id)
        self.quarantined: list[bytes] = []
        self.announce: Optional[Callable[[str, str, dict], None]] = None
        self.params = engine.Params.from_env()
        self.state_path = self.path.with_suffix(self.path.suffix + ".state")
        self.credits_path = self.path.with_suffix(self.path.suffix + ".credits")

    # -- storage primitives (JSONL) --------------------------------------

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix(self.path.suffix + ".lock"), "a+") as handle:
            lock_exclusive(handle)
            try:
                yield
            finally:
                unlock(handle)

    def _all(self) -> list[MemoryItem]:
        if not self.path.exists():
            return []
        out, quarantined = [], []
        for raw in self.path.read_bytes().split(b"\n"):
            if not raw.strip():
                continue
            try:
                out.append(MemoryItem.from_dict(json.loads(raw.decode("utf-8"))))
            except (UnicodeDecodeError, ValueError, TypeError):
                quarantined.append(raw)
        self.quarantined = quarantined
        return out

    def _load(self, item_id: str) -> Optional[MemoryItem]:
        return next((i for i in self._all() if i.item_id == item_id), None)

    def _put(self, item: MemoryItem) -> None:
        items = [i for i in self._all() if i.item_id != item.item_id] + [item]
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                for i in sorted(items, key=lambda i: i.item_id):
                    handle.write(json.dumps(asdict(i), sort_keys=True).encode("utf-8") + b"\n")
                for line in self.quarantined:
                    handle.write(line + b"\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _audit(self, entry: dict) -> None:
        appendlog.append_lines(self.audit_path, [json.dumps(entry, sort_keys=True).encode("utf-8")])

    def _audits(self, item_id: str) -> list[dict]:
        if not self.audit_path.exists():
            return []
        current = self._load(item_id)
        reached = current.version if current is not None else 0
        by_version: dict[int, dict] = {}
        for line in self.audit_path.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            # Only versions the item actually reached, and the LAST row for each:
            # an earlier row for the same version, or one past the item's version,
            # is an attempt whose item write never landed (`_record`, F1).
            version = entry.get("version")
            if entry.get("item_id") == item_id and isinstance(version, int) and version <= reached:
                by_version[version] = entry
        return [by_version[v] for v in sorted(by_version)]

    def _states(self) -> dict[str, engine.State]:
        if not self.state_path.exists():
            return {}
        out = {}
        for line in self.state_path.read_text(encoding="utf-8").splitlines():
            try:
                state = engine.State.from_dict(json.loads(line))
            except (ValueError, TypeError):
                continue
            out[state.item_id] = state
        return out

    def _put_states(self, states: Sequence[engine.State]) -> None:
        merged = {**self._states(), **{s.item_id: s for s in states}}
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                for item_id in sorted(merged):
                    handle.write(json.dumps(merged[item_id].to_dict(), sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.state_path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _ledger(self) -> list[dict]:
        if not self.credits_path.exists():
            return []
        out = []
        for line in self.credits_path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def _trace_seen(self, trace_id: str) -> bool:
        return any(row.get("trace_id") == trace_id for row in self._ledger())

    def _add_credits(self, rows: Sequence[dict]) -> None:
        appendlog.append_lines(self.credits_path,
                               [json.dumps(row, sort_keys=True).encode("utf-8") for row in rows])

    def _credits(self, item_id: str) -> list[dict]:
        return [row for row in self._ledger() if row.get("item_id") == item_id]

    # -- the rules -------------------------------------------------------

    def _record(self, item: MemoryItem, action: str, actor: str) -> None:
        # The audit row FIRST, then the item (F1). On the JSONL store the two are
        # separate files with no shared transaction; the other order could leave
        # an item no audit row describes, and a retried revise then left a hole
        # in the chain for good. This order's worst case is an audit row for a
        # version that never landed, which `_audits` reads past (it keeps only
        # versions the item reached, the last row per version). The SQL stores
        # write both in one transaction either way.
        self._audit({"item_id": item.item_id, "version": item.version, "action": action,
                     "actor": actor, "at": item.updated_at, "record": asdict(item)})
        self._put(item)
        # The label, never the content: the feed filters on the label
        # (`events.WALLED_KINDS`), and a payload carrying the title would
        # put content one filter bug away from every reader.
        self._announced("MemoryChanged", actor, {
            "itemId": item.item_id, "label": item.label, "layer": item.layer, "space": item.space,
            "version": item.version, "action": action, "authority": item.authority,
        })

    def _announced(self, kind: str, actor: str, payload: dict) -> None:
        if self.announce is not None:
            self.announce(kind, actor, payload)

    def _visible(self, item: Optional[MemoryItem], clearance: Clearance) -> TypeGuard[MemoryItem]:
        return (item is not None and clearance.allows(item.owner, item.level)
                and clearance.sees_space(item.space))

    def create(self, *, actor: str, clearance: Clearance, owner: Any, level: Any, layer: Any,
               space: Any = None, **fields: Any) -> MemoryItem:
        """Write a new authoritative item. `clearance` is the actor's EFFECTIVE
        clearance (hub ∧ actor): an item can be written only at a label both
        this hub and the actor hold, and only in the actor's own space (absent
        means that space). Writing straight into an ancestor would be a
        promotion nobody approved (ADR 0009 §4)."""
        try:
            space = clearance.space if space is None else parse_space(space)
        except ValueError as exc:
            raise _invalid(str(exc)) from exc
        if space != clearance.space:
            raise _space_not_writable(space, clearance.space)
        if not isinstance(owner, str) or not _NAME.match(owner):
            raise _invalid("'label.owner' is a short name: letters, digits, '.', '_' or '-'")
        if level not in clearance.levels:
            raise _invalid(f"'label.level' must be one of {list(clearance.levels)}")
        if layer not in LAYERS:
            raise _invalid(f"'layer' must be one of {list(HELD_LAYERS)}")
        if layer not in HELD_LAYERS:
            raise _invalid(
                f"layer {layer!r} stays in the harness; this hub holds {list(HELD_LAYERS)} "
                f"(ADR 0006 §1: session and episodic memory never leave their hub)"
            )
        if (layer == "public") != (owner == PUBLIC):
            raise _invalid("the public layer holds exactly the items labeled with owner 'public'")
        unknown = set(fields) - set(REVISABLE)
        if unknown:
            raise _invalid(f"unknown field(s) {sorted(unknown)}; a new item takes {list(REVISABLE)}")
        clean = _clean_fields(fields)
        for required in ("title", "body", "provenance"):
            if required not in clean:
                raise _invalid(f"'{required}' is required")
        if not clearance.allows(owner, level):
            raise not_cleared(owner, level)
        at = now_iso()
        item = MemoryItem(
            item_id=f"mem-{uuid.uuid4().hex[:12]}", owner=owner, level=level, layer=layer,
            authority=self.hub_id, version=1, kind=clean.get("kind", "lesson"),
            title=clean["title"], body=clean["body"], provenance=clean["provenance"],
            tags=clean.get("tags", []), applies_to=clean.get("applies_to"),
            created_by=actor, created_at=at, updated_by=actor, updated_at=at, space=space,
        )
        with self._locked():
            self._record(item, "create", actor)
        return item

    def get(self, item_id: str, clearance: Clearance) -> MemoryItem:
        item = self._load(item_id)
        if not self._visible(item, clearance):
            raise unknown_item(item_id)
        return item

    def list(self, clearance: Clearance, *, layer: Optional[str] = None, kind: Optional[str] = None,
             include_retired: bool = False, include_cold: bool = False,
             tags: Sequence[str] = ()) -> list[MemoryItem]:
        """The cleared subset, filtered. The wall is applied FIRST — the filters
        and any ranking a caller adds only ever see what it let through.

        Cold items (ADR 0006 §4) are kept and auditable but not offered by
        default: `include_cold` is how a demand pull finds them. `tags` keeps the
        items carrying every one of them, matched exactly."""
        wanted = set(tags)
        out = []
        cold = set() if include_cold else {i for i, st in self._states().items() if st.cold and not st.pinned}
        for item in self._all():
            if not clearance.allows(item.owner, item.level) or not clearance.sees_space(item.space):
                continue
            if item.status == "retired" and not include_retired:
                continue
            if item.item_id in cold:
                continue
            if layer is not None and item.layer != layer:
                continue
            if kind is not None and item.kind != kind:
                continue
            if not wanted <= set(item.tags):
                continue
            out.append(item)
        return sorted(out, key=lambda i: i.item_id)

    def search(self, clearance: Clearance, query: str, *, limit: int = 50,
               include_cold: bool = False, tags: Sequence[str] = ()) -> list[MemoryItem]:
        """Items whose title, body or tags contain every word of `query`,
        case-insensitively, ranked by how many times they match.

        **The wall runs before the match and before the ranking**: the
        candidates are `list(clearance)`, so neither the result, its order, nor
        its count can depend on an item the caller cannot see (ADR 0006 §2).
        Deliberately plain: ranking by meaning is a later concern, and it will
        receive the same cleared candidate set.
        """
        words = [w for w in (query or "").lower().split() if w]
        if not words:
            return []
        scored = []
        for item in self.list(clearance, include_cold=include_cold, tags=tags):
            text = " ".join([item.title, item.body, *item.tags]).lower()
            if all(w in text for w in words):
                scored.append((-sum(text.count(w) for w in words), item.item_id, item))
        return [item for _, _, item in sorted(scored)[:max(1, min(limit, 200))]]

    def history(self, item_id: str, clearance: Clearance) -> list[dict]:
        self.get(item_id, clearance)
        return sorted(self._audits(item_id), key=lambda e: e["version"])

    # -- usefulness and decay (ADR 0006 §4-§5, agentco/memory_engine.py) ---

    def _state_for(self, item: MemoryItem, states: Mapping[str, engine.State]) -> engine.State:
        """The item's engine state, created on first use and kept in step with
        its pinned flag: a pinned item is never cold."""
        state = states.get(item.item_id) or engine.initial(item.item_id, self.params, pinned=item.pinned)
        if state.pinned != item.pinned:
            state = engine.State.from_dict({**state.to_dict(), "pinned": item.pinned,
                                            "cold": False if item.pinned else state.cold})
        return state

    def state(self, item_id: str, clearance: Clearance) -> dict:
        item = self.get(item_id, clearance)
        state = self._state_for(item, self._states())
        return {"state": state.to_dict(), "activation": engine.activation(state, self.params),
                "credits": self._credits(item_id), "params": self.params.describe()}

    def record_trace(self, *, actor: str, clearance: Clearance, trace_id: str, outcome: str,
                     invoked: Sequence[str], retrieved: Sequence[str] = ()) -> dict:
        """Apply one run's trace. Idempotent on `trace_id`: a trace delivered
        twice is credited once.

        `outcome` is the plane's verdict, never the reporter's — the HTTP route
        derives it from the work item's gate (see `app.py`). Every id must be
        one the reporter can see; one it cannot is refused exactly like an id
        that does not exist, and nothing is applied.
        """
        if outcome not in engine.OUTCOMES:
            raise _invalid(f"outcome must be one of {list(engine.OUTCOMES)}")
        for name, ids in (("invoked", invoked), ("retrieved", retrieved)):
            if isinstance(ids, (str, dict)) or not isinstance(ids, (list, tuple, set, frozenset)):
                raise _invalid(f"'{name}' is a list of memory item ids")
        with self._locked():
            if self._trace_seen(trace_id):
                return {"state": "unchanged", "traceId": trace_id, "credits": []}
            items = {}
            for item_id in sorted(set(invoked) | set(retrieved)):
                item = self._load(str(item_id))
                if not self._visible(item, clearance):
                    raise unknown_item(str(item_id))
                if item.status == "active":
                    items[item.item_id] = item
            held = self._states()
            before = {i: self._state_for(item, held) for i, item in items.items()}
            after, credits = engine.apply_trace(
                before, engine.Trace(trace_id, outcome, frozenset(invoked) & set(items),
                                     frozenset(retrieved) & set(items)), self.params)
            at = now_iso()
            rows = [{**asdict(c), "actor": actor, "recorded_at": at} for c in credits]
            if not rows:
                # Still recorded, so a redelivery stays a no-op.
                rows = [{"trace_id": trace_id, "item_id": "", "invoked": False, "outcome": outcome,
                         "effect": "none", "actor": actor, "recorded_at": at}]
            # The credits row FIRST: it is the dedupe marker `_trace_seen`
            # reads, so it is the guard, and a guard goes before the write it
            # guards (F1/F2). On JSONL the two are separate files with no
            # shared transaction. States-then-credits meant a crash between
            # them left the effect applied and the marker absent, and the
            # at-least-once redelivery applied it again (R20). This order fails
            # the other way: the trace is marked and its effect lost, which
            # under-credits one run rather than double-counting it — a credit
            # is evidence of usefulness, and inventing evidence is the worse
            # error. The SQL stores write both in one transaction either way.
            self._add_credits(rows)
            self._put_states(list(after.values()))
        return {"state": "accepted", "traceId": trace_id,
                "credits": [r for r in rows if r["item_id"]]}

    def rate(self, item_id: str, *, actor: str, human: bool, clearance: Clearance, up: bool) -> dict:
        """The owner's rating: the strong event. Human-only."""
        if not human:
            raise _human_only("rate a memory item")
        with self._locked():
            item = self.get(item_id, clearance)
            state = engine.rate(self._state_for(item, self._states()), up, self.params)
            self._put_states([state])
            self._add_credits([{"trace_id": f"rating:{now_iso()}:{actor}", "item_id": item_id,
                                "invoked": False, "outcome": "rating",
                                "effect": "rating-up" if up else "rating-down",
                                "actor": actor, "recorded_at": now_iso()}])
        return {"state": state.to_dict(), "activation": engine.activation(state, self.params)}

    def revive(self, item_id: str, *, actor: str, clearance: Clearance, how: str = "demand") -> dict:
        """Demand pull: bring one cold item back, on probation."""
        with self._locked():
            item = self.get(item_id, clearance)
            state = self._state_for(item, self._states())
            was_cold = state.cold
            state = engine.revive(state, self.params)
            if was_cold:
                self._put_states([state])
                self._add_credits([{"trace_id": f"revive:{how}:{now_iso()}", "item_id": item_id,
                                    "invoked": False, "outcome": "revival", "effect": f"revived-{how}",
                                    "actor": actor, "recorded_at": now_iso()}])
        return {"revived": was_cold, "state": state.to_dict(),
                "activation": engine.activation(state, self.params)}

    def replay(self, *, actor: str, human: bool, clearance: Clearance) -> dict:
        """Periodic replay: revive the coldest cold items this caller can see,
        `replay_batch` of them, on probation. Human-only until it runs on the
        pulse cadence."""
        if not human:
            raise _human_only("run a memory replay pass")
        visible = {i.item_id: i for i in self.list(clearance, include_cold=True)}
        held = self._states()
        states = [self._state_for(item, held) for item in visible.values()]
        chosen = engine.replay_candidates(states, self.params)
        for item_id in chosen:
            self.revive(item_id, actor=actor, clearance=clearance, how="replay")
        return {"revived": chosen}

    def reconsolidated(self, item_id: str, *, actor: str, clearance: Clearance) -> dict:
        """A cleared reader confirms a revived or down-rated item still stands."""
        with self._locked():
            item = self.get(item_id, clearance)
            state = engine.reconsolidated(self._state_for(item, self._states()))
            self._put_states([state])
        return {"state": state.to_dict()}

    def reviews_due(self, clearance: Clearance, today: date) -> list[MemoryItem]:
        """Pinned items whose calendar review date has come. Calendar, not
        exposure: use is the wrong signal for this class (§5)."""
        return [i for i in self.list(clearance) if i.pinned and i.review_by
                and date.fromisoformat(i.review_by) <= today]

    def _authoritative(self, item_id: str, clearance: Clearance) -> MemoryItem:
        item = self._load(item_id)
        if not self._visible(item, clearance):
            raise unknown_item(item_id)
        if item.authority != self.hub_id:
            raise _replica_read_only(item)
        return item

    def _bump(self, item: MemoryItem, actor: str, expected: Optional[int]) -> None:
        if expected is not None and expected != item.version:
            raise Refusal(
                code="work_conflict",
                message=f"{item.item_id} is at version {item.version}, not {expected}",
                remediation="Read it again and apply your change to the current version.",
                http_status=409,
            )
        item.version += 1
        item.updated_by = actor
        item.updated_at = now_iso()

    def revise(self, item_id: str, *, actor: str, clearance: Clearance,
               expected_version: Optional[int] = None, **changes: Any) -> MemoryItem:
        """Change the content of an authoritative item. Label, layer and
        authority are not revisable; a field naming one is refused."""
        fixed = set(changes) - set(REVISABLE)
        if fixed:
            raise _invalid(
                f"{sorted(fixed)} cannot be revised. The label, layer and authority are "
                f"fixed for an item's life; content for another label is a new item."
            )
        clean = _clean_fields(changes)
        if not clean:
            raise _invalid(f"nothing to revise; send any of {list(REVISABLE)}")
        with self._locked():
            item = self._authoritative(item_id, clearance)
            if item.status == "retired":
                raise _invalid(f"{item_id} is retired; a retired item is kept, not edited")
            self._bump(item, actor, expected_version)
            for key, value in clean.items():
                setattr(item, key, value)
            self._record(item, "revise", actor)
            # A revision IS the re-check a revived or down-rated item waits for.
            state = self._states().get(item_id)
            if state is not None and state.reconsolidate:
                self._put_states([engine.reconsolidated(state)])
        return item

    def set_pinned(self, item_id: str, *, actor: str, human: bool, clearance: Clearance,
                   pinned: bool, review_by: Any = None,
                   expected_version: Optional[int] = None) -> MemoryItem:
        """Pin (with a calendar review date) or unpin. Human-only."""
        if not human:
            raise _human_only("pin or unpin a memory item")
        review = _review_date(review_by) if pinned else None
        with self._locked():
            item = self._authoritative(item_id, clearance)
            self._bump(item, actor, expected_version)
            item.pinned, item.review_by = bool(pinned), review
            self._record(item, "pin" if pinned else "unpin", actor)
        return item

    def set_space(self, item_id: str, *, actor: str, human: bool, clearance: Clearance,
                  to: Any, expected_version: Optional[int] = None) -> MemoryItem:
        """Move an item up its space path (widen) or back down it (narrow).
        Human-only, a new version, audited as `space`.

        Only along the item's own line: to an ancestor of where it is, or to a
        descendant. A sideways move (one team's space to another's) is
        refused — it is not a promotion, it is a relabel of whose the item is,
        and nothing here may do that. The id, provenance and history stay.
        This is the primitive the promotion path (§4) approves through; it does
        not find candidates."""
        if not human:
            raise _human_only("move a memory item between spaces")
        try:
            target = parse_space(to)
        except ValueError as exc:
            raise _invalid(str(exc)) from exc
        with self._locked():
            item = self._authoritative(item_id, clearance)
            if target == item.space:
                return item
            if not (is_within(item.space, target) or is_within(target, item.space)):
                raise Refusal(
                    code="space_move_lateral",
                    message=f"{item_id} is in {item.space or '(root)'!r}; {target!r} is neither above nor below it",
                    remediation=("Widen it to a common ancestor instead: an item moves up or back "
                                 "down its own line, never across to another team's space."),
                    http_status=409,
                )
            self._bump(item, actor, expected_version)
            item.space = target
            self._record(item, "space", actor)
        return item

    def retire(self, item_id: str, *, actor: str, human: bool, clearance: Clearance,
               expected_version: Optional[int] = None) -> MemoryItem:
        """Hide from retrieval; keep the item and its audit. Human-only."""
        if not human:
            raise _human_only("retire a memory item")
        with self._locked():
            item = self._authoritative(item_id, clearance)
            if item.status == "retired":
                return item
            self._bump(item, actor, expected_version)
            item.status = "retired"
            self._record(item, "retire", actor)
        return item

    def apply_replica(self, record: Mapping, *, actor: str, hub_clearance: Clearance) -> dict:
        """Apply a version published by the item's authoritative hub.

        Library-level: the memory channel that carries these (ADR 0007) is not
        built. The rules it will rely on are here now:

          * the record's authority is another hub — this hub never holds a
            replica of its own item;
          * an item keeps ONE authority: a record naming a different authority
            for an id this hub already holds is refused;
          * the label is fixed: a newer version may not move it;
          * the hub must be cleared for the label to hold it at all;
          * versions only move forward; an older or equal one changes nothing.
        """
        try:
            incoming = MemoryItem.from_dict(dict(record))
        except TypeError as exc:
            raise _invalid(f"not a memory item record: {exc}") from exc
        # Spaces are this hub's own paths; another hub's mean nothing here. A
        # replica lands at the root, where every space below can read it.
        incoming.space = ROOT_SPACE
        if incoming.authority == self.hub_id:
            raise _invalid("a replica's authority is another hub; this hub is authoritative for its own items")
        if not hub_clearance.allows(incoming.owner, incoming.level):
            raise not_cleared(incoming.owner, incoming.level)
        with self._locked():
            held = self._load(incoming.item_id)
            if held is not None:
                if held.authority != incoming.authority:
                    raise Refusal(
                        code="replica_conflict",
                        message=(f"{incoming.item_id} is held with authority {held.authority!r}; "
                                 f"the record names {incoming.authority!r}"),
                        remediation="An item has exactly one authoritative hub. Resolve which one it is.",
                        http_status=409,
                    )
                if (held.owner, held.level) != (incoming.owner, incoming.level):
                    raise _invalid("a replica's label is fixed; a newer version may not move it")
                if incoming.version <= held.version:
                    return {"state": "unchanged", "version": held.version}
            self._record(incoming, "replicate", actor)
        return {"state": "accepted", "version": incoming.version}


# --------------------------------------------------------------------------- #
# SQL backend
# --------------------------------------------------------------------------- #

_COLUMNS = (
    "item_id", "owner", "level", "layer", "authority", "version", "kind", "title", "body",
    "provenance", "tags", "applies_to", "pinned", "review_by", "status",
    "created_by", "created_at", "updated_by", "updated_at", "space",
)
_JSON = frozenset({"provenance", "tags", "applies_to"})


def _to_row(item: MemoryItem) -> tuple:
    out = []
    for column in _COLUMNS:
        value = getattr(item, column)
        if column in _JSON:
            value = None if value is None else json.dumps(value, sort_keys=True)
        elif column == "pinned":
            value = 1 if value else 0
        out.append(value)
    return tuple(out)


def _from_row(row) -> MemoryItem:
    data = {c: row[c] for c in _COLUMNS}
    for column in _JSON:
        data[column] = None if data[column] is None else json.loads(data[column])
    data["tags"] = data["tags"] or []
    data["pinned"] = bool(data["pinned"])
    return MemoryItem(**data)


class SqlMemoryStore(MemoryStore):
    """The same rules on the `memory_items` / `memory_versions` tables."""

    def __init__(self, path: Path | str = "agentco.sqlite3", *, hub_id: Optional[str] = None):
        from agentco.sqlstore import _SqlBacked

        self._backing = _SqlBacked()
        self._backing._open(path)
        self.path = self._backing.path
        self.hub_id = resolve_hub_id(hub_id)
        self.quarantined = []
        self.announce = None
        self.params = engine.Params.from_env()
        # Per THREAD, not per store. A plain attribute was shared by every
        # thread, so while one thread held the write transaction another
        # thread's `_query` saw the flag, skipped `_read_tx`, and read the
        # shared connection mid-transaction — rows that a rollback then erased.
        self._tx_state = thread_local()

    @property
    def _in_tx(self) -> bool:
        return getattr(self._tx_state, "active", False)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        outer = self._in_tx
        queued: list = []
        with self._backing._write_tx():
            self._tx_state.active = True
            self._tx_state.queued = queued
            try:
                yield
            finally:
                self._tx_state.active = outer
        # Reached only after COMMIT: a rollback raises out of the block above,
        # and its announcements go with it.
        for kind, actor, payload in queued:
            self._announce_committed(kind, actor, payload)

    def _announced(self, kind: str, actor: str, payload: dict) -> None:
        """Hold the event until the write commits. The feed writes on another
        connection, which on SQLite cannot write while this one holds the
        write lock on the same file: announcing inside the transaction waits
        out the busy timeout against ourselves and fails the write."""
        if self._in_tx:
            self._tx_state.queued.append((kind, actor, payload))
        else:
            self._announce_committed(kind, actor, payload)

    def _announce_committed(self, kind: str, actor: str, payload: dict) -> None:
        """Never fails the write: it has already landed, and an error here would
        invite a retry of an operation that succeeded."""
        if self.announce is None:
            return
        try:
            self.announce(kind, actor, payload)
        except Exception as exc:  # noqa: BLE001 - see docstring
            print(
                f"agentco: {kind} for {payload.get('itemId')!r} was NOT announced "
                f"on the feed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )

    def _conn(self):
        return self._backing._conn

    def _query(self, sql: str, args: Sequence = ()) -> list:
        if self._in_tx:
            return self._conn().execute(sql, args).fetchall()
        with self._backing._read_tx() as conn:
            return conn.execute(sql, args).fetchall()

    def _all(self) -> list[MemoryItem]:
        return [_from_row(r) for r in self._query("SELECT * FROM memory_items ORDER BY item_id")]

    def _load(self, item_id: str) -> Optional[MemoryItem]:
        postgres = getattr(self._conn(), "dialect", "sqlite") == "postgres"
        suffix = " FOR UPDATE" if postgres and self._in_tx else ""
        rows = self._query(f"SELECT * FROM memory_items WHERE item_id = ?{suffix}", (item_id,))
        return _from_row(rows[0]) if rows else None

    def _put(self, item: MemoryItem) -> None:
        quoted = ", ".join(_COLUMNS)
        marks = ", ".join("?" for _ in _COLUMNS)
        updates = ", ".join(f"{c} = excluded.{c}" for c in _COLUMNS if c != "item_id")
        self._conn().execute(
            f"INSERT INTO memory_items ({quoted}) VALUES ({marks}) "
            f"ON CONFLICT (item_id) DO UPDATE SET {updates}",
            _to_row(item),
        )

    def _audit(self, entry: dict) -> None:
        self._conn().execute(
            "INSERT INTO memory_versions (item_id, version, action, actor, at, record) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (entry["item_id"], entry["version"], entry["action"], entry["actor"], entry["at"],
             json.dumps(entry["record"], sort_keys=True)),
        )

    def _audits(self, item_id: str) -> list[dict]:
        rows = self._query(
            "SELECT item_id, version, action, actor, at, record FROM memory_versions "
            "WHERE item_id = ? ORDER BY version", (item_id,))
        return [{"item_id": r["item_id"], "version": r["version"], "action": r["action"],
                 "actor": r["actor"], "at": r["at"], "record": json.loads(r["record"])} for r in rows]


    def _states(self) -> dict[str, engine.State]:
        rows = self._query("SELECT item_id, state FROM memory_state")
        return {r["item_id"]: engine.State.from_dict(json.loads(r["state"])) for r in rows}

    def _put_states(self, states: Sequence[engine.State]) -> None:
        for state in states:
            self._conn().execute(
                "INSERT INTO memory_state (item_id, state) VALUES (?, ?) "
                "ON CONFLICT (item_id) DO UPDATE SET state = excluded.state",
                (state.item_id, json.dumps(state.to_dict(), sort_keys=True)),
            )

    def _trace_seen(self, trace_id: str) -> bool:
        return bool(self._query("SELECT 1 FROM memory_credits WHERE trace_id = ? LIMIT 1", (trace_id,)))

    def _add_credits(self, rows: Sequence[dict]) -> None:
        for row in rows:
            self._conn().execute(
                "INSERT INTO memory_credits (trace_id, item_id, invoked, outcome, effect, actor, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (row["trace_id"], row["item_id"], 1 if row["invoked"] else 0, row["outcome"],
                 row["effect"], row["actor"], row["recorded_at"]),
            )

    def _credits(self, item_id: str) -> list[dict]:
        rows = self._query(
            "SELECT trace_id, item_id, invoked, outcome, effect, actor, recorded_at FROM memory_credits "
            "WHERE item_id = ? ORDER BY recorded_at, trace_id", (item_id,))
        return [{"trace_id": r["trace_id"], "item_id": r["item_id"], "invoked": bool(r["invoked"]),
                 "outcome": r["outcome"], "effect": r["effect"], "actor": r["actor"],
                 "recorded_at": r["recorded_at"]} for r in rows]


def open_memory_store(memory_store: Optional[str] = None, *, db: Optional[str] = None,
                      hub_id: Optional[str] = None) -> MemoryStore:
    from agentco.stores import resolve_backend_db

    target = resolve_backend_db(db)
    if target:
        return SqlMemoryStore(target, hub_id=hub_id)
    return MemoryStore(resolve_memory_store(memory_store), hub_id=hub_id)
