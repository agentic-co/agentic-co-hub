"""The change feed — the most valuable verb in the whole surface.

Cursor, not timestamp. 05-PROTOCOL-SURFACE.md docs/architecture.md states the discipline for
`/v1/events` and it is inherited verbatim here: the cursor is **opaque,
monotonic and resumable**, so "a harness that has been off for a month gets
everything it missed rather than a window."

Why opaque matters concretely: a timestamp cursor loses events written inside
the same clock tick, and — worse — invites clients to do arithmetic on it
("give me yesterday"), which quietly turns a resumable feed into a windowed
query. The moment one client does that, changing the storage is a breaking
change. Base64 over `v1:<seq>` costs nothing and forecloses it.
"""

from __future__ import annotations

import base64
import binascii
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from agentco.errors import Refusal

CURSOR_PREFIX = "v1:"
#: The widest seq either backend stores (SQLite INTEGER, Postgres BIGINT).
MAX_SEQ = 2**63 - 1
DEFAULT_LIMIT = 200
MAX_LIMIT = 500

# The event kinds stage 1b emits. Closed set: an unknown kind reaching the
# feed is a bug in a writer, and a subscriber that has to guess at kinds
# cannot be written against a contract.
KINDS = (
    "ScopeClaimed",
    "ScopeReleased",
    "ScopeConflict",
    "SnapshotTaken",
    "DivergenceObserved",
    # Work-queue events, added because their absence was the real reason a
    # parked human gate reached nobody. The feed is how everything else here
    # reaches a harness — the tier-1 splice, the session hook, the digest sender
    # all read it — and a work item entering `awaiting_verify` emitted nothing
    # at all, so no tier could surface it even in principle. The missing piece
    # was the substrate, not the choice of channel.
    "WorkParked",
    "GateEscalated",
    # The pulse's own heartbeat (`pulse.py`): one row per `agentco pulse --apply`,
    # attributed to the plane. Its AGE is what the next run and the session hook
    # judge — a pass that records nothing when it crashes leaves the gap as the
    # signal, which is the one property worth keeping from a heartbeat file.
    "PulseObserved",
    # A child hub's cadence-boundary digest, filed by `POST /digests` (ADR
    # 0005). Federation reuses THIS feed rather than a parallel one — a parent
    # hub reading `GET /events` already gets a per-team rollup for free, on
    # the same cursor every other subscriber uses. No new read surface, one
    # new write.
    "DigestReceived",
    # ------------------------------------------------------------------ #
    # The procedure's own lifecycle, added for the same reason the work-queue
    # kinds above were: the absence was the substrate, not a channel choice.
    #
    # A harness has two standing questions — is there work for me, and have the
    # procedures changed — and until these kinds existed the feed could answer
    # neither. So every harness asked the LIBRARY and the QUEUE directly, on a
    # timer, and both answer by reading everything they hold (`SopLibrary`
    # reads all records; the queue's `ready()` reads the whole table and filters
    # in Python). The scans are not a careless query. They are what a subscriber
    # is forced into when the feed cannot tell it that nothing has changed.
    #
    # With these, a harness polls ONE cursor and touches the expensive paths
    # only when an event says there is a reason to.
    #
    # `AsopVersioned` — a new version exists, whether that is version 1 or the
    # tenth revision. Deliberately one kind rather than Created/Revised: a
    # subscriber's question is "is there a version I have not read", and the
    # ordinal it starts at is not a different event.
    "AsopVersioned",
    # `AsopActivated` — a version became the one every reader gets by default.
    # THE event for synchronisation: a draft changes nothing a harness executes,
    # an activation changes what every future run is pinned to.
    "AsopActivated",
    # `AsopRetired` — withdrawn with no successor. A harness holding it cached
    # must stop offering it; runs already pinned to it stay resolvable, which is
    # why this is an announcement and not a deletion.
    "AsopRetired",
    # `WorkFiled` — an item entered the queue, carrying `requires`,
    # `assignedAgent` and `blockedBy` so a subscriber can decide whether to pull
    # WITHOUT pulling. A kind that forced a pull to find out would move the scan
    # rather than remove it.
    #
    # FILED, not "available", and the word is chosen against the nicer one: a
    # step of a run arrives blocked on its predecessors, and announcing it as
    # available would offer work nothing can claim. `blockedBy` is how a
    # subscriber tells the difference, and an empty one means claim it now.
    #
    # What this kind does NOT yet carry is the moment an item becomes unblocked
    # because its predecessor finished. Emitting that needs the successor set,
    # which nothing stores — `ready()` recomputes blockers on every read. Until
    # it exists a harness waiting on step two still learns from its own next
    # poll, which is the behaviour it has today; this kind removes the scan for
    # everything else and is honest about the case it does not close.
    #
    # `queue.create` returns the EXISTING item for a duplicate natural key, so
    # this can repeat for one item id. Harmless by construction: no clock starts
    # on it, unlike `WorkParked`, so a repeat cannot restart one.
    "WorkFiled",
    # `WorkAnswered` — an assignee wrote an answer on an open item. It carries
    # the item's id, assignee and time, never the text: a reader follows the id.
    "WorkAnswered",
    # `WorkRevised` — the filer rewrote an open item's title or description. It
    # carries the item's id, assignee, new text version and time, never the text.
    "WorkRevised",
    # ------------------------------------------------------------------ #
    # ASOP v3.6 chain records (agentco/chains.py). A harness running a chain
    # needs to know when the manifest it resolves from has moved — that is an
    # adoption, and a run filed after it must resolve from the new pin — and
    # when an artefact it fans out over has been approved. Polling a chain or
    # an artefact for either would be the scan these kinds exist to remove.
    #
    # `ChainManifestRecorded` — a manifest is stored; `starts` says whether it
    # is the one the chain starts under (the first) or a candidate for adoption.
    "ChainManifestRecorded",
    # `ChainAdopted` — a person moved a chain to another manifest. In-flight
    # runs finish under their pin; runs filed after this resolve from `to`.
    "ChainAdopted",
    # `ArtefactApproved` — a person approved an artefact at a digest, possibly
    # a subset of its subjects. A fan-out waiting on `approved_subset` and a
    # `requires: human_approved` both read this.
    "ArtefactApproved",
    # ------------------------------------------------------------------ #
    # Shared memory (ADR 0006, agentco/memory.py). `MemoryChanged` — an item
    # was created, revised, pinned, unpinned, retired or replicated. The
    # payload is the item's id, LABEL, layer, version and action, and never its
    # content. It is WALLED: `read` returns it only to a viewer whose clearance
    # opens the label, and to nobody when no viewer is given — so the digest,
    # the write-back and any internal reader of the feed never carry it.
    "MemoryChanged",
    # `HumanKeyEnrolled` / `HumanKeyRevoked` — a person's signing key was added
    # to, or withdrawn from, this hub (ADR 0008 §3.2). The one pair of kinds the
    # partition transport credential may read (`HUMAN_KEY_KINDS`).
    "HumanKeyEnrolled",
    "HumanKeyRevoked",
    # `RunTransferred` — a declared admin moved a run to another owner
    # (agentco/ownership.py): from, to, the new epoch, the reason, and the leases
    # it voided. The record of who did it is on the run; this is the notice.
    "RunTransferred",
    # `GateReassigned` — a declared admin moved the open human gates naming one
    # person to another (ADR 0008 Decision 4): from, to, the reason, the items.
    "GateReassigned",
)

