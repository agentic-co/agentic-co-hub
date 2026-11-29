"""The durable backend: the work queue and the SOP library, in SQLite.

The default stores are JSONL under an advisory file lock, and `work.py` states
plainly why — greppable at 02:00, diffable in review, a corrupt line
quarantinable instead of fatal. That reasoning has not changed and the JSONL
store is not going anywhere. What changed is that the same file now has more
than one process opening it (the HTTP app, an MCP server per harness, the CLI,
a cadence job), and the honest ceiling of read-whole-file-rewrite-whole-file
under a flock is lower than that.

So: a second backend, selected by `AGENTCO_DB`, behind the same interfaces.

**Both classes are subclasses, deliberately.** A backend contract nobody can
read is not a contract, and the most reliable way to satisfy one is to inherit
the parts that are not about storage. `SqlQueue` overrides four things —
opening, reading, one mutation primitive, and create — and inherits `claim`,
`report_result`, `reap_expired_leases`, `ready`, `list` and `get` **verbatim**.
That is not laziness. The lease protocol's value is entirely in details that
took incidents to find (capability before contention, the attempt bumping on
report AND on reap, `ready` and `claim` agreeing about an expired lease), and
a second hand-written copy of it would drift from the first on the day someone
fixes one of them. There is one copy; only the storage underneath it differs.

**The CAS is a transaction, not a read followed by a write.** `_mutate` opens
`BEGIN IMMEDIATE` — which takes the write lock *before* the SELECT, so no
other writer can interleave between the read and the update — and then issues
the UPDATE with `WHERE id = ? AND lease_attempt = ? AND updated_at = ?`. The
IMMEDIATE lock is what makes it correct; the conditional WHERE is a backstop
that fails loudly rather than silently overwriting if that ever stops being
true. `tests/test_sqlstore.py` races twelve real processes at one item.

WHAT IS DELIBERATELY NOT HERE: connection pooling, an ORM, a second dialect.
One connection per store object, plain `sqlite3`, one file.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict, fields
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence

from agentco import migrations, policy
from agentco.db import BUSY_TIMEOUT_MS, AnyConnection
from agentco.pgadapter import PgConnection, is_postgres_target
from agentco.sop import (
    ASOP, PROVENANCE_KEY, SOP, SopLibrary, SopStatus, Step, provenance_of, validate_provenance,
)
from agentco.work import (
    PARENT_KEY,
    Queue,
    WorkError,
    WorkItem,
    WorkStatus,
    _iso,
    _now,
    build_item,
    enforce_decomposition,
    is_child_row,
    releases_blockers,
)

# Every WorkItem field is a column of the same name. Asserted at import rather
# than trusted: adding a field to the dataclass and forgetting the migration
# would otherwise present as that field silently not persisting.
WORK_COLUMNS: tuple[str, ...] = (
    "id",
    "title",
    "status",
    "assigned_agent",
    "requires",
    "blocked_by",
    "leased_by",
    "lease_attempt",
    "lease_expires_at",
    "result",
    "natural_key",
    "metadata",
    "created_at",
    "updated_at",
    "verify",
    "attestation",
    "verify_failures",
)
_WORK_JSON_COLUMNS = frozenset({"requires", "blocked_by", "metadata"})
# JSON columns whose NULL means something. `verify IS NULL` is "ungated", and
# collapsing it to `{}` on the way in would gate every item ever filed; the
# same round trip must also give back None rather than an empty dict, or
# `WorkItem.is_gated` becomes true for everything.
_WORK_NULLABLE_JSON_COLUMNS = frozenset({"verify", "attestation"})
# Everything except the primary key: what an update is allowed to touch.
# `unknown` is not in here on purpose — see migration 0002.
_WORK_MUTABLE = tuple(c for c in WORK_COLUMNS if c != "id")

SOP_COLUMNS: tuple[str, ...] = (
    "sop_id",
    "version",
    "title",
    "status",
    "purpose",
    "trigger",
    "entry_check",
    "inputs",
    "definition_of_done",
    "validation",
    "write_back",
    "common_mistakes",
    "next_sop",
    "executor",
    "tags",
    "author",
    "author_kind",
    "proposals",
    "superseded_by",
    "created_at",
)
_SOP_JSON_COLUMNS = frozenset({"common_mistakes", "tags", "proposals"})

# The v3 record. Every `ASOP` field is a column of the same name, asserted at
# import for the same reason `WORK_COLUMNS` is: a field with no column does not
# fail, it silently does not persist.
#
# `SOP_COLUMNS` stays above even though nothing reads or writes the `sops`
# table any more. The table stays — migration 0009 copies its rows forward as
# one-step ASOPs rather than rewriting them in place, so the legacy record is
# still there if a rollback ever needs it — and the assertion below is what
# keeps this file's description of that table true while it sits there. The
# row codecs that used it are gone with their callers.
#
# This is every column the TABLE has. The assertion is against it, so a field a
# future contract adds still fails the import until a migration gives it one.
ASOP_SCHEMA_COLUMNS: tuple[str, ...] = (
    "asop_id",
    "version",
    "title",
    "status",
    "task_type",
    "purpose",
    "trigger",
    "inputs",
    "roles",
    "constraints",
    "steps",
    # Chaining: v3.5 (asop-spec 0.5.0), then v3.6 (0.6.0). Migration 0011.
    "outcomes",
    "outputs",
    "handoffs",
    "on_escalate",
    "requires",
    "entry_gates",
    "rework",
    "author",
    "author_kind",
    "proposals",
    "superseded_by",
    "created_at",
)
# The columns THIS build reads and writes: the table's, narrowed to the fields
# the installed contract declares. The plane supports every published
# `asop-spec` from 0.4.0 (docs/asop.md has the matrix), and an older one simply
# does not model the newest columns. Detected from the dataclass, not from a
# version string, so what decides is the thing `_check_columns` asserts on.
_ASOP_DECLARED = frozenset(f.name for f in fields(ASOP))
# Columns the HUB owns on the `asops` table: not fields of the record contract, so
# not in `ASOP_SCHEMA_COLUMNS` (asserted against the dataclass) -- migration 0019.
HUB_ASOP_COLUMNS: tuple[str, ...] = ("provenance",)
ASOP_COLUMNS: tuple[str, ...] = (
    tuple(c for c in ASOP_SCHEMA_COLUMNS if c in _ASOP_DECLARED) + HUB_ASOP_COLUMNS
)
# Columns the table has and this contract cannot model. A row with a value in
# one is quarantined on read rather than read without it — see `_row_to_asop`.
_ASOP_UNMODELLED: tuple[str, ...] = tuple(c for c in ASOP_SCHEMA_COLUMNS if c not in _ASOP_DECLARED)
_ASOP_JSON_COLUMNS = frozenset({
    "inputs", "roles", "constraints", "steps", "proposals",
    "outcomes", "outputs", "handoffs", "on_escalate", "requires", "entry_gates", "rework",
})
# What an EMPTY value of each JSON column serialises to. `roles` is an object
# and the rest are arrays; one shared `or []` would have written `[]` into a
# column every reader decodes as a mapping. `on_escalate` is the one whose empty
# value is NULL: it is one optional record, not a list of them.
_ASOP_JSON_EMPTY = {
    "inputs": [], "roles": {}, "constraints": [], "steps": [], "proposals": [],
    "outcomes": [], "outputs": [], "handoffs": [], "on_escalate": None, "requires": [],
    "entry_gates": [], "rework": [],
}


def _check_columns(dataclass_type, columns: Sequence[str]) -> None:
    declared = {f.name for f in fields(dataclass_type)}
    missing = declared - set(columns)
    if missing:
        raise AssertionError(
            f"{dataclass_type.__name__} has field(s) {sorted(missing)} with no "
            f"column in the SQLite backend. Add them to the schema (a new "
            f"migration) and to the column tuple — a field with no column does "
            f"not fail, it silently does not persist."
        )


_check_columns(WorkItem, WORK_COLUMNS)
_check_columns(SOP, SOP_COLUMNS)
_check_columns(ASOP, ASOP_SCHEMA_COLUMNS)


def _quote(column: str) -> str:
    """`trigger` is a SQLite keyword. Quote every identifier, not just that one."""
    return f'"{column}"'


def connect(path: str | Path) -> AnyConnection:
    """Open the durable store, migrated, in autocommit so BEGIN is explicit.

    `isolation_level=None` because every write here is wrapped in an explicit
    `BEGIN IMMEDIATE`. Leaving Python's implicit transaction handling on would
    mean the transaction that matters starts somewhere the code does not say.

    `path` is a Postgres DSN when `AGENTCO_DB` names one — `agentco/stores.py`
    hands the same string to `SqlQueue`/`SqlSopLibrary` that it hands to
    `db.connect` for the registry tables, because "one file for both" is the
    storage design, and a DSN is that file's equivalent for this backend. See
    `agentco/pgadapter.py` for what changes and what does not.
    """
    if is_postgres_target(path):
        conn: AnyConnection = PgConnection(str(path))  # pyright: ignore[reportAssignmentType] -- see db.AnyConnection
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        migrations.apply(conn)
        return conn
    sqlite_path = Path(path)
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(sqlite_path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    migrations.apply(conn)
    return conn


class _SqlBacked:
    """Connection ownership and the one write-transaction primitive.

    **One connection per store, serialised by one lock.** The connection is
    opened `check_same_thread=False` — the HTTP app is a threaded server
    holding one store object — and a connection has exactly one transaction.
    Two threads issuing `BEGIN IMMEDIATE` on it are therefore not two writers
    contending for the database (which SQLite handles, and which the
    twelve-process race in `tests/test_sqlstore.py` proves); they are two
    callers contending for the same session, and the second gets `cannot start
    a transaction within a transaction` — with the first one's transaction
    still open and now carrying the second's half-written intent.

    The lock is the simplest correct answer for this design, and the
    alternative was considered and rejected: a connection per thread would
    make `BEGIN IMMEDIATE` genuinely concurrent, but it also fragments the CAS
    story — the fenced compare-and-swap is documented and tested as one
    transaction on one connection, and thread-local connections turn "the
    write lock is held across the read" into a claim about whichever
    connection this thread happened to get. Contention here is per-process and
    already bounded by SQLite's single-writer rule; the lock costs nothing the
    database was not going to charge anyway.

    It is an `RLock` because the SOP library nests: `_locked()` opens the
    transaction and the read and write inside it take the same lock. A plain
    `Lock` would turn that into a silent hang, which is the one failure mode
    worse than the error it replaces.
    """

    def _open(self, path: str | Path) -> None:
        # A Postgres DSN is not a filesystem path — `Path("postgresql://...")`
        # would not fail here, but `path.parent.mkdir(...)` two lines into
        # `connect()` would try to create a directory named `postgresql:`.
        # `.path` is kept as the raw string for that case; every existing use
        # of `.path` (tests comparing it to a `tmp_path` file, `jsonl_queue`
        # reading it as a file) is on the SQLite/JSONL side, never on a DSN.
        self.path = path if is_postgres_target(path) else Path(path)
        # Before the connection: a caller that raced `_open` must never find
        # the attribute missing.
        self._tx_lock = threading.RLock()
        self._conn = connect(self.path)

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        """One mutation, one transaction. `BEGIN IMMEDIATE`, so the write lock
        is taken before the read that the write is conditioned on.

        A raising body rolls back and leaves the database byte-identical,
        which is what makes the CAS and the fence safe to express as ordinary
        exceptions — the same property the JSONL store gets from doing its
        read-modify-write inside one flock.

        Held for the whole transaction, `BEGIN` through `COMMIT`: the lock is
        what makes "one transaction" true of the connection and not merely of
        the SQL text.
        """
        with self._tx_lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    @contextmanager
    def _read_tx(self) -> Iterator[sqlite3.Connection]:
        """A read that must not observe another thread's open transaction.

        The connection is shared, so a SELECT issued while another thread is
        mid-`_write_tx` reads that thread's UNCOMMITTED rows — it is the same
        session, not a second reader. Reads therefore queue behind writes on
        the same lock rather than being merely "atomic enough".
        """
        with self._tx_lock:
            yield self._conn

    def close(self) -> None:
        self._conn.close()


# --------------------------------------------------------------------------- #
# Work items
# --------------------------------------------------------------------------- #


def _item_to_row(item: WorkItem) -> dict:
    row = {}
    for column in WORK_COLUMNS:
        value = getattr(item, column)
        if column == "status":
            value = item.status.value
        elif column in _WORK_NULLABLE_JSON_COLUMNS:
            value = None if value is None else json.dumps(value)
        elif column in _WORK_JSON_COLUMNS:
            value = json.dumps(value if value is not None else ([] if column != "metadata" else {}))
        row[column] = value
    return row


def _row_to_dict(row: sqlite3.Row) -> dict:
    """A stored row as the plain dict shape the JSONL store hands around.

    Unknown fields are merged back in at the top level so that a newer
    writer's column is visible to anything walking raw rows, exactly as it
    would be in a JSONL line.
    """
    out = dict(json.loads(row["unknown"] or "{}"))
    for column in WORK_COLUMNS:
        value = row[column]
        if column in _WORK_NULLABLE_JSON_COLUMNS:
            out[column] = None if value is None else json.loads(value)
        elif column in _WORK_JSON_COLUMNS:
            out[column] = json.loads(value)
        else:
            out[column] = value
    return out


class SqlQueue(_SqlBacked, Queue):
    """The work queue on SQLite. Same protocol, different storage underneath."""

    def __init__(self, path: Path | str = "agentco.sqlite3", verifiers: Optional[Sequence[str]] = None,
                 humans: Optional[Sequence[str]] = None,
                 adjudicators: Optional[Sequence[str]] = None):
        self._open(path)
        # One call, so a declaration added to the base reaches this backend
        # too — see `Queue.declare` for the two times it did not.
        self.declare(verifiers=verifiers, humans=humans, adjudicators=adjudicators)
        # Empty for the same reason it is empty on the JSONL side after a
        # read: a row this version cannot MODEL is not a quarantined line.
        # `Queue._read_all` says so at length — such a row is dropped from the
        # modelled set and left in place, and counting it here would report it
        # twice. `_read_raw` therefore returns no quarantine, and the write
        # paths refuse the row by name instead. What genuinely cannot happen
        # here is the JSONL case this list exists for: a byte sequence that is
        # not a record at all.
        self.quarantined: list[bytes] = []

    # -- storage ---------------------------------------------------------

    def _locked(self):  # pragma: no cover - guarded by _write_all below
        raise NotImplementedError(
            "SqlQueue does not use the file lock; mutations go through "
            "_write_tx (BEGIN IMMEDIATE). Reaching here means an inherited "
            "code path was not overridden."
        )

    def _write_all(self, rows, quarantined=()):  # pragma: no cover - see above
        raise NotImplementedError(
            "SqlQueue has no whole-store rewrite. Every mutation is a targeted "
            "UPDATE inside _mutate; a caller that wanted to replace the store "
            "wholesale is a caller that has not been ported."
        )

    def _row(self, item_id: str) -> Optional[sqlite3.Row]:
        with self._read_tx() as conn:
            return conn.execute(
                "SELECT * FROM work_items WHERE id = ?", (item_id,)
            ).fetchone()

    def _read_raw(self) -> tuple[list[dict], list[bytes]]:
        with self._read_tx() as conn:
            # `rowid` is SQLite's implicit, UPDATE-stable insertion-order
            # column; Postgres has no equivalent (`ctid` moves on every
            # UPDATE, which this table gets constantly via leases and
            # results) so migration 0008 adds `ordinal`, an identity column,
            # for exactly this ORDER BY. See that migration's docstring.
            order_col = "ordinal" if getattr(conn, "dialect", "sqlite") == "postgres" else "rowid"
            rows = conn.execute(f"SELECT * FROM work_items ORDER BY {order_col}").fetchall()
        return [_row_to_dict(r) for r in rows], []

    def _scan(self):
        # No line of bytes exists to preserve here (see `__init__`): pair each
        # row with None so `Queue._read_all` quarantines nothing for it.
        rows, quarantined = self._read_raw()
        return [(row, None) for row in rows], quarantined

    # -- creation --------------------------------------------------------

    def create(
        self,
        title: str,
        *,
        requires: Sequence[str] = (),
        blocked_by: Sequence[str] = (),
        assigned_agent: Optional[str] = None,
        natural_key: Optional[str] = None,
        source: Optional[str] = None,
        source_id: Optional[str] = None,
        kind: Optional[str] = None,
        subject: Optional[str] = None,
        period: Optional[str] = None,
        metadata: Optional[dict] = None,
        verify: Optional[dict] = None,
        by_plane: bool = False,
        filed_by: Optional[str] = None,
    ) -> WorkItem:
        """One item, with the same loud duplicate suppression as the JSONL store.

        The lookup and the insert are one `BEGIN IMMEDIATE` transaction, and
        the unique partial index on `natural_key` is the rule underneath —
        so a concurrent create with the same key converges on one row whether
        or not the check saw it.

        Construction — the natural key and the gate validation — is
        `work.build_item`, shared with the JSONL path. A second copy of those
        rules here is the drift this backend is most likely to introduce, and
        it would show up as a gate refused on one backend and stored on the
        other.
        """
        item = build_item(
            title,
            requires=requires,
            blocked_by=blocked_by,
            assigned_agent=assigned_agent,
            natural_key=natural_key,
            source=source,
            source_id=source_id,
            kind=kind,
            subject=subject,
            period=period,
            metadata=metadata,
            verify=verify,
            by_plane=by_plane,
            filed_by=filed_by,
        )
        key = item.natural_key

        with self._write_tx() as conn:
            if key:
                if getattr(conn, "dialect", "sqlite") == "postgres":
                    # `BEGIN IMMEDIATE`'s whole-database write lock is what
                    # makes the check-then-insert below safe on SQLite: a
                    # second `create()` racing on the SAME key cannot even
                    # start its own SELECT until this transaction commits, so
                    # it always sees whichever row won. Postgres's plain
                    # `BEGIN` has no such lock, and `SELECT ... FOR UPDATE`
                    # (the fix used in `_mutate` for the analogous claim race)
                    # does not apply here — there is no ROW yet for a
                    # genuinely new key, so there is nothing to lock. What
                    # serialises two creates racing on the SAME key instead is
                    # a lock on the KEY ITSELF: `pg_advisory_xact_lock` takes
                    # it now and releases it automatically at this
                    # transaction's COMMIT or ROLLBACK, never left dangling.
                    # Scoped to one key, not the whole table — an unrelated
                    # `create()` under a different key is not serialised
                    # against this one, matching SQLite's own behaviour under
                    # WAL for anything that is not this specific contest.
                    conn.execute("SELECT pg_advisory_xact_lock(hashtext(?)::bigint)", (key,))
                existing_row = conn.execute(
                    "SELECT * FROM work_items WHERE natural_key = ?", (key,)
                ).fetchone()
                if existing_row is not None:
                    try:
                        existing = WorkItem.from_json(json.dumps(_row_to_dict(existing_row)))
                    except (ValueError, TypeError) as exc:
                        # The same boundary `work.py` holds on the JSONL side,
                        # in the same words. `status` is a TEXT column, so a
                        # newer writer's value is stored happily and only fails
                        # when this version tries to model it — and it fails
                        # here, on the duplicate scan, which means filing ANY
                        # item whose natural key matches would otherwise die
                        # with a bare enum error and duplicate suppression
                        # would stop working. It is the one thing the key
                        # exists to do.
                        raise WorkError(
                            f"cannot suppress a duplicate of {key!r}: the "
                            f"existing row is not readable by this version "
                            f"({type(exc).__name__}: {exc}). The row is "
                            f"preserved in the database. Creating a second item "
                            f"under the same key would be worse than refusing "
                            f"— upgrade, or repair the row."
                        ) from exc
                    print(
                        f"[work] DUPLICATE-SUPPRESSED key={key!r} "
                        f"title={title!r} held-by={existing.id}",
                        file=sys.stderr,
                    )
                    existing.metadata = dict(existing.metadata or {})
                    existing.metadata["natural_key_conflict"] = True
                    return existing

            def lookup(item_id: str) -> Optional[dict]:
                found = conn.execute(
                    "SELECT * FROM work_items WHERE id = ?", (item_id,)
                ).fetchone()
                return _row_to_dict(found) if found is not None else None

            def count_children(parent_id: str) -> int:
                # Counted in Python over every row's metadata, the way the
                # JSONL store counts — one rule for what a child IS beats two.
                # A LIKE pre-filter on the serialised JSON was considered and
                # rejected: a newer writer's spacing would make it undercount,
                # and an undercount here is a bound that silently stopped
                # holding. Creates are not the hot path; claims are.
                rows = conn.execute(
                    "SELECT metadata FROM work_items WHERE metadata IS NOT NULL"
                ).fetchall()
                return sum(
                    1 for r in rows
                    if is_child_row({"metadata": json.loads(r["metadata"] or "{}")}, parent_id)
                )

            parent_ref = (item.metadata or {}).get(PARENT_KEY)
            if (getattr(conn, "dialect", "sqlite") == "postgres"
                    and isinstance(parent_ref, str) and parent_ref.strip()):
                # The decomposition check below is a read-modify-write of the
                # PARENT: count its children, then append to its `blocked_by`.
                # SQLite's `BEGIN IMMEDIATE` serialises that whole span; a
                # plain Postgres `BEGIN` does not, so two creates under one
                # parent both counted six, both inserted, and the second
                # `blocked_by` write overwrote the first — a cap exceeded and a
                # parent that could close with a child open (R18). Locking the
                # parent ROW first serialises exactly the creates that contend
                # (and a concurrent close of that parent, which updates the
                # same row); under READ COMMITTED every statement after the
                # lock is granted sees the winner's committed child and list.
                # Taken after the natural-key lock above, never before it, so
                # the two locks are always acquired in one order.
                conn.execute("SELECT id FROM work_items WHERE id = ? FOR UPDATE", (parent_ref,))
            blocked_parent = enforce_decomposition(
                item, lookup=lookup, count_children=count_children
            )
            if blocked_parent is not None:
                parent = lookup(blocked_parent)
                assert parent is not None  # `enforce_decomposition` named a parent that exists
                blocked = sorted(set(parent.get("blocked_by") or []) | {item.id})
                conn.execute(
                    "UPDATE work_items SET blocked_by = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(blocked), _iso(_now()), blocked_parent),
                )
            row = _item_to_row(item)
            conn.execute(
                f"INSERT INTO work_items ({', '.join(WORK_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in WORK_COLUMNS)})",
                tuple(row[c] for c in WORK_COLUMNS),
            )
        # The SQL backend overrides `create` wholesale, so the announcement has
        # to be repeated here rather than inherited. A backend that filed work
        # silently while the other announced it is the shape of drift the
        # conformance suite exists to catch — and did, for this very change.
        self._announced_filed(item)
        return item

    def _ready_candidates(self) -> tuple[list[WorkItem], set[str]]:
        """Two indexed reads over the WORKING SET, instead of one scan of all history.

        `ready()` only ever admits PENDING, or IN_PROGRESS whose lease has
        lapsed, so every terminal row the base implementation decodes is work
        done to be thrown away — and terminal rows are the ones that accumulate
        forever. `idx_work_status` (migration 0001) is what makes the first
        query cheap; the second asks about a BOUNDED set, the blocker ids the
        candidates actually name, which is usually empty and never larger than
        the candidates themselves.

        Same answers as the base version, by construction: the candidate filter
        is the same predicate `ready()` applies next, and `unmet_blockers` only
        tests membership for an item's own blockers, so ids nothing depends on
        cannot change a result.
        """
        with self._read_tx() as conn:
            # VERIFY_FAILED too: a could-not-evaluate item is offered for a
            # re-run (`work.rerun_pending`), and `ready()` decides which are.
            rows = conn.execute(
                "SELECT * FROM work_items WHERE status IN (?, ?, ?)",
                (WorkStatus.PENDING.value, WorkStatus.IN_PROGRESS.value, WorkStatus.VERIFY_FAILED.value),
            ).fetchall()
            items = [WorkItem.from_json(json.dumps(_row_to_dict(r))) for r in rows]

            wanted = {b for i in items for b in (i.blocked_by or ())}
            if not wanted:
                return items, set()
            placeholders = ", ".join("?" for _ in wanted)
            done_rows = conn.execute(
                f"SELECT id, status FROM work_items WHERE id IN ({placeholders})",
                tuple(wanted),
            ).fetchall()
        return items, {r["id"] for r in done_rows if releases_blockers(r["status"])}

    # -- the one mutation primitive --------------------------------------

    def _mutate(self, item_id: str, change: Callable[[WorkItem], dict],
                cascade: Optional[Callable[[list[dict], dict], dict]] = None) -> Optional[WorkItem]:
        """Read-modify-write as ONE transaction. `change` may raise to abort.

        `cascade` reaches items other than the target inside the SAME
        transaction — see `Queue._mutate` for why it exists and why it is a
        parameter. The extra rows are read only when a cascade is supplied, so
        the ordinary claim/report path still touches exactly one row.

        Every lease operation inherited from `Queue` — claim, report, reap —
        is expressed in terms of this, so this is the single place the fenced
        CAS has to be right.

        **`FOR UPDATE` on Postgres, nothing extra on SQLite.** SQLite's
        `BEGIN IMMEDIATE` (`_write_tx`) takes a whole-database write lock
        before this SELECT runs, so two racing claims are fully serialised:
        the second one's SELECT does not start until the first's transaction
        has committed, and it therefore sees the lease already held — `cas()`
        raises the ordinary `LeaseError`, "someone else got it first". Under
        Postgres's default READ COMMITTED with a plain `BEGIN`, there is no
        such lock: two concurrent transactions could both SELECT the row
        while it is still unleased, both decide (correctly, on what they each
        read) to grant the lease, and only then discover the conflict at the
        UPDATE — which the compare-and-swap WHERE clause does catch, but as a
        `WorkError` ("matched 0 rows"), not the clean `LeaseError` a caller
        expects for a lost race (see `tests/test_sqlstore.py`'s twelve-process
        test, which asserts every loser comes back with `won=False`, never an
        exception). `SELECT ... FOR UPDATE` closes that gap the same way
        `BEGIN IMMEDIATE` does: the second transaction's SELECT blocks until
        the first commits, then re-reads the row's now-current (leased)
        state, so `cas()` sees what SQLite's readers see and raises the same
        `LeaseError`. A row-level lock, not `pg_advisory_xact_lock` or a
        table lock — the contested resource is this one row, and locking
        anything wider would serialise claims on UNRELATED items too, which
        SQLite's own design does not do either (WAL lets readers and writers
        on different rows proceed; only this specific race needs blocking).
        """
        with self._write_tx() as conn:
            suffix = " FOR UPDATE" if getattr(conn, "dialect", "sqlite") == "postgres" else ""
            row = conn.execute(
                f"SELECT * FROM work_items WHERE id = ?{suffix}", (item_id,)
            ).fetchone()
            if row is None:
                return None
            try:
                target = WorkItem.from_json(json.dumps(_row_to_dict(row)))
            except (ValueError, TypeError) as exc:
                # `_read_all` tolerates this row and every write path must
                # refuse it — a row this version cannot model is not a row it
                # may act on. Raising inside the transaction rolls it back, so
                # the refusal writes nothing.
                raise WorkError(
                    f"cannot act on {item_id}: its stored row is not readable "
                    f"by this version ({type(exc).__name__}: {exc}). The row is "
                    f"preserved in the database. Upgrade, or repair the row — "
                    f"this version must not overwrite a record it cannot "
                    f"understand."
                ) from exc
            # What the row looked like when the decision was made. The UPDATE
            # is conditioned on both, so if the row moved between the SELECT
            # and the UPDATE the write does not land — and the mismatch is
            # raised rather than counted as success.
            seen_attempt = target.lease_attempt
            seen_updated = target.updated_at

            updates = change(target)  # may raise; nothing written yet
            for key, value in updates.items():
                setattr(target, key, value)
            target.updated_at = _iso(_now())

            new_row = _item_to_row(target)
            assignments = ", ".join(f"{_quote(c)} = ?" for c in _WORK_MUTABLE)
            cursor = conn.execute(
                f"UPDATE work_items SET {assignments} "
                f"WHERE id = ? AND lease_attempt = ? AND updated_at = ?",
                (
                    *(new_row[c] for c in _WORK_MUTABLE),
                    item_id,
                    seen_attempt,
                    seen_updated,
                ),
            )
            if cursor.rowcount != 1:
                # Cannot happen while BEGIN IMMEDIATE holds the write lock
                # across the read. It is checked anyway because the failure it
                # would otherwise produce is the silent one: a mutation that
                # reports success and wrote nothing.
                raise WorkError(
                    f"compare-and-swap on {item_id} matched {cursor.rowcount} "
                    f"rows, expected exactly 1 — the row moved between the read "
                    f"and the write inside a transaction that should have made "
                    f"that impossible. Nothing was written."
                )
            if cascade is not None:
                # Read the tree only now: a run container is identified by a
                # pin in its metadata JSON, which has no column and therefore
                # no index, and paying a scan on every lease report to catch
                # the one report that closes a run would be the wrong trade.
                rows = [_row_to_dict(r) for r in
                        conn.execute("SELECT * FROM work_items").fetchall()]
                for row in rows:
                    if row.get("id") == item_id:
                        row.update(json.loads(target.to_json()))
                for other_id, other_updates in cascade(rows, {item_id: updates}).items():
                    other = conn.execute(
                        "SELECT * FROM work_items WHERE id = ?", (other_id,)
                    ).fetchone()
                    if other is None:  # pragma: no cover - it was just read
                        continue
                    closing = WorkItem.from_json(json.dumps(_row_to_dict(other)))
                    for key, value in other_updates.items():
                        setattr(closing, key, value)
                    closing.updated_at = _iso(_now())
                    closing_row = _item_to_row(closing)
                    conn.execute(
                        f"UPDATE work_items SET {assignments} WHERE id = ?",
                        (*(closing_row[c] for c in _WORK_MUTABLE), other_id),
                    )
            return target


# --------------------------------------------------------------------------- #
# SOPs
# --------------------------------------------------------------------------- #


def _asop_to_row(asop: ASOP) -> tuple:
    values = []
    for column in ASOP_COLUMNS:
        if column == "provenance":
            pointer = provenance_of(asop)
            values.append(json.dumps(pointer, sort_keys=True) if pointer else None)
            continue
        value = getattr(asop, column)
        if column == "status":
            value = asop.status.value
        elif column == "steps":
            value = json.dumps([asdict(step) for step in value or []])
        elif column in _ASOP_JSON_COLUMNS:
            empty = _ASOP_JSON_EMPTY[column]
            # An empty `on_escalate` is SQL NULL, not the JSON text `null`.
            value = json.dumps(value) if value else (None if empty is None else json.dumps(empty))
        values.append(value)
    return tuple(values)


def _row_to_asop(row: sqlite3.Row) -> ASOP:
    """One row as an `ASOP`, or a `ValueError` the caller quarantines.

    **A value in a column the installed contract does not model quarantines the
    row.** The record schema is closed (the spec's MIGRATION.md, v3.6): a reader
    that dropped an entry gate or a rework bound it did not understand would run
    the procedure without it — and here would also write it back without it on
    the next authoring call, because `_write_all` rewrites the table. Quarantine
    carries the row through verbatim and makes `revise()` refuse, which is the
    loud outcome rather than the lossy one.
    """
    keys = row.keys()
    for column in _ASOP_UNMODELLED:
        if column in keys and row[column] not in (None, "", "[]", "{}", "null"):
            raise ValueError(
                f"ASOP {row['asop_id']} v{row['version']} carries {column!r}, which "
                f"the installed asop-spec does not model. Upgrade asop-spec to read it."
            )
    data = dict(json.loads(row["unknown"] or "{}"))
    pointer = row["provenance"] if "provenance" in keys else None
    for column in ASOP_COLUMNS:
        if column == "provenance":
            continue
        value = row[column]
        if column in _ASOP_JSON_COLUMNS:
            value = json.loads(value) if value is not None else _ASOP_JSON_EMPTY[column]
        data[column] = value
    data["status"] = SopStatus(data["status"])
    data["steps"] = [Step(**step) for step in data.get("steps") or []]
    asop = ASOP(**{k: v for k, v in data.items() if k in _ASOP_DECLARED})
    if pointer:
        setattr(asop, PROVENANCE_KEY, validate_provenance(json.loads(pointer)))
    return asop


class SqlSopLibrary(_SqlBacked, SopLibrary):
    """The SOP library on SQLite.

    Only three things are overridden — the lock, the read, and the write —
    and the reason is different from the queue's. An SOP library is a version
    HISTORY: `revise()` computes the next version over the whole history,
    `activate()` demotes whichever version is currently active, and both are
    correct only if they see all of it at once. Every authoring method is
    already written as "read the history, change it, write it back under a
    lock", so replacing the lock with `BEGIN IMMEDIATE` and the file with a
    table gives the durable version with the version-numbering rules — the
    part that is genuinely subtle — untouched.

    The write is per ROW, never a rewrite of the table: an existing version is
    updated in place, a new one inserted, and nothing is ever deleted. A
    delete-all/re-insert is only as safe as the lock around it, and on
    Postgres the lock it had did not cover what mattered (R19) — so the write
    no longer depends on it to avoid destroying a committed version, and the
    `(asop_id, version)` primary key makes a reissued number fail loudly.
    """

    def __init__(self, path: Path | str = "agentco.sqlite3", protected_tags: Optional[Sequence[str]] = None,
                 actors: Optional[Sequence[str]] = None):
        self._open(path)
        # One call, so a declaration added to the base reaches this backend
        # too — see `SopLibrary.declare` for the two times it did not.
        self.declare(protected_tags=protected_tags, actors=actors)
        # Rows this version cannot model, as raw `sqlite3.Row`s. The JSONL
        # library keeps raw BYTES here for the same reason: the point is to
        # carry the record through untouched, and anything parsed enough to
        # be a `SOP` is by definition not what is in this list. `revise()`
        # only asks whether it is empty and how long it is, so the two shapes
        # satisfy the same contract.
        self.quarantined: list[sqlite3.Row] = []

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """`BEGIN IMMEDIATE`, plus on Postgres the lock it stands for (R19).

        Every authoring call reads the WHOLE history and decides from it — the
        next version number, which version to demote. On SQLite the write lock
        serialises that. On Postgres `FOR UPDATE` in `_read_all` locks only
        rows that exist: a create on an empty table locks nothing, a create
        beside an unrelated SOP contends on rows the other writer then
        replaces, and a waiter whose locked rows were deleted wakes up to an
        empty read. A transaction-scoped advisory lock is the whole-library
        exclusion `BEGIN IMMEDIATE` provides, released at COMMIT/ROLLBACK.

        Re-entrant by construction: a nested `_locked()` on the same thread
        runs on the same pinned connection (the adapter's depth counter), and
        Postgres advisory locks stack within a session, so the inner call
        acquires immediately rather than waiting on itself.
        """
        with self._write_tx() as conn:
            if getattr(conn, "dialect", "sqlite") == "postgres":
                conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext('agentco.asops:' || current_schema())::bigint)"
                )
            yield

    def _read_all(self) -> list[ASOP]:
        """Every readable version. An unreadable row is quarantined, not fatal.

        The parity that matters is with `SopLibrary._read_all`, which catches
        per LINE. Letting `_row_to_sop` raise out of here instead made ONE row
        written by a newer version — a `status` value this build has no name
        for, in a TEXT column that stores it happily — brick every SOP
        operation on the backend: `get`, `history`, `list_active`, `create`,
        `revise`, `activate`, all of which read through here.

        Populating `self.quarantined` is the other half, and it is not
        cosmetic: `revise()` refuses when it is non-empty, because the next
        version is `max(...) + 1` over what could be PARSED, so an invisible
        row silently frees its number for reissue to different text. With this
        list hardcoded empty, that refusal could never fire on this backend.

        **`FOR UPDATE` when called from inside `_locked()`, nothing extra as
        a plain read.** `create`/`revise`/`activate` all read the whole
        history and write it back inside one `_locked()` transaction — under
        SQLite's `BEGIN IMMEDIATE` that whole read-modify-write is already
        serialised against a second author, so two concurrent `revise()`
        calls cannot both compute the same "next version" number. Postgres's
        plain `BEGIN` gives no such guarantee, and this table has no targeted
        row to lock the way `_mutate` locks one work item — the read here IS
        the whole table. `conn.in_transaction` is how this method tells the
        two callers apart without a second method or a parameter every
        caller would have to remember to pass: true only when a `_locked()`
        block is already open (`get`/`history`/`list_active` call this
        outside one, and stay plain reads that do not block on an unrelated
        writer, matching SQLite/WAL's own readers-don't-block-writers
        behaviour there).
        """
        with self._read_tx() as conn:
            postgres = getattr(conn, "dialect", "sqlite") == "postgres"
            suffix = " FOR UPDATE" if postgres and conn.in_transaction else ""
            rows = conn.execute(f"SELECT * FROM asops ORDER BY asop_id, version{suffix}").fetchall()
        out: list[ASOP] = []
        quarantined: list[sqlite3.Row] = []
        for row in rows:
            try:
                out.append(_row_to_asop(row))
            except (ValueError, TypeError):
                quarantined.append(row)
        self.quarantined = quarantined
        return out

    def _write_all(self, asops: Sequence[ASOP], quarantined: Sequence = ()) -> None:
        """Write the history back, row by row. Called only inside `_locked`.

        **Never a delete.** What stood here was `DELETE FROM asops` and a
        re-insert of what the caller had read, which made "every version
        survives" a property of the lock rather than of the write: under
        Postgres's READ COMMITTED a second author could read a stale or empty
        history and then delete versions another author had already committed,
        and reuse their numbers (R19). Now an existing `(asop_id, version)` is
        UPDATEd in place and anything new is INSERTed; a version the caller did
        not pass is left exactly as it is. A version number can therefore never
        be freed, and the primary key turns any attempt to issue one twice into
        an error instead of an overwrite.

        Two things the `SOP` dataclass cannot carry survive untouched as a
        consequence, with no read-back needed:

          * **`unknown`**, per version — never in the UPDATE's column list, so
            a newer writer's fields stay on the row (migration 0002's promise).
          * **Quarantined rows** — already in the table, never deleted, so the
            raw bytes stay where they are. One the table somehow lacks is
            re-inserted verbatim with every column, as before.
        """
        keys = ("asop_id", "version")
        settable = tuple(c for c in ASOP_COLUMNS if c not in keys)
        update = (
            f"UPDATE asops SET {', '.join(f'{_quote(c)} = ?' for c in settable)} "
            f"WHERE asop_id = ? AND version = ?"
        )

        def insert_for(columns: Sequence[str]) -> str:
            quoted = ", ".join(_quote(c) for c in columns)
            placeholders = ", ".join("?" for _ in columns)
            return f"INSERT INTO asops ({quoted}) VALUES ({placeholders})"

        insert = insert_for(ASOP_COLUMNS + ("unknown",))
        raw_columns = ASOP_SCHEMA_COLUMNS + HUB_ASOP_COLUMNS + ("unknown",)
        insert_raw = insert_for(raw_columns)
        with self._read_tx() as conn:
            present = {
                (row["asop_id"], row["version"])
                for row in conn.execute("SELECT asop_id, version FROM asops")
            }
            for asop in asops:
                values = dict(zip(ASOP_COLUMNS, _asop_to_row(asop)))
                if (asop.asop_id, asop.version) in present:
                    conn.execute(update, tuple(values[c] for c in settable) + (asop.asop_id, asop.version))
                else:
                    conn.execute(insert, tuple(values[c] for c in ASOP_COLUMNS) + ("{}",))
                    present.add((asop.asop_id, asop.version))
            for row in quarantined:
                if (row["asop_id"], row["version"]) not in present:
                    conn.execute(insert_raw, tuple(row[c] for c in raw_columns))