#: Kinds whose rows are filtered by the reader's clearance on the way out.
#: Each carries `payload.label = {owner, level}`.
WALLED_KINDS = frozenset({"MemoryChanged"})

#: Kinds a declared federated child reads only when it sent them (ADR 0005).
#: A parent holds one key per child, and every child's digest is that child's
#: company: without this, any child key read every other child's rollups, `meta`
#: included. The parent's own readers (anyone not a declared child) read all.
SENDER_SCOPED_KINDS = frozenset({"DigestReceived"})

#: The only kinds a transport-class credential reads (agentco/authz.py).
HUMAN_KEY_KINDS = frozenset({"HumanKeyEnrolled", "HumanKeyRevoked"})

# Events the PLANE observes rather than an actor performing. A reserved name
# rather than borrowing whoever happened to run the pass: attributing a
# routing observation to a person would put their name on a row they did not
# cause, and adoption metrics count actors.
PLANE_ACTOR = "agentco"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def encode_cursor(seq: int) -> str:
    return base64.urlsafe_b64encode(f"{CURSOR_PREFIX}{seq}".encode()).decode().rstrip("=")


def decode_cursor(cursor: Optional[str]) -> int:
    """Cursor → seq. Absent means "from the beginning"; malformed is REFUSED.

    Refused rather than silently reset to 0: a client that presents a corrupt
    cursor and is handed the whole feed from the start will replay months of
    events and conclude the feed is broken. Refusing names the fault at the
    layer it occurred.
    """
    if not cursor:
        return 0
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode()).decode()
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise Refusal(
            code="bad_cursor",
            message=f"cursor {cursor!r} is not a cursor this registry issued",
            remediation=(
                "Drop the cursor to resume from the beginning of the feed, or use the "
                "'nextCursor' value from your last successful GET /events verbatim — "
                "cursors are opaque and must not be constructed or edited."
            ),
            http_status=400,
        )
    if not raw.startswith(CURSOR_PREFIX):
        raise Refusal(
            code="bad_cursor",
            message=f"cursor {cursor!r} is not a cursor this registry issued",
            remediation=(
                "Use the 'nextCursor' value from your last successful GET /events "
                "verbatim, or omit it to start from the beginning."
            ),
            http_status=400,
        )
    try:
        seq = int(raw[len(CURSOR_PREFIX) :])
    except ValueError:
        raise Refusal(
            code="bad_cursor",
            message=f"cursor {cursor!r} carries a non-numeric position",
            remediation="Omit the cursor to resume from the beginning of the feed.",
            http_status=400,
        )
    if not 0 <= seq <= MAX_SEQ:
        # Python reads any length of digits, but no seq this registry issued is
        # negative or wider than a 64-bit column. Past it, the driver raises
        # `OverflowError` (a 500); below zero the floor check would answer 410,
        # telling the client a cursor it forged had merely expired (R21).
        raise Refusal(
            code="bad_cursor",
            message=f"cursor {cursor!r} carries a position outside any seq this registry issues",
            remediation=(
                "Use the 'nextCursor' value from your last successful GET /events "
                "verbatim, or omit it to start from the beginning."
            ),
            http_status=400,
        )
    return seq


def append(
    conn: sqlite3.Connection,
    *,
    kind: str,
    actor: str,
    payload: dict[str, Any],
    repo: Optional[str] = None,
    occurred_at: Optional[str] = None,
    agent_label: Optional[str] = None,
) -> dict:
    """Append one event. Returns the stored row (including its `seq`).

    Callers pass an already-validated `kind`; the assert-style check here is
    a writer-side guard, not input validation — an unknown kind means a code
    path invented one, which the closed subscriber contract must not absorb.
    """
    with conn:
        return insert(conn, kind=kind, actor=actor, payload=payload, repo=repo,
                      occurred_at=occurred_at, agent_label=agent_label)


def insert(
    conn: sqlite3.Connection,
    *,
    kind: str,
    actor: str,
    payload: dict[str, Any],
    repo: Optional[str] = None,
    occurred_at: Optional[str] = None,
    agent_label: Optional[str] = None,
) -> dict:
    """`append` inside a transaction the CALLER holds.

    For a write whose event is part of the fact: an enrolled key with no
    `HumanKeyEnrolled` on the feed is a key the person's partition cannot see
    arrive (agentco/humankeys.py), so the row and its event commit together or
    not at all. `append`'s own `with conn:` would commit the caller's
    transaction half-way through.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown event kind {kind!r} (known: {', '.join(KINDS)})")
    uid = f"evt_{uuid.uuid4().hex[:16]}"
    at = occurred_at or now_iso()
    body = json.dumps(payload, sort_keys=True)
    if getattr(conn, "dialect", "sqlite") == "postgres":
        # Commit order must equal seq order, or the feed loses events (R16).
        # `seq` is drawn at INSERT and becomes visible at COMMIT; two writers
        # can commit out of order, a reader then sees N+1 before N, advances
        # its cursor past N, and N is never delivered. SQLite cannot do this —
        # its single writer lock orders commits — so this restores the same
        # ordering for the feed alone: one transaction-scoped lock, taken
        # before the seq is drawn and released at COMMIT/ROLLBACK, so the next
        # writer draws its seq only after this one is visible.
        #
        # The cost is that event-writing transactions serialise with each
        # other (not with anything else). Every caller makes the event its
        # LAST statement before commit, so the lock is held for one INSERT and
        # a commit, and no caller takes another lock after it — which is also
        # why it cannot form a deadlock cycle. A reader-side visibility horizon
        # was the alternative; it needs an xid column and a snapshot query on
        # every read, to buy write concurrency the feed has not been shown to
        # need. Keyed on the schema, so two registries sharing one database in
        # different schemas do not queue behind each other.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('agentco.events:' || current_schema())::bigint)")
    cur = conn.execute(
        "INSERT INTO events(uid, kind, actor, agent_label, repo, occurred_at, payload) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (uid, kind, actor, agent_label, repo, at, body),
    )
    return {
        "seq": cur.lastrowid,
        "uid": uid,
        "kind": kind,
        "actor": actor,
        # Rendered as a sibling of `actor`, never merged into it. A consumer
        # that wants to attribute an event to a harness must reach for a
        # differently-named key and can see, at the point of use, that it is
        # reaching for the unverified one.
        "agentLabel": agent_label,
        "agentLabelVerified": False,
        "repo": repo,
        "occurredAt": at,
        "payload": payload,
        "cursor": encode_cursor(cur.lastrowid)  # pyright: ignore[reportArgumentType] -- an INSERT always sets lastrowid,
    }


# --------------------------------------------------------------------------- #
# Retention: a floor, never a silent gap (owner decision 10, 2026-10-18)
#
# The feed was never pruned, so nothing was lost — and nothing said so either:
# the day a prune was added, a cursor older than what remained would have read
# on past the hole as if nothing had happened. Now a prune records a FLOOR (the
# oldest retained seq) and `read` refuses a cursor that would cross it.
# --------------------------------------------------------------------------- #

RETENTION_FLOOR_KEY = "events_retention_floor"
RETENTION_ENV_VAR = "AGENTCO_EVENT_RETENTION"


def retention_floor(conn) -> int:
    """The oldest seq the feed still holds: 1 until anything has been pruned."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (RETENTION_FLOOR_KEY,)).fetchone()
    return int(row[0]) if row else 1


def retention_from_env(value: Optional[str] = None) -> Optional[int]:
    """`AGENTCO_EVENT_RETENTION`: days to keep (`90` or `90d`). Unset = never prune."""
    import os

    raw = (os.environ.get(RETENTION_ENV_VAR, "") if value is None else value).strip().lower().removesuffix("d")
    if not raw:
        return None
    days = int(raw)
    if days < 1:
        raise ValueError(f"{RETENTION_ENV_VAR} must be at least 1 day, got {value!r}")
    return days


def prune(conn, *, before: str, dry_run: bool = False) -> dict:
    """Delete the feed's oldest events, and record the floor first.

    Only a CONTIGUOUS prefix goes: every event below the first one that is
    not older than `before`. An event backdated into the window therefore
    keeps everything after it, so the floor is exact — every seq at or above
    it is still there, and a cursor at `floor - 1` resumes with nothing lost.
    """
    first_kept = conn.execute(
        "SELECT MIN(seq) AS s FROM events WHERE occurred_at >= ?", (before,)
    ).fetchone()
    newest = conn.execute("SELECT MAX(seq) AS s FROM events").fetchone()
    old_floor = retention_floor(conn)
    if first_kept is None or first_kept[0] is None:
        # Nothing is inside the window: everything up to the newest goes.
        new_floor = (newest[0] or 0) + 1 if newest and newest[0] is not None else old_floor
    else:
        new_floor = int(first_kept[0])
    new_floor = max(new_floor, old_floor)
    doomed = conn.execute("SELECT COUNT(*) AS n FROM events WHERE seq < ?", (new_floor,)).fetchone()[0]
    if not dry_run and new_floor > old_floor:
        with conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (RETENTION_FLOOR_KEY, str(new_floor)),
            )
            conn.execute("DELETE FROM events WHERE seq < ?", (new_floor,))
    return {"state": "dry-run" if dry_run else "pruned", "before": before, "retainedFrom": new_floor,
            "previousFloor": old_floor, "deleted": int(doomed)}


def read(
    conn: sqlite3.Connection,
    *,
    since: Optional[str] = None,
    limit: int = DEFAULT_LIMIT,
    kind: Optional[str] = None,
    viewer: Any = None,
    reader: Optional[str] = None,
    children: frozenset = frozenset(),
    only_kinds: Optional[frozenset] = None,
) -> dict:
    """`GET /events?since=` — events strictly after the cursor, plus the next one.

    **Sender-scoped kinds** (`SENDER_SCOPED_KINDS`): when `reader` is one of the
    declared federated `children`, it sees only the rows it sent. Dropped rows
    behave as walled ones do: out of the page and `count`, cursor still moving.

    **Walled kinds are filtered here, in the one function every reader calls**
    (`WALLED_KINDS`). `viewer` is the reader's effective clearance
    (`agentco/clearance.py`); an event it does not open is dropped from the
    page and from `count`, and with no viewer every walled event is dropped.
    The filter runs after the page is selected, so `nextCursor` still advances
    past a dropped row — otherwise a page made entirely of rows the reader
    cannot see would never move. That is a known limit, not an oversight: the
    gap in `seq` tells a reader that SOMETHING it cannot see happened
    (`docs/memory.md`, known limits).

    **`only_kinds`** restricts the page to those kinds (the transport credential
    reads `HUMAN_KEY_KINDS` only). Dropped rows behave as walled ones do, and a
    `kind` naming something outside the set returns nothing.

    `nextCursor` is the seq of the LAST ROW RETURNED, never the highest seq in
    the table. Returning the table maximum would silently skip anything a
    concurrent writer committed between the SELECT and the response, which is
    the classic feed-loses-events bug and is invisible until someone audits.

    When the page is empty the caller's own cursor is echoed back, so polling
    an idle feed is a no-op rather than a reset.
    """
    start = decode_cursor(since)
    floor = retention_floor(conn)
    # Truthiness, not `is not None`: `decode_cursor` already reads `since=""`
    # as no cursor, and the floor check has to agree with it (R21).
    if since and start < floor - 1:
        # Events after this cursor and below the floor were pruned. Reading on
        # would skip them in silence, which is the one thing a feed must not do.
        raise Refusal(
            code="cursor_expired",
            message=(
                f"cursor {since!r} (seq {start}) is older than the retention floor: the feed now begins at "
                f"seq {floor}, so the events between were pruned"
            ),
            remediation=(
                f"Resync: re-read current state from the stores (GET /work, /sops, /runs, /chains), then "
                f"resume with since={encode_cursor(floor - 1)} — or read with no cursor, which begins at the floor."
            ),
            http_status=410,
        )
    if not since and start < floor - 1:
        start = floor - 1
    bounded = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    sql = "SELECT * FROM events WHERE seq > ?"
    args: list[Any] = [start]
    if kind:
        sql += " AND kind = ?"
        args.append(kind)
    sql += " ORDER BY seq ASC LIMIT ?"
    args.append(bounded)

    rows = conn.execute(sql, args).fetchall()
    scanned = rows
    rows = [r for r in rows if _visible(r, viewer) and _own(r, reader, children)
            and (only_kinds is None or r["kind"] in only_kinds)]
    events = [
        {
            "seq": r["seq"],
            "uid": r["uid"],
            "kind": r["kind"],
            "actor": r["actor"],
            "agentLabel": r["agent_label"],
            "agentLabelVerified": False,
            "repo": r["repo"],
            "occurredAt": r["occurred_at"],
            "payload": json.loads(r["payload"]),
        }
        for r in rows
    ]
    next_seq = scanned[-1]["seq"] if scanned else start
    return {
        "events": events,
        "nextCursor": encode_cursor(next_seq),
        "count": len(events),
        # The oldest seq still held (1 = nothing ever pruned). A reader that
        # stores cursors can tell how close it is to expiring.
        "retainedFrom": floor,
    }


def _own(row, reader: Optional[str], children: frozenset) -> bool:
    if row["kind"] not in SENDER_SCOPED_KINDS or reader not in children:
        return True
    return row["actor"] == reader


def _visible(row, viewer: Any) -> bool:
    if row["kind"] not in WALLED_KINDS:
        return True
    if viewer is None:
        return False
    label = (json.loads(row["payload"]) or {}).get("label") or {}
    return bool(viewer.allows(str(label.get("owner")), str(label.get("level"))))


def announcer(conn) -> "Callable[[str, str, dict], None]":
    """A callable a store can hold to put its writes on this feed.

    The inversion exists so that `sop.py` and `work.py` never import this
    module: storage that reached for a registry connection would be storage
    that knows about a feed, and those are separate jobs. The plane builds one
    of these and hands it over; the store calls it and does not know what it is.

    Whoever builds a plane wires this ONCE, for every transport, because the
    announcement belongs to the operation rather than the route that carried it.
    """
    def announce(kind: str, actor: str, payload: dict) -> None:
        append(conn, kind=kind, actor=actor, payload=payload)
    return announce
