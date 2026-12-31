"""Plain HTTP over one SQLite file and two JSONL stores. That is stage 1b.

    `POST /scope-claims`   — open a ScopeLease (the scope-model decision (docs/decisions/0001) scope model)
    `POST /snapshots`      — record a pointer + version token, never a body
    `POST /digests`        — a child hub's cadence-boundary rollup (ADR 0005); read back via /events
    `GET  /events?since=`  — the change feed, opaque resumable cursor

Plus two reads that are not new surface, because they are the same data
answering the questions stage 1d has to answer anyway:

    `POST /scope-claims/{uid}/release`  — the other half of claim_scope
                                          (the verb is open/renew/release)
    `GET  /metrics`                     — the adoption gate, latency, conflict precision

And the work queue and SOP library, which are here for one reason: every
surface that *delivers* something to a harness — the MCP server, `inject`, the
session hook — reads the stores off the local filesystem. So a queue could be
pushed to from any machine and pulled from only by a process sitting on the
registry's own disk, which is not a coordination layer for an organisation, it
is one for a laptop.

    `POST /work`                  — file an item (duplicate natural key = loud no-op)
    `POST /work/pull`             — claim the next ready item, fenced
    `POST /work/{id}/report`      — terminal outcome, fenced on the attempt
    `GET  /work?status=|ready=`   — the queue as it stands
    `POST /work/{id}/revise`      — the filer rewrites an open item's text
    `POST /sops`                  — author version 1 of an ASOP, as a draft
    `POST /sops/{id}/revise`      — the next version; this is how a lesson travels
    `POST /sops/{id}/activate`    — make one version the default for every reader
    `POST /sops/{id}/retire`      — withdraw it with no successor (human-only)
    `POST /sops/{id}/run`         — file a run: one bead per step, gates from the version
    `GET  /sops`, `GET /sops/{id}?version=`, `GET /sops/{id}/outcomes`
    `GET  /runs`, `GET /runs/{id}`, `POST /runs/{id}/promote`

On the default backend the queue and the library are FILES under an OS lock,
not tables. One process holds that lock, which is why the MCP server must not
be pointed at the same paths while this app is serving them — two writers is
the blindness the registry exists to remove, in a different store. With
`AGENTCO_DB` set (agentco/stores.py) they are tables in the registry database
instead, and that restriction lifts: concurrent writers are what the database
is for, and every mutation is a `BEGIN IMMEDIATE` transaction rather than a
whole-file rewrite.

**No admission chain, no kinds, no RBAC, no resource model.** Those are stage
2 and stage 2 only happens if the adoption gate passes (docs/roadmap.md). The handlers here are
deliberately thin: validate, write, record, respond.

Every request is timed and recorded — refusals included — because 1d's
numbers come from `calls` and a refused call is the most diagnostic row in
the table. `_handle` is the single seam that guarantees it: a handler cannot
return without its telemetry row, because the handler does not own the
response path.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import sqlite3
import time
import uuid
from typing import Any, Awaitable, Callable, Iterable, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from agentco import verifiers as verifiers_module
from agentco import auth, authz, chains, clearance as clearance_module, db, hubid, idempotency, ownership, wire, digests, divergence, envelope, events, leases, metrics, policy, snapshots, umbrella, views
from agentco import payload as pl
from agentco.errors import Refusal, Unauthenticated, human_required, transfer_refused
from agentco.keys import NaturalKeyError
from agentco.memory import memory_disabled, open_memory_store, resolve_hub_id
from agentco.memory import memory_enabled as memory_switch
from agentco.policy import RevisionPolicyError  # noqa: F401 - re-exported for tests
from agentco.refusals import classify
from agentco.sop import (
    CHAIN_FIELDS,
    PROVENANCE_KEY,
    asop_record,
    SopError,
    SopLibrary,
    resolve_sop_store,
)
from asop.sop import ASOP_TEXT_FIELDS
# The resolvers live in `agentco.stores` so the command line can use them without
# importing this module (and so FastAPI): issue #114. Re-exported here because
# `app.DB_ENV_VAR`, `app.resolve_operator` and the rest are existing public names.
from agentco.stores import (  # noqa: F401
    DB_ENV_VAR,
    DEFAULT_DB,
    DEFAULT_OPERATOR,
    OPERATOR_ENV_VAR,
    open_queue,
    open_sop_library,
    resolve_db_path,
    resolve_operator,
    resolve_registry_db,
)
from agentco.work import (
    answered_with,
    DEFAULT_LEASE_TTL_S,
    CapabilityError,
    DecompositionError,
    Queue,
    TERMINAL,
    WorkError,
    WorkStatus,
    parse_terminal_status,
    unknown_item,
    resolve_work_store,
)

# Derived, never hand-kept: a literal list here would silently drop any field
# added to the record contract, and the symptom is an ASOP that saves without
# the half the author just wrote. `steps` carries the gates, so the wire shape
# of a procedure is one object rather than a body plus a gate the filer supplies
# — which is the v3 change this list is the wire half of.
#
# The chaining fields (v3.5 hand-offs, v3.6 entry gates and rework) come from
# the installed contract's own `CHAIN_FIELDS`. They were missing from this list
# until a live chain run found every one of them dropped on the way in, with a
# 200; `tests/test_sop_wire_fields.py` now pins this list to the dataclass.
SOP_BODY_KEYS = (*ASOP_TEXT_FIELDS, "task_type", "inputs", "roles", "constraints",
                 "steps", "proposals", *CHAIN_FIELDS)

# The wire name → `SopLibrary.run` keyword for `POST /sops/{id}/run`. A literal
# argument list in the route dropped `blockedBy` with a 200 (found by the live
# wire probes, 2026-10-18), the same class as `SOP_BODY_KEYS` above.
# `tests/test_run_blocked_by.py` pins this map to `run`'s and `Queue.create`'s
# signatures, minus `RUN_NOT_ON_THE_WIRE`, so a new keyword fails a test.
RUN_BODY_FIELDS = {
    "inputs": "inputs", "bindings": "bindings", "version": "version", "title": "title",
    "metadata": "metadata", "blockedBy": "blocked_by", "requires": "requires",
    "naturalKey": "natural_key", "source": "source", "sourceId": "source_id",
    "kind": "kind", "subject": "subject", "period": "period", "ownerStore": "owner_store",
}
#: Keywords `run` or `Queue.create` accept that the route deliberately does not
#: read from the body, each with its reason.
RUN_NOT_ON_THE_WIRE = {
    "asop_id": "the path", "queue": "the plane's",
    "chain_pin": "resolved by the plane from `chain` (agentco/chains.py)",
    "verify": "refused: the gate belongs to the step",
    "assigned_agent": "steps are assigned by `bindings`; a run parent is never pulled",
    "by_plane": "plane-internal",
    "filed_by": "the signature: who filed the run, recorded on its owner record",
}

# Every route's body policy (agentco/wire.py): STRICT refuses an unknown key
# 422, LENIENT serves the request and reports `ignored`. Strict where a dropped
# key can silently remove a safety property; the reason travels in the refusal.
# Keys a route refuses BY NAME with its own code (author, adopted_by, ...) are
# `refused_by_name`, so that specific refusal is the one a caller sees. `tests/test_wire.py`
# fails on a route that is not declared here.
_IDENTITY = ("author", "author_kind")
ROUTE_BODIES: dict[tuple[str, str], "wire.Body"] = {
    ("GET", "/hub"): wire.lenient(),
    ("GET", "/views/me"): wire.lenient(),
    ("GET", "/views/umbrella"): wire.lenient(),
    ("GET", "/views/ritual"): wire.lenient(),
    ("GET", "/views/umbrella/ritual"): wire.lenient(),
    ("GET", "/work/{item_id}"): wire.lenient(),
    ("POST", "/scope-claims"): wire.strict(
        ("repo", "prefixes", "intent", "holder", "ttlSeconds", "idempotencyKey"),
        "a scope claim's paths, lease and idempotency key"),
    ("POST", "/scope-claims/{lease_uid}/release"): wire.lenient(("action",)),
    ("POST", "/snapshots"): wire.lenient(("artifactUri", "purpose", "ttlDays", "idempotencyKey")),
    ("POST", "/digests"): wire.lenient(("text", "generatedAt", "meta")),
    ("POST", "/work"): wire.strict(
        ("title", "requires", "blockedBy", "assignedAgent", "naturalKey", "source", "sourceId",
         "kind", "subject", "period", "metadata", "verify"),
        "a misspelt `verify` filed an ungated item"),
    ("POST", "/work/pull"): wire.strict(("capabilities", "ttlSeconds"), "the capabilities a claim is checked against"),
    ("POST", "/work/{item_id}/renew"): wire.strict(
        ("attempt", "ttlSeconds"), "the fence a renewal is conditioned on"),
    ("POST", "/work/{item_id}/report"): wire.strict(
        ("status", "attempt", "result", "idempotencyKey", "attestation"),
        "the fence, the idempotency key and the attestation"),
    ("POST", "/work/{item_id}/resolve"): wire.strict(
        ("outcome", "result", "until"), "the outcome an assignee settles an item with"),
    ("POST", "/work/{item_id}/answer"): wire.strict(
        ("text", "option", "idempotencyKey"), "what an assignee said, and the key that makes a retry one answer"),
    ("POST", "/work/{item_id}/revise"): wire.strict(
        ("title", "description", "expected_version", "idempotencyKey"),
        "an item's new text, the version it was read at, and the key that makes a retry one revision"),
    ("POST", "/work/{item_id}/adjudicate"): wire.strict(
        ("verdict", "evidence", "idempotencyKey"), "the adjudication record and its idempotency key",
        refused_by_name=("adjudicator", "by")),
    ("POST", "/answers"): wire.strict(
        ("envelope", "signature"), "the signed answer: a dropped key changes what was signed"),
    ("GET", "/answers/{key_id}/{nonce}"): wire.lenient(),
    ("GET", "/answers/held"): wire.lenient(),
    ("POST", "/gates/reassign"): wire.strict(
        ("from", "to", "reason", "items"), "who a gate names: a dropped key could move the wrong gates"),
    ("POST", "/work/{item_id}/attest"): wire.strict(
        ("attestation", "capabilities", "adjudication", "epoch", "verifyAttempt", "idempotencyKey"),
        "the gate's evidence, the ownership epoch, the verify attempt and the idempotency key"),
    ("POST", "/sops"): wire.strict(("title", *SOP_BODY_KEYS), "a procedure's gates and chaining",
                                   refused_by_name=_IDENTITY),
    ("POST", "/sops/{sop_id}/revise"): wire.strict(("title", "idempotencyKey", PROVENANCE_KEY, *SOP_BODY_KEYS),
                                                    "a procedure's gates, chaining, provenance pointer and idempotency key",
                                                    refused_by_name=_IDENTITY),
    ("POST", "/sops/{sop_id}/activate"): wire.lenient(("version", "idempotencyKey"), refused_by_name=_IDENTITY),
    ("POST", "/sops/{sop_id}/retire"): wire.lenient(refused_by_name=_IDENTITY),
    ("POST", "/sops/{sop_id}/run"): wire.strict(
        (*RUN_BODY_FIELDS, "chain"), "a run's blockers, chain pin and bindings",
        refused_by_name=("verify", "gate")),
    ("POST", "/runs/{run_id}/promote"): wire.lenient(("taskType", "title"), refused_by_name=_IDENTITY),
    ("POST", "/runs/{run_id}/transfer"): wire.strict(
        ("to", "reason"), "who owns a run, by a recorded administrative act",
        refused_by_name=("by", "from", "epoch")),
    ("POST", "/runs/{run_id}/pack"): wire.strict(
        ("uri", "sha256"), "a run's pack reference — a location and a digest, never content"),
    ("POST", "/sops/{sop_id}/propose"): wire.lenient(refused_by_name=_IDENTITY),
    ("POST", "/chains/manifests"): wire.strict(("manifest",), "the pins a chain resolves from"),
    ("POST", "/chains/{chain}/adoptions"): wire.strict(
        ("to", "reason"), "a person's adoption record",
        refused_by_name=("impact", "adopted_by", "adopted_at", "from")),
    ("POST", "/approvals"): wire.strict(
        ("artefact", "digest", "subset"), "a person's approval — an absent `subset` approves every subject",
        refused_by_name=("approved_by", "approved_at")),
    # Shared memory (ADR 0006): writes are strict — a dropped `provenance`,
    # `label` or `expected_version` would weaken what the item record promises.
    ("POST", "/memory"): wire.strict(
        ("label", "layer", "space", "title", "body", "kind", "tags", "applies_to", "provenance",
         "idempotencyKey"),
        "an item's owner label, space and provenance"),
    ("POST", "/memory/{item_id}/space"): wire.strict(
        ("to", "expected_version"), "the space an item moves to and the version it was read at"),
    ("POST", "/memory/{item_id}/revise"): wire.strict(
        ("title", "body", "kind", "tags", "applies_to", "provenance", "expected_version",
         "idempotencyKey"),
        "an item's content and the version it was read at"),
    ("POST", "/memory/{item_id}/pin"): wire.strict(
        ("pinned", "review_by", "expected_version"), "the pinned class and its calendar review"),
    ("POST", "/memory/{item_id}/retire"): wire.strict(("expected_version",), "the version it was read at"),
    # The usefulness engine (M3): a trace credits items, so an asserted `outcome`
    # or a misspelt `invoked` must be refused, never ignored.
    ("POST", "/memory/traces"): wire.strict(
        ("workItemId", "invoked", "retrieved"), "credit: the plane derives the outcome, never the body"),
    ("POST", "/memory/replay"): wire.strict((), "a replay pass takes no options"),
    ("POST", "/memory/{item_id}/rate"): wire.strict(("rating",), "the owner's rating"),
    ("POST", "/memory/{item_id}/revive"): wire.strict((), "a revival takes no options"),
    ("POST", "/memory/{item_id}/reconsolidate"): wire.strict((), "a reconsolidation takes no options"),
    **{("GET", path): wire.lenient() for path in (
        "/memory", "/memory/search", "/memory/clearance", "/memory/reviews", "/memory/{item_id}",
        "/memory/{item_id}/history", "/memory/{item_id}/state")},
    # Reads take no body. Lenient, so a stray body never fails a read.
    **{("GET", path): wire.lenient() for path in (
        "/events", "/work", "/sops/{sop_id}/outcomes", "/runs", "/runs/{run_id}",
        "/sops/{sop_id}/proposals", "/sops", "/sops/{sop_id}", "/chains/{chain}",
        "/chains/{chain}/impact", "/approvals", "/metrics", "/divergence")},
}

def _int(payload: dict, key: str, default: int) -> int:
    """Coerce one integer field, refusing rather than exploding (see `agentco/payload.py`).

    `int(payload.get(...))` on caller-supplied text raises ValueError, and
    `inf` raises OverflowError, which the generic handler renders as HTTP 500
    "this is a registry bug". Every integer that crosses the wire goes through
    here instead.
    """
    return pl.int_value(key, payload.get(key), default=default)


def _work_refusal(exc: Exception) -> Refusal:
    """The one classification, shared with the MCP surface — see agentco/refusals.py."""
    return classify(exc)


VIA_HEADER = "x-agentco-via"
VIA_OUTBOX = "outbox"
VIA_DIRECT = "direct"


def _observed_via(request: Request) -> str:
    """How this call reached us: `outbox` if the drainer said so, else `direct`.

    Not a guess. Anything arriving here IS a direct call from whatever signed
    it, unless the caller is the drainer relaying somebody else's line — and the
    drainer is the only thing that ever sets this header. An unrecognised value
    is treated as direct rather than stored, because a free-text transport
    column would be a dimension nobody can group by.

    The header is NOT covered by the signature and is therefore self-reported,
    exactly as `agentLabel` is. See migration 5 for why that is the right trade
    for this particular number.
    """
    claimed = (request.headers.get(VIA_HEADER) or "").strip().lower()
    return VIA_OUTBOX if claimed == VIA_OUTBOX else VIA_DIRECT


def _observed_label(request: Request, body: bytes) -> Optional[str]:
    """The caller's self-reported harness name, read defensively.

    Read from the body when it parses and from a header when it does not, so
    that the rows most worth attributing — the malformed ones, from somebody
    whose first attempt is going wrong — are not the only rows with no
    attribution. Never raises: this feeds a metric, and a metric that can fail a
    request is a liability rather than an instrument.
    """
    try:
        if body:
            parsed = json.loads(body)
            if isinstance(parsed, dict) and isinstance(parsed.get("agentLabel"), str):
                return auth.normalise_agent_label(parsed["agentLabel"])
    except Exception:  # noqa: BLE001 - see docstring
        pass
    header = request.headers.get("x-agentco-agent-label")
    try:
        return auth.normalise_agent_label(header) if header else None
    except Exception:  # noqa: BLE001
        return None


#: Largest request body this process will parse. Generous for the shapes this
#: API takes — a run filing, an attestation, a snapshot pointer are all small —
#: and far below anything that threatens the host.
MAX_BODY_BYTES = 1_000_000

def create_app(
    db_path: Optional[str] = None,
    keys: Optional[dict[str, str]] = None,
    operator: Optional[str] = None,
    work_store: Optional[str] = None,
    sop_store: Optional[str] = None,
    humans: Optional[Iterable[str]] = None,
    protected_tags: Optional[Iterable[str]] = None,
    verifiers: Optional[Iterable[str]] = None,
    adjudicators: Optional[Iterable[str]] = None,
    federated_children: Optional[Iterable[str]] = None,
    memory_store: Optional[str] = None,
    hub_id: Optional[str] = None,
    hub_clearance: Optional[dict] = None,
    clearances: Optional[dict] = None,
    spaces: Optional[dict] = None,
    memory_levels: Optional[Iterable[str]] = None,
    memory_enabled: Optional[bool] = None,
    stores: Optional[dict] = None,
    admins: Optional[Iterable[str]] = None,
    lease_max_age: Optional[int] = None,
    actor_routes: Optional[dict] = None,
    transports: Optional[dict] = None,
) -> FastAPI:
    """Build the ASGI app. `keys`/`operator` are injectable so tests need no env.

    `humans` is the set of actors the operator declares human — the revision
    policy exempts them and polices everyone else. Unset, it is read from
    `AGENTCO_HUMANS`; unset there too, it is empty and every reviser is an
    agent. `protected_tags` ADDS to the policy's defaults; it cannot remove them.
    `adjudicators` is the set of ROUTES allowed to judge a divergence
    (ASOP v3 §6.1); unset it is `AGENTCO_ADJUDICATORS`, and empty means only
    declared humans adjudicate.

    One connection for the process, shared across worker threads: SQLite in
    WAL mode with short transactions handles this, and a connection pool for a
    single-node stage-1 service is machinery in search of a problem.
    """
    conn = db.connect(resolve_db_path(db_path))
    # On the default backend the queue and the library are FILES, and one
    # process holds the lock — the same single-writer posture the container
    # documents for the registry DB, and the reason the MCP server must not be
    # pointed at these same paths while this app is serving them. With
    # `AGENTCO_DB` set they are tables in the registry's own database and that
    # restriction lifts, which is most of why the backend exists.
    queue = open_queue(work_store)
    library = open_sop_library(sop_store)
    # Shared memory (ADR 0006): the store, and the two clearances every read
    # and write of it is gated by — this hub's and the calling actor's. OFF by
    # default (AGENTCO_MEMORY): while off the store is never opened, and
    # `_handle` answers every /memory route `memory_disabled` before any handler.
    memory_on = memory_switch() if memory_enabled is None else bool(memory_enabled)
    memory = open_memory_store(memory_store, hub_id=hub_id) if memory_on else None
    walls = clearance_module.build(hub_clearance, clearances, memory_levels, spaces) if memory_on else None
    # Every write these two perform goes on the change feed, wired ONCE here
    # rather than at each handler. A harness following `GET /events?since=`
    # learns about new procedures and new work without asking the library or
    # the queue for everything they hold — which is what both of them do when
    # asked, and what a fleet of a hundred pollers cannot afford.
    queue.announce = library.announce = events.announcer(conn)
    # ADR 0008 §8 B1: a person with an enrolled key answers by envelope only.
    queue.envelope_required_for = envelope.required_for(conn)
    if memory is not None:
        # Off (AGENTCO_MEMORY), there is no store, so nothing can announce a
        # memory event: the feed never carries one.
        memory.announce = queue.announce
    # Who answers for each actor, read from the SAME key table that decides
    # whether they may sign at all. Passed as a callable so an offboarding has
    # one answer rather than two: the table is edited while this process runs,
    # and separation that only noticed at restart would disagree with
    # authentication, which notices on the next request.
    queue.owners = lambda: {
        name: ident.owner for name, ident in auth.load_identities().items() if ident.owner
    }
    declared_humans = frozenset(humans) if humans is not None else policy.humans_from_env()
    # The queue answers "who may adjudicate" and reads the same two
    # declarations. Injected rather than left to the environment for the
    # reason `verifiers` is: a test or an embedder that passed `humans=` and
    # then watched every adjudication refused would be debugging the wrong
    # layer.
    # The actors this registry can authenticate. A run's bindings must name
    # identities that will actually be able to pull the beads it files, and
    # the key file is where that is known — injected here for the same reason
    # `humans` is, so an embedder that passed `keys=` does not also have to
    # export the env var for the library to agree with the transport.
    library.actors = frozenset(keys) if keys is not None else frozenset(auth.load_keys())
    queue.humans = declared_humans
    # Run ownership (agentco/ownership.py): this hub's id, the external stores
    # and who speaks for each, and the admins who may transfer a run.
    queue.hub_id = resolve_hub_id(hub_id)
    if stores is not None:
        queue.stores = {str(k): frozenset(v) for k, v in stores.items()}
    if lease_max_age is not None:
        queue.lease_max_age = int(lease_max_age)
    declared_admins = frozenset(admins) if admins is not None else ownership.admins_from_env()
    # The one-time move to the spec's epoch count (ASOP 0.6.1 §7.2), before the
    # first request: marked per record, so every later start finds nothing.
    ownership.rebase_epochs(queue, apply=True)
    if adjudicators is not None:
        queue.adjudicators = frozenset(adjudicators)
    if verifiers is not None:
        # The `verify` capability is bound to these identities on claim and
        # verdict (agentco/policy.py `bind_capabilities`); unset, the queue read
        # ASOP_VERIFIERS itself. Empty resolves nobody on the verdict (only
        # declared humans may answer) and binds nothing on the claim, said aloud
        # by `agentco verifiers`.
        queue.verifiers = frozenset(verifiers)
    if protected_tags is not None:
        library.protected_tags = policy.DEFAULT_PROTECTED_TAGS | frozenset(
            t.lower() for t in protected_tags
        )
    # ADR 0005: fails CLOSED, unlike humans/verifiers — see digests.py's
    # module docstring for why an undeclared set means nobody may federate,
    # not everybody.
    declared_federators = (
        frozenset(federated_children)
        if federated_children is not None
        else digests.federators_from_env()
    )
    app = FastAPI(
        title="AgentCo scope + snapshot registry (stage 1b)",
        description=(
            "Scope claims, snapshot pointers, and a resumable change feed. "
            "Advisory only — nothing here blocks anyone's work."
        ),
    )
    app.state.conn = conn
    app.state.queue = queue
    app.state.hub_uid = hubid.ensure(conn)  # generated, persisted; `hub_id` stays a label
    app.state.keys = keys
    app.state.operator = resolve_operator(operator)
    # Per-actor route allowlist (agentco/authz.py): injected, or read from the
    # key table per request so an edit applies like a revocation.
    # `transports` (actor -> the person it acts for) injects transport-class
    # credentials the way `actor_routes` injects allowlists; otherwise the class
    # is read from the key table's `"class": "transport"` entries.
    app.state.routes = authz.build(actor_routes, transports=transports)
    app.state.ignored = wire.Ignored()
    app.state.memory_enabled = memory_on

    async def _handle(
        request: Request,
        verb: str,
        work: Callable[[str, dict], Awaitable[Any] | Any],
    ) -> JSONResponse:
        """Authenticate → run → record. The only path a response takes.

        Latency is measured around the handler body only, not around request
        parsing by the server, so the number means "server-side time for this
        verb" the way the published SLO is phrased.
        """
        started = time.perf_counter()
        # Bounded BEFORE it is buffered: the declared length is checked first,
        # and the stream is cut off the moment it passes the limit even when no
        # length was declared (chunked). An anonymous client can therefore make
        # this process hold at most MAX_BODY_BYTES, and no `calls` row is
        # written for it — the body must still be read before authentication
        # because the signature covers its digest, but nothing here parses it.
        too_large = Refusal(
            code="body_too_large",
            message=f"request body is over the limit of {MAX_BODY_BYTES} bytes",
            remediation=(
                "Send a pointer rather than a payload — snapshots take an "
                "artifactUri precisely so bodies stay small."
            ),
            http_status=413,
        )
        try:
            declared = int(request.headers.get("content-length", ""))
        except ValueError:
            declared = 0
        if declared > MAX_BODY_BYTES:
            return JSONResponse(too_large.to_dict(), status_code=413)
        chunks: list[bytes] = []
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > MAX_BODY_BYTES:
                return JSONResponse(too_large.to_dict(), status_code=413)
            chunks.append(chunk)
        body = b"".join(chunks)
        actor = "-"
        # `via` is a header read; the label parses the body, so it waits until
        # the caller has authenticated (a refusal after that point still gets
        # its label — the failed-auth rows are the only ones dropped).
        via = _observed_via(request)
        label: Optional[str] = None
        try:
            actor = auth.authenticate(
                dict(request.headers),
                request.method,
                request.url.path,
                body,
                keys=app.state.keys,
                # The query is part of what is signed now, canonicalised on both
                # ends so a proxy reordering parameters cannot invalidate it.
                # Without this, one captured `GET /events` replayed as any feed
                # query inside the timestamp window (known issue 6b).
                query=request.url.query,
            )
            label = _observed_label(request, body)
            # The route allowlist, straight after authentication and before any
            # body is read: a restricted credential learns nothing about the
            # body's validity, and no handler ever runs for it.
            app.state.routes.check(actor, verb)
            payload: dict = {}
            if body:
                try:
                    parsed = json.loads(body)
                except json.JSONDecodeError:
                    raise Refusal(
                        code="bad_json",
                        message="request body is not valid JSON",
                        remediation="Send a JSON object with Content-Type: application/json.",
                        http_status=400,
                    )
                if not isinstance(parsed, dict):
                    raise Refusal(
                        code="bad_json",
                        message="request body must be a JSON object",
                        remediation="Send a JSON object, not an array or scalar.",
                        http_status=400,
                    )
                payload = parsed

            # Both identity rules, enforced once, on every verb — including the
            # ones added later by someone who never read this function. A rule
            # applied per-handler is a rule the next handler forgets.
            auth.reject_actor_in_body(payload)
            payload["agentLabel"] = auth.normalise_agent_label(payload.get("agentLabel"))
            route = request.scope.get("route")
            if not app.state.memory_enabled and getattr(route, "path", "").startswith("/memory"):
                raise memory_disabled()
            policy = ROUTE_BODIES.get((request.method, getattr(route, "path", "")))
            ignored = wire.check(policy, payload, verb=verb, ignored=app.state.ignored) if policy else []

            result = work(actor, payload)
            if inspect.isawaitable(result):
                result = await result
            # A handler may answer with another success status (a held answer
            # is 202); the key never reaches the client.
            status_code = result.pop("_status", 200) if isinstance(result, dict) else 200
            if ignored and isinstance(result, dict):
                result = {**result, "ignored": ignored}
            elapsed = (time.perf_counter() - started) * 1000
            metrics.record_call(
                conn,
                verb=verb,
                actor=actor,
                status=str(result.get("state", "accepted")) if isinstance(result, dict) else "accepted",
                latency_ms=elapsed,
                agent_label=payload.get("agentLabel") or label,
                via=via,
            )
            return JSONResponse(result, status_code=status_code)

        except Refusal as refusal:
            if actor == "-" and isinstance(refusal, Unauthenticated):
                # An anonymous caller does not get to write rows (R13).
                return JSONResponse(refusal.to_dict(), status_code=refusal.http_status)
            elapsed = (time.perf_counter() - started) * 1000
            metrics.record_call(
                conn,
                verb=verb,
                actor=actor,
                status="refused",
                code=refusal.code,
                latency_ms=elapsed,
                agent_label=label,
                via=via,
            )
            return JSONResponse(refusal.to_dict(), status_code=refusal.http_status)

        except Exception as exc:  # noqa: BLE001 - fail loudly, but as JSON
            elapsed = (time.perf_counter() - started) * 1000
            metrics.record_call(
                conn,
                verb=verb,
                actor=actor,
                status="error",
                code=type(exc).__name__,
                latency_ms=elapsed,
                agent_label=label,
                via=via,
            )
            # Named, never swallowed — but named by an id, not by the exception
            # text. The text can carry a filesystem path, a host or a SQL
            # fragment, and goes to whoever asked. The detail stays in the
            # server log under the same id; the `calls` row records the type.
            correlation_id = uuid.uuid4().hex[:12]
            logging.getLogger("agentco.app").error(
                "internal_error %s verb=%s actor=%s", correlation_id, verb, actor, exc_info=exc
            )
            return JSONResponse(
                {
                    "state": "error",
                    "code": "internal_error",
                    "message": "the registry hit an unexpected error handling this request",
                    "correlationId": correlation_id,
                    "remediation": (
                        "This is a registry bug, not a problem with your request. Report it "
                        f"with correlationId {correlation_id}; the detail is in the server log."
                    ),
                },
                status_code=500,
            )

    @app.post("/scope-claims")
    async def post_scope_claim(request: Request) -> JSONResponse:
        def work(actor: str, payload: dict) -> dict:
            return leases.claim(
                conn,
                actor=actor,
                repo=pl.opt_str(payload, "repo", "") or "",
                prefixes=pl.opt_str_list(payload, "prefixes"),
                intent=pl.opt_str(payload, "intent", "") or "",
                holder=pl.opt_str(payload, "holder"),
                ttl_seconds=_int(payload, "ttlSeconds", leases.DEFAULT_TTL_S),
                agent_label=pl.opt_str(payload, "agentLabel"),
                idempotency_key=pl.opt_str(payload, "idempotencyKey"),
            )

        return await _handle(request, "claim_scope", work)

    @app.post("/scope-claims/{lease_uid}/release")
    async def post_release(lease_uid: str, request: Request) -> JSONResponse:
        def work(actor: str, payload: dict) -> dict:
            return leases.release(
                conn,
                actor=actor,
                lease_uid=lease_uid,
                action=pl.opt_str(payload, "action") or "released",
                agent_label=pl.opt_str(payload, "agentLabel"),
            )

        return await _handle(request, "release_scope", work)

    @app.post("/snapshots")
    async def post_snapshot(request: Request) -> JSONResponse:
        def work(actor: str, payload: dict) -> dict:
            return snapshots.take(
                conn,
                actor=actor,
                artifact_uri=payload.get("artifactUri", ""),
                purpose=payload.get("purpose", ""),
                # Read here as the MCP tool already did; unread, `ttlDays` was
                # accepted with a 200 and the default silently applied.
                ttl_days=_int(payload, "ttlDays", snapshots.DEFAULT_TTL_DAYS),
                agent_label=payload.get("agentLabel"),
                idempotency_key=pl.opt_str(payload, "idempotencyKey"),
            )

        return await _handle(request, "snapshot", work)

    @app.post("/digests")
    async def post_digest(request: Request) -> JSONResponse:
        def work(actor: str, payload: dict) -> dict:
            return digests.receive(
                conn,
                actor=actor,
                text=payload.get("text", ""),
                generated_at=payload.get("generatedAt"),
                meta=payload.get("meta"),
                agent_label=payload.get("agentLabel"),
                declared_federators=declared_federators,
            )

        return await _handle(request, "digest_receive", work)

    @app.get("/hub")
    async def get_hub(request: Request) -> JSONResponse:
        """The hub's generated id and its configured label (ADR 0008 §3.1)."""

        def work(actor: str, payload: dict) -> dict:
            return {"state": "accepted", "hubId": app.state.hub_uid, "label": queue.hub_id}

        return await _handle(request, "hub_get", work)

    @app.post("/answers")
    async def post_answer(request: Request) -> JSONResponse:
        """A person's signed answer to a human gate (ADR 0008 §3.3, agentco/envelope.py).

        `{"envelope": "<the payload's JSON text>", "signature": "<base64>"}`.
        The carrier is whoever signed the request; a transport-class credential
        carries only its own party's answers. Applied answers return the item;
        an answer in its grace window is HELD (202) with nothing touched.
        """

        def work(actor: str, payload: dict) -> dict:
            result = envelope.submit(
                conn, queue, envelope=payload.get("envelope"), signature=payload.get("signature"),
                via=actor, hub_uid=app.state.hub_uid,
                transport_party=app.state.routes.transport_party(actor),
            )
            body = {"state": "accepted" if result["state"] == "applied" else result["state"],
                    "answer": result["state"], "receipt": result["receipt"]}
            if result.get("item") is not None:
                body["item"] = result["item"]
            if result["state"] == "held":
                body["_status"] = 202
            return body

        return await _handle(request, "answer_submit", work)

    @app.get("/answers/held")
    async def get_answers_held(request: Request) -> JSONResponse:
        """Your answers held in the grace window, by slot and digest (ADR 0008 §8 S4).

        A transport reads its party's; anyone else reads their own. The verdict
        is never returned: confirming takes it from the partition's own record."""

        def work(actor: str, payload: dict) -> dict:
            person = app.state.routes.transport_party(actor) or actor
            held = envelope.held_for(conn, person)
            return {"state": "accepted", "held": held, "count": len(held)}

        return await _handle(request, "answer_held", work)

    @app.post("/gates/reassign")
    async def post_gates_reassign(request: Request) -> JSONResponse:
        """Move the open human gates naming one person to another (ADR 0008
        Decision 4). Declared human AND declared admin, as a run transfer is."""

        def work(actor: str, payload: dict) -> dict:
            if policy.kind_of(actor, declared_humans) != policy.HUMAN:
                raise human_required(
                    f"{actor!r} is not a declared human; only a person may reassign gates",
                    f"Ask a person listed in both {ownership.ADMINISTRATORS_ENV_VAR} and AGENTCO_HUMANS.",
                )
            if actor not in declared_admins:
                raise transfer_refused(
                    "administrator",
                    f"{actor!r} is a declared human but not a declared administrator",
                    f"Have a person the operator declared in {ownership.ADMINISTRATORS_ENV_VAR} record it.",
                    alias="capability_mismatch", http_status=403,
                )
            items = payload.get("items")
            if items is not None and (not isinstance(items, list) or not all(isinstance(i, str) for i in items)):
                raise Refusal(code="reassign_invalid", message="`items` is a list of item ids",
                              remediation="Omit it to move every open gate, or list the ids.", http_status=400)
            return {"state": "accepted", **ownership.reassign_gates(
                queue, from_=payload.get("from"), to=payload.get("to"), reason=payload.get("reason"),
                by=actor, at=events.now_iso(), humans=declared_humans, items=items)}

        return await _handle(request, "gate_reassign", work)

    @app.get("/answers/{key_id}/{nonce}")
    async def get_answer_receipt(key_id: str, nonce: str, request: Request) -> JSONResponse:
        """What became of one envelope — for the actor that carried it only."""

        def work(actor: str, payload: dict) -> dict:
            found = envelope.receipt(conn, key_id, nonce)
            if found is None or found["via"] != actor:
                # Someone else's receipt answers exactly as a missing one does.
                raise Refusal(code="unknown_receipt", message=f"no receipt {key_id}/{nonce} for {actor!r}",
                              remediation="Ask with the credential that carried the answer.",
                              http_status=404)
            return {"state": "accepted", "receipt": found}

        return await _handle(request, "answer_receipt", work)

    @app.get("/views/me")
    async def get_view_me(request: Request) -> JSONResponse:
        """The signer's lens: what is asked of them and what is theirs (ADR 0010).

        Takes no parameter. The viewer is the signature; a query that could
        name someone else would be the unfiltered `GET /work` under another
        name, so any parameter is refused rather than ignored.
        """

        def work(actor: str, payload: dict) -> dict:
            extra = sorted(request.query_params.keys())
            if extra:
                raise Refusal(
                    code="view_takes_no_parameter",
                    message=f"GET /views/me takes no parameter (got {extra})",
                    remediation=(
                        "Drop the parameters. The view is for the actor that signed the "
                        "request; to see another actor's view, sign as that actor."
                    ),
                    http_status=400,
                )
            return {
                "state": "accepted",
                "hubId": app.state.hub_uid,
                "label": queue.hub_id,
                **views.lens(queue, viewer=actor),
            }

        return await _handle(request, "view_me", work)

    @app.get("/views/umbrella")
    async def get_view_umbrella(request: Request) -> JSONResponse:
        """This hub as an umbrella: its own lens for the signer plus each member's (ADR 0017).

        Fail closed: no members file, no read; an actor the file does not list
        as a viewer, no read. Members are read live, signed with credentials
        THEY issued, and the result is returned, never stored.
        """

        async def work(actor: str, payload: dict) -> dict:
            if request.query_params.keys():
                raise Refusal(
                    code="view_takes_no_parameter",
                    message="GET /views/umbrella takes no parameter",
                    remediation="Drop the parameters. The view is for the actor that signed the request.",
                    http_status=400,
                )
            try:
                config = umbrella.load_config()
            except umbrella.UmbrellaConfigError as exc:
                raise Refusal(
                    code="umbrella_config_invalid",
                    message=str(exc),
                    remediation=f"Fix the file named by {umbrella.MEMBERS_ENV_VAR}; nothing was read.",
                    http_status=500,
                ) from exc
            if config is None:
                raise Refusal(
                    code="not_an_umbrella",
                    message="this hub declares no members",
                    remediation=f"Set {umbrella.MEMBERS_ENV_VAR} to a members file to make it an umbrella hub.",
                    http_status=404,
                )
            if actor not in config.viewers:
                raise Refusal(
                    code="umbrella_viewer_only",
                    message=f"{actor!r} is not a declared viewer of this umbrella",
                    remediation="Ask the umbrella's operator to list the actor under \"viewers\".",
                    http_status=403,
                )
            own = {"state": "accepted", "hubId": app.state.hub_uid, "label": queue.hub_id,
                   **views.lens(queue, viewer=actor)}
            # Blocking network reads: off the event loop.
            body = await run_in_threadpool(
                umbrella.view, config,
                umbrella={"hubId": app.state.hub_uid, "label": queue.hub_id}, own_lens=own,
                viewer=actor,
            )
            return {"state": "accepted", **body}

        return await _handle(request, "view_umbrella", work)

    def _ritual_since(request: Request):
        """The one parameter the ritual views take, required and ISO 8601; anything else is refused."""
        extra = sorted(k for k in request.query_params.keys() if k != "since")
        if extra:
            raise Refusal(
                code="view_takes_no_parameter",
                message=f"the ritual view takes only `since` (got {extra})",
                remediation="Drop the other parameters. The view is for the actor that signed the request.",
                http_status=400,
            )
        try:
            return views.parse_since(request.query_params.get("since"))
        except ValueError as exc:
            raise Refusal(
                code="ritual_since_invalid",
                message=str(exc),
                remediation="Send ?since=<ISO 8601>, e.g. the time of the last ritual.",
                http_status=400,
            ) from exc

    @app.get("/views/ritual")
    async def get_view_ritual(request: Request) -> JSONResponse:
        """The signer's ritual lens: open, decisions waiting, closed since `since` (ADR 0018).

        A sibling of `/views/me`, which stays parameterless. Titles and the
        decision `summary`/`options` only; never a body.
        """

        def work(actor: str, payload: dict) -> dict:
            since = _ritual_since(request)
            return {
                "state": "accepted",
                "hubId": app.state.hub_uid,
                "label": queue.hub_id,
                **views.ritual(queue, viewer=actor, since=since),
            }

        return await _handle(request, "view_ritual", work)

    @app.get("/views/umbrella/ritual")
    async def get_view_umbrella_ritual(request: Request) -> JSONResponse:
        """This hub as an umbrella, for a ritual: its own ritual plus each member's (ADR 0018).

        Same fail-closed rules as `/views/umbrella` (declared members, declared
        viewers). Members are read live and nothing is stored.
        """

        async def work(actor: str, payload: dict) -> dict:
            since = _ritual_since(request)
            try:
                config = umbrella.load_config()
            except umbrella.UmbrellaConfigError as exc:
                raise Refusal(
                    code="umbrella_config_invalid",
                    message=str(exc),
                    remediation=f"Fix the file named by {umbrella.MEMBERS_ENV_VAR}; nothing was read.",
                    http_status=500,
                ) from exc
            if config is None:
                raise Refusal(
                    code="not_an_umbrella",
                    message="this hub declares no members",
                    remediation=f"Set {umbrella.MEMBERS_ENV_VAR} to a members file to make it an umbrella hub.",
                    http_status=404,
                )
            if actor not in config.viewers:
                raise Refusal(
                    code="umbrella_viewer_only",
                    message=f"{actor!r} is not a declared viewer of this umbrella",
                    remediation="Ask the umbrella's operator to list the actor under \"viewers\".",
                    http_status=403,
                )
            own = {"state": "accepted", "hubId": app.state.hub_uid, "label": queue.hub_id,
                   **views.ritual(queue, viewer=actor, since=since)}
            body = await run_in_threadpool(
                umbrella.ritual_view, config,
                umbrella={"hubId": app.state.hub_uid, "label": queue.hub_id}, own_ritual=own,
                since=since.isoformat(), viewer=actor,
            )
            return {"state": "accepted", **body}

        return await _handle(request, "view_umbrella_ritual", work)

    @app.get("/events")
    async def get_events(request: Request) -> JSONResponse:
        def work(actor: str, payload: dict) -> dict:
            params = request.query_params
            return events.read(
                conn,
                since=params.get("since"),
                limit=pl.int_value("limit", params.get("limit"), default=events.DEFAULT_LIMIT),
                kind=params.get("kind"),
                # Memory off: no viewer, so no walled event is ever shown (and
                # none exists, since no store was opened to announce one).
                viewer=walls.effective(actor) if walls is not None else None,
                # A declared child reads only its own digests (ADR 0005).
                reader=actor,
                children=declared_federators,
                # A transport credential reads the human-key kinds and nothing else.
                only_kinds=events.HUMAN_KEY_KINDS if app.state.routes.transport_party(actor) else None,
            )

        return await _handle(request, "events", work)

    # -- the work queue, over the wire ------------------------------------
    #
    # Same primitives the MCP surface exposes, reachable by a harness that is
    # not on this filesystem. That was the gap: everything that *delivers* work
    # to an agent read the JSONL directly, so a queue could be pushed to from
    # anywhere and pulled from only from localhost.
    #
    # The claiming identity is the AUTHENTICATED actor, never a payload field.
    # A worker that can name itself in the body can take another worker's lease
    # by typing its name, and the fence would faithfully record the theft.

    @app.post("/work")
    async def post_work_create(request: Request) -> JSONResponse:
        """File an item. A duplicate natural key returns the EXISTING item.

        Deliberately identical to `work_create` on the MCP surface, including
        the loud no-op: two surfaces onto one queue that disagree about what a
        duplicate means is worse than either rule on its own.
        """

        def work(actor: str, payload: dict) -> dict:
            try:
                item = queue.create(
                    pl.opt_str(payload, "title", "") or "",
                    requires=payload.get("requires") or (),
                    blocked_by=payload.get("blockedBy") or (),
                    assigned_agent=pl.opt_str(payload, "assignedAgent"),
                    natural_key=pl.opt_str(payload, "naturalKey"),
                    source=pl.opt_str(payload, "source"),
                    source_id=pl.opt_str(payload, "sourceId"),
                    kind=pl.opt_str(payload, "kind"),
                    subject=pl.opt_str(payload, "subject"),
                    period=pl.opt_str(payload, "period"),
                    metadata=pl.opt_dict(payload, "metadata"),
                    # Validated in `work.build_item`, which refuses before the
                    # store is touched. Absent means ungated, which is what
                    # every item filed before gates existed is.
                    verify=payload.get("verify"),
                    # The signer, never a payload field (`FILED_BY_KEY`).
                    filed_by=actor,
                )
            except (WorkError, NaturalKeyError, ValueError) as exc:
                raise _work_refusal(exc) from exc
            return {"state": "accepted", "item": json.loads(item.to_json())}

        return await _handle(request, "work_create", work)

    @app.post("/work/{item_id}/resolve")
    async def post_work_resolve(item_id: str, request: Request) -> JSONResponse:
        """The assignee's answer to an item filed for them: done, declined or snoozed.

        Not a lease verb, and on purpose: a person never pulls, so there is no
        lease to report under. The authority is the signature alone. The signer's
        party must own the item's assignee (the party and the person it acts for
        are one party, `auth.owner_of`), so a runtime credential owned by a person
        answers for that person and nobody else's items. An unassigned item is
        nobody's to answer. ADR 0019.
        """

        def work(actor: str, payload: dict) -> dict:
            item = queue.get(item_id)
            if item is None:
                raise unknown_item(item_id, "settle")
            identities = auth.load_identities()
            if not authz.party_owns(auth.owner_of(actor, identities) or actor, item.assigned_agent, identities):
                raise Refusal(
                    code="not_the_assignee",
                    message=f"{actor!r} does not answer for the assignee of {item_id}",
                    remediation="Sign as the assignee, or as a credential the key table says the assignee owns.",
                    http_status=403,
                )
            try:
                settled = queue.settle(
                    item_id,
                    pl.opt_str(payload, "outcome", "") or "",
                    by=actor,
                    assignee=item.assigned_agent or "",
                    result=pl.opt_str(payload, "result"),
                    until=pl.opt_str(payload, "until"),
                )
            except (WorkError, ValueError) as exc:
                raise _work_refusal(exc) from exc
            if settled is None:
                raise unknown_item(item_id, "settle")
            return {"state": "accepted", "item": json.loads(settled.to_json())}

        return await _handle(request, "work_resolve", work)

    @app.post("/work/{item_id}/answer")
    async def post_work_answer(item_id: str, request: Request) -> JSONResponse:
        """The assignee writes an answer on an open item, which stays open.

        The same authority as `/resolve`: the signature, and the signer's party
        owning the item's assignee.
        """

        def work(actor: str, payload: dict) -> dict:
            item = queue.get(item_id)
            if item is None:
                raise unknown_item(item_id, "answer")
            key = idempotency.clean(pl.opt_str(payload, "idempotencyKey"))
            # Before the authority check: a replayed outbox line is still the
            # recorded answer after the item has moved on.
            if not answered_with(item, actor, key):
                identities = auth.load_identities()
                if not authz.party_owns(auth.owner_of(actor, identities) or actor, item.assigned_agent, identities):
                    raise Refusal(
                        code="not_the_assignee",
                        message=f"{actor!r} does not answer for the assignee of {item_id}",
                        remediation="Sign as the assignee, or as a credential the key table says the assignee owns.",
                        http_status=403,
                    )
                try:
                    item = queue.answer(
                        item_id, payload.get("text"), by=actor, assignee=item.assigned_agent or "",
                        option=payload.get("option"), key=key,
                    )
                except (WorkError, ValueError) as exc:
                    raise _work_refusal(exc) from exc
                if item is None:
                    raise unknown_item(item_id, "answer")
            return {"state": "accepted", "item": json.loads(item.to_json())}

        return await _handle(request, "work_answer", work)

    @app.post("/work/{item_id}/revise")
    async def post_work_revise(item_id: str, request: Request) -> JSONResponse:
        """The filer rewrites an open item's title and/or description.

        Who filed it is the signature recorded at filing, and who is asking is
        the signature on this request; the core compares them under its lock
        (`Queue.revise`), so no field of the body can name either.
        """

        def work(actor: str, payload: dict) -> dict:
            try:
                item = queue.revise(
                    item_id,
                    by=actor,
                    title=payload.get("title"),
                    description=payload.get("description"),
                    expected_version=payload.get("expected_version"),
                    key=idempotency.clean(pl.opt_str(payload, "idempotencyKey")),
                )
            except (WorkError, ValueError) as exc:
                raise _work_refusal(exc) from exc
            if item is None:
                raise unknown_item(item_id, "revise")
            return {"state": "accepted", "item": json.loads(item.to_json())}

        return await _handle(request, "work_revise", work)

    @app.post("/work/pull")
    async def post_work_pull(request: Request) -> JSONResponse:
        """Claim the next ready item this actor can run, with a fenced lease.

        An empty queue and a lost race are the same answer — `state: "empty"` —
        because they are the same situation for a poller: nothing to do this
        cycle. Neither is an error, and answering 404 would make an ordinary
        quiet minute look like a broken deployment.
        """

        def work(actor: str, payload: dict) -> dict:
            capabilities = (
                pl.opt_str_list(payload, "capabilities") if payload.get("capabilities") is not None else None
            )
            ttl = _int(payload, "ttlSeconds", DEFAULT_LEASE_TTL_S)
            for candidate in queue.ready(agent=actor):
                try:
                    claimed = queue.claim(candidate.id, actor, ttl_seconds=ttl, capabilities=capabilities)
                except CapabilityError:
                    # Not fatal, and not this worker's problem: skip to the next
                    # candidate exactly as the MCP poller does. `ready()` does
                    # not pre-filter by capability on purpose.
                    continue
                except WorkError as exc:
                    raise _work_refusal(exc) from exc
                if claimed is not None:
                    item = json.loads(claimed.to_json())
                    return {
                        "state": "leased",
                        "item": item,
                        # Surfaced at the top level because it is the one field
                        # the caller MUST send back, and burying the fence in a
                        # nested object is how a report gets sent without it.
                        "attempt": item.get("lease_attempt"),
                    }
            return {"state": "empty", "item": None}

        return await _handle(request, "work_pull", work)

    @app.post("/work/{item_id}/renew")
    async def post_work_renew(item_id: str, request: Request) -> JSONResponse:
        """Extend the lease you hold — the heartbeat of a long step. Fenced on
        `attempt`; never moves the fence; capped at the maximum lease age."""

        def work(actor: str, payload: dict) -> dict:
            attempt = _int(payload, "attempt", -1)
            if attempt < 0:
                raise Refusal(
                    code="attempt_required",
                    message="a renewal must carry the lease attempt it holds",
                    remediation="Send the `attempt` returned by /work/pull — the fence this lease was issued under.",
                    http_status=400,
                )
            ttl = _int(payload, "ttlSeconds", DEFAULT_LEASE_TTL_S)
            try:
                item = queue.renew(item_id, attempt, actor, ttl_seconds=ttl)
            except (WorkError, ValueError) as exc:
                raise _work_refusal(exc) from exc
            if item is None:
                raise unknown_item(item_id, "renew")
            from datetime import datetime, timezone

            from agentco.work import lease_started_at

            started = lease_started_at(item)
            age = int((datetime.now(timezone.utc) - started).total_seconds()) if started else None
            return {"state": "renewed", "item": json.loads(item.to_json()), "attempt": item.lease_attempt,
                    "leaseExpiresAt": item.lease_expires_at, "leaseAgeSeconds": age,
                    "maxLeaseAgeSeconds": queue.lease_max_age}

        return await _handle(request, "work_renew", work)

    @app.post("/work/{item_id}/report")
    async def post_work_report(item_id: str, request: Request) -> JSONResponse:
        """Report a terminal outcome, fenced on the attempt the lease was issued under."""

        def work(actor: str, payload: dict) -> dict:
            parsed = parse_terminal_status(payload.get("status", ""))
            attempt = _int(payload, "attempt", -1)
            if attempt < 0:
                raise Refusal(
                    code="attempt_required",
                    message="a report must carry the lease attempt it was issued under",
                    remediation=(
                        "Send the `attempt` returned by POST /work/pull. Without the "
                        "fence, a report that arrived late would overwrite whoever "
                        "holds the item now."
                    ),
                    http_status=400,
                )
            try:
                updated = queue.report_result(
                    item_id,
                    attempt,
                    parsed,
                    result=payload.get("result"),
                    idempotency_key=pl.opt_str(payload, "idempotencyKey"),
                    attestation=payload.get("attestation"),
                    # From the signature, never the body. `auth.reject_actor_in_body`
                    # already refuses a payload that tries to name an actor; this
                    # is the same rule reaching the one field whose whole value is
                    # who submitted it.
                    submitted_by=actor,
                )
            except (WorkError, ValueError) as exc:
                raise _work_refusal(exc) from exc
            if updated is None:
                raise unknown_item(item_id, "act on")
            return {"state": "accepted", "item": json.loads(updated.to_json())}

        return await _handle(request, "work_report", work)

    @app.post("/work/{item_id}/adjudicate")
    async def post_work_adjudicate(item_id: str, request: Request) -> JSONResponse:
        """Tag a divergence `good` or `bad`, as somebody who did not execute it.

        The adjudicator is the signed actor. A body that tries to name one is
        refused rather than ignored, because a caller who believed the body
        field counted would think the executor's own tag had been recorded
        under a reviewer's name.
        """

        def work(actor: str, payload: dict) -> dict:
            named = sorted({"adjudicator", "by"} & set(payload))
            if named:
                raise Refusal(
                    code="adjudicator_from_signature",
                    message=f"the body names an adjudicator ({named}); the signature already did",
                    remediation=(
                        "Remove it. Who adjudicates is who signed the request — "
                        "the separation from the executor is checked against "
                        "that identity and no other."
                    ),
                    http_status=400,
                )
            try:
                updated = queue.adjudicate(
                    item_id,
                    payload.get("verdict"),
                    payload.get("evidence"),
                    adjudicator=actor,
                    idempotency_key=idempotency.clean(pl.opt_str(payload, "idempotencyKey")),
                )
            except (WorkError, ValueError) as exc:
                raise _work_refusal(exc) from exc
            if updated is None:
                raise unknown_item(item_id, "adjudicate")
            return {"state": "accepted", "item": json.loads(updated.to_json())}

        return await _handle(request, "adjudicate", work)

    @app.post("/work/{item_id}/attest")
    async def post_work_attest(item_id: str, request: Request) -> JSONResponse:
        """Answer a gate. The only transition out of a verify state.

        Separate from the report verb rather than folded into it, per
        `docs/decisions/0002-participation-ladder.md`: the atomicity that
        bundling would buy is recovered as a refusal — a report on a gated item
        without an attestation is already refused — so a first-class verb costs
        nothing in integrity and gains the case that matters, a judged gate
        answered by somebody who is not the executor.

        No fence. The lease was released when the item parked, and the verifier
        is deliberately not the party that held it.
        """

        def work(actor: str, payload: dict) -> dict:
            attestation = payload.get("attestation")
            if not isinstance(attestation, dict):
                raise Refusal(
                    code="attestation_required",
                    message="attest needs an `attestation` object",
                    remediation=(
                        "Send the evidence: the check that ran, its exit status, "
                        "the environment it ran in, and when. The plane verifies "
                        "the record's shape and stores the claim; it never runs "
                        "the command."
                    ),
                    http_status=400,
                )
            try:
                updated = queue.attest(
                    item_id,
                    attestation,
                    submitted_by=actor,
                    # Self-declared, exactly as `work_pull` takes them. The
                    # signature decides WHO; the body declares what this node is
                    # set up to run, which is routing rather than privilege.
                    capabilities=payload.get("capabilities"),
                    # The verifier judging the divergence they saw, in the same
                    # call. Written under `adjudicate`'s rules with the signed
                    # actor as adjudicator.
                    adjudication=payload.get("adjudication"),
                    # ASOP §7.2: the ownership epoch the attester read. Optional,
                    # as the spec allows: absent claims epoch 0, which holds
                    # only until the run's first transfer.
                    epoch=payload.get("epoch"),
                    # ADR 0008 §8 S1: the item's `verify_failures` as read. Optional
                    # on the wire (asop-spec has no such field); present, it must
                    # be current or the answer is `stale`.
                    verify_attempt=payload.get("verifyAttempt"),
                    idempotency_key=pl.opt_str(payload, "idempotencyKey"),
                )
            except (WorkError, ValueError) as exc:
                raise _work_refusal(exc) from exc
            if updated is None:
                raise unknown_item(item_id, "act on")
            return {"state": "accepted", "item": json.loads(updated.to_json())}

        return await _handle(request, "attest", work)

    @app.get("/work")
    async def get_work(request: Request) -> JSONResponse:
        """List the queue. `?status=` filters; `?ready=1` asks what is claimable now."""

        def work(actor: str, payload: dict) -> dict:
            params = request.query_params
            asked = params.get("agent")
            party = app.state.routes.transport_party(actor)
            if party is not None:
                # A transport reads the ready items assigned to its party, never
                # unassigned ones and never anyone else's. Any other parameter
                # could widen that, so it is refused rather than ignored.
                if not params.get("ready"):
                    raise authz.route_not_allowed(actor, "work_list")
                extra = [k for k in params.keys() if k != "ready"]
                if extra:
                    raise authz.transport_query_refused(actor, extra)
                identities = auth.load_identities()
                items = queue.ready_assigned(lambda a: authz.party_owns(party, a, identities))
            elif params.get("ready"):
                # The agent is the SIGNER, never the query (ADR 0008 §6); see
                # `authz.read_agent` for the operator exception.
                items = queue.ready(agent=authz.read_agent(actor, asked, app.state.operator))
            else:
                authz.check_read_agent(actor, asked, app.state.operator)
                raw = params.get("status")
                if raw:
                    try:
                        wanted = WorkStatus(raw)
                    except ValueError:
                        raise Refusal(
                            code="unknown_status",
                            message=f"{raw!r} is not a work status",
                            remediation=(
                                "Use one of "
                                f"{', '.join(sorted(s.value for s in WorkStatus))}."
                            ),
                            http_status=400,
                        ) from None
                else:
                    wanted = None
                items = queue.list(status=wanted)
                if actor != app.state.operator:
                    # Everyone but the operator sees their own party's reach
                    # (`authz.item_in_reach`); a transport never gets here.
                    identities = auth.load_identities()
                    items = [i for i in items if authz.item_in_reach(actor, i, identities)]
            return {"state": "accepted", "items": [json.loads(i.to_json()) for i in items]}

        return await _handle(request, "work_list", work)

    @app.get("/work/{item_id}")
    async def get_work_item(item_id: str, request: Request) -> JSONResponse:
        """One item. A transport credential reads only its party's vehicles and
        the item each verifies; anything else answers exactly like a missing id."""

        def work(actor: str, payload: dict) -> dict:
            item = queue.get(item_id)
            party = app.state.routes.transport_party(actor)
            if item is not None and party is not None:
                identities = auth.load_identities()

                def mine(i) -> bool:
                    return verifiers_module.is_vehicle(i) and authz.party_owns(party, i.assigned_agent, identities)

                if not (mine(item) or any(mine(v) and verifiers_module.verifies(v) == item_id for v in queue.list())):
                    item = None
            if item is not None and party is None and actor != app.state.operator:
                if not authz.item_in_reach(actor, item, auth.load_identities()):
                    item = None
            if item is None:
                raise unknown_item(item_id, "read")
            return {"state": "accepted", "item": json.loads(item.to_json())}

        return await _handle(request, "work_get", work)

    # -- the SOP library, over the wire ------------------------------------
    #
    # Versioned procedure, shared between machines. A revision is how a lesson
    # learned on one harness reaches every other one: the old version is never
    # edited, so instances pinned to it stay readable and the evidence for
    # whether the revision helped survives.

    def _reject_author_in_body(payload: dict) -> None:
        """A body naming the author or the kind is refused, not ignored.

        Ignoring it would be the quieter bug: a caller writing
        `author_kind: human` would see a 200 and believe the policy had been
        told. Who authored is the signature; whether they are human is the
        operator's declaration. Neither is the body's to say.
        """
        named = sorted({"author", "author_kind"} & set(payload))
        if named:
            raise Refusal(
                code="author_from_signature",
                message=f"the body names {named}; the signature and the operator's declaration already did",
                remediation=(
                    "Remove them. The author is the actor that signed the request and "
                    "the kind is whether the operator listed that actor in "
                    "AGENTCO_HUMANS — a caller cannot become human by saying so."
                ),
                http_status=400,
            )

    @app.post("/sops")
    async def post_sop_create(request: Request) -> JSONResponse:
        """Author version 1, as a DRAFT — activation is a separate, deliberate act."""

        def work(actor: str, payload: dict) -> dict:
            _reject_author_in_body(payload)
            body = {k: payload[k] for k in SOP_BODY_KEYS if k in payload}
            try:
                sop = library.create(
                    payload.get("title", ""),
                    author=actor,
                    author_kind=policy.kind_of(actor, declared_humans),
                    **body,
                )
            except (SopError, ValueError) as exc:
                raise _work_refusal(exc) from exc
            return {"state": "accepted", "sop": asop_record(sop)}

        return await _handle(request, "sop_create", work)

    @app.post("/sops/{sop_id}/revise")
    async def post_sop_revise(sop_id: str, request: Request) -> JSONResponse:
        """Write the next version. Unset fields carry forward; the old one is superseded."""

        def work(actor: str, payload: dict) -> dict:
            _reject_author_in_body(payload)
            body = {k: payload[k] for k in SOP_BODY_KEYS if k in payload}
            if PROVENANCE_KEY in payload:
                body[PROVENANCE_KEY] = payload[PROVENANCE_KEY]

            def revise() -> dict:
                try:
                    sop = library.revise(
                        sop_id,
                        title=payload.get("title"),
                        author=actor,
                        author_kind=policy.kind_of(actor, declared_humans),
                        **body,
                    )
                except (SopError, ValueError) as exc:
                    raise _work_refusal(exc) from exc
                return {"state": "accepted", "sop": asop_record(sop)}

            return idempotency.once(conn, actor, "sop_revise", idempotency.clean(pl.opt_str(payload, "idempotencyKey")), revise)

        return await _handle(request, "sop_revise", work)

    @app.post("/sops/{sop_id}/activate")
    async def post_sop_activate(sop_id: str, request: Request) -> JSONResponse:
        """Make one version the one every reader gets by default."""

        def work(actor: str, payload: dict) -> dict:
            _reject_author_in_body(payload)
            version = _int(payload, "version", -1)

            def activate() -> dict:
                try:
                    sop = library.activate(
                        sop_id, version,
                        author=actor,
                        author_kind=policy.kind_of(actor, declared_humans),
                    )
                except (SopError, ValueError) as exc:
                    raise _work_refusal(exc) from exc
                return {"state": "accepted", "sop": asop_record(sop)}

            return idempotency.once(conn, actor, "sop_activate", idempotency.clean(pl.opt_str(payload, "idempotencyKey")), activate)

        return await _handle(request, "sop_activate", work)

    @app.post("/sops/{sop_id}/retire")
    async def post_sop_retire(sop_id: str, request: Request) -> JSONResponse:
        """Withdraw the active version with no successor. Human-only.

        The record is kept: a run pinned to a retired version has to stay
        resolvable, or every outcome counted against it becomes unreadable.
        """

        def work(actor: str, payload: dict) -> dict:
            _reject_author_in_body(payload)
            try:
                asop = library.retire(
                    sop_id,
                    author=actor,
                    author_kind=policy.kind_of(actor, declared_humans),
                )
            except (SopError, ValueError) as exc:
                raise _work_refusal(exc) from exc
            return {"state": "accepted", "sop": asop_record(asop)}

        return await _handle(request, "sop_retire", work)

    @app.post("/sops/{sop_id}/run")
    async def post_sop_run(sop_id: str, request: Request) -> JSONResponse:
        """File a RUN of this ASOP version: a tree, one bead per step.

        Here rather than assembled by the caller because everything that
        matters is `run`'s own — a draft or retired version is refused, every
        declared input must be supplied, every role must be bound, and each
        step bead gets its step's gate from the version rather than from
        whoever is filing. A client assembling this from a `GET /sops/{id}`
        would be the filer authoring the gate again, which is the whole of
        what v3 changed.

        `bindings` is required and never defaulted: which agent fills
        `validator` is a fact about the caller's harness, and a plane that
        guessed would be guessing at a roster it cannot see.
        """

        def work(actor: str, payload: dict) -> dict:
            named = sorted({"verify", "gate"} & set(payload))
            if named:
                raise Refusal(
                    code="sop_refused",
                    message=f"the body names {named}; in v3 the gate belongs to the step",
                    remediation=(
                        "Remove it. Every step bead already carries its own step's "
                        "gate, authored with the version — a filer who could supply "
                        "one would be the executor's side writing the check it is "
                        "graded by, which is the failure this contract prevents."
                    ),
                    http_status=422,
                )
            version = payload.get("version")
            try:
                version = int(version) if version is not None else None
                # A run IN a pinned chain files at the version the chain's
                # current manifest pins, and nowhere else (v3.6 §3.10) — not the
                # active one, and not one the caller names that it does not pin.
                chain_pin = None
                if payload.get("chain") is not None:
                    version, chain_pin = chains.pin_for_run(conn, str(payload["chain"]), sop_id, version)
                fields = {py: payload[wire] for wire, py in RUN_BODY_FIELDS.items()
                          if wire in payload and wire != "version"}
                fields["inputs"] = fields.get("inputs") or {}
                fields["bindings"] = fields.get("bindings") or {}
                fields["requires"] = fields.get("requires") or ()
                fields["blocked_by"] = fields.get("blocked_by") or ()
                run = library.run(sop_id, queue, version=version, chain_pin=chain_pin, filed_by=actor, **fields)
            except (SopError, WorkError, NaturalKeyError, ValueError) as exc:
                raise _work_refusal(exc) from exc
            return {"state": "accepted", "run": run}

        return await _handle(request, "sop_run", work)

    @app.get("/sops/{sop_id}/outcomes")
    async def get_sop_outcomes(sop_id: str, request: Request) -> JSONResponse:
        """Per version and per step: how many runs, and how they ended."""

        def work(actor: str, payload: dict) -> dict:
            try:
                return {"state": "accepted", "outcomes": library.outcomes_by_version(sop_id, queue)}
            except (SopError, ValueError) as exc:
                raise _work_refusal(exc) from exc

        return await _handle(request, "sop_outcomes", work)

    @app.get("/runs")
    async def get_runs(request: Request) -> JSONResponse:
        """Runs, newest first. `?asop=` and `?status=` narrow it."""

        def work(actor: str, payload: dict) -> dict:
            raw_status = request.query_params.get("status")
            status = None
            if raw_status:
                try:
                    status = WorkStatus(raw_status)
                except ValueError:
                    raise Refusal(
                        code="invalid_request",
                        message=f"unknown status {raw_status!r}",
                        remediation=f"Use one of {[s.value for s in WorkStatus]}.",
                        http_status=400,
                    ) from None
            return {
                "state": "accepted",
                "runs": library.run_list(
                    queue, asop_id=request.query_params.get("asop"), status=status
                ),
            }

        return await _handle(request, "run_list", work)

    @app.get("/runs/{run_id}")
    async def get_run(run_id: str, request: Request) -> JSONResponse:
        """One run's tree, with statuses and pins."""

        def work(actor: str, payload: dict) -> dict:
            try:
                return {"state": "accepted", "run": library.run_get(run_id, queue)}
            except (SopError, WorkError, ValueError) as exc:
                raise _work_refusal(exc) from exc

        return await _handle(request, "run_get", work)

    @app.post("/runs/{run_id}/promote")
    async def post_run_promote(run_id: str, request: Request) -> JSONResponse:
        """Draft an ASOP from a completed run tree. Human-only in v3.

        The front door of the loop: a shape that worked becomes a standard.
        Refused when an active ASOP already covers the run's `task_type` — the
        path for a variant is a new version, not a second procedure counting
        the same work somewhere else.
        """

        def work(actor: str, payload: dict) -> dict:
            _reject_author_in_body(payload)
            try:
                draft = library.promote(
                    run_id, queue,
                    task_type=payload.get("taskType"),
                    title=payload.get("title"),
                    author=actor,
                    author_kind=policy.kind_of(actor, declared_humans),
                )
            except (SopError, WorkError, ValueError) as exc:
                raise _work_refusal(exc) from exc
            return {"state": "drafted", "sop": json.loads(draft.to_json())}

        return await _handle(request, "promote", work)

    @app.post("/runs/{run_id}/transfer")
    async def post_run_transfer(run_id: str, request: Request) -> JSONResponse:
        """A recorded administrative transfer of a run's ownership (ASOP §7.2 as
        amended: no run verb moves ownership; this act may). Declared human AND
        declared admin; needs nothing from the current owner."""

        def work(actor: str, payload: dict) -> dict:
            if policy.kind_of(actor, declared_humans) != policy.HUMAN:
                # Not a person at all: the human-only half (decision 9).
                raise human_required(
                    f"{actor!r} is not a declared human; only a person may transfer a run",
                    f"Ask a person listed in both {ownership.ADMINISTRATORS_ENV_VAR} and AGENTCO_HUMANS.",
                )
            ownership.check_shape(payload.get("to"))  # the record's validity, before the role (§10)
            if actor not in declared_admins:
                # A person who is not an administrator (spec 0.6.1 §10).
                raise transfer_refused(
                    "administrator",
                    f"{actor!r} is a declared human but not a declared administrator",
                    f"Have a person the operator declared in {ownership.ADMINISTRATORS_ENV_VAR} (and "
                    f"AGENTCO_HUMANS) record it. Unset, nobody may transfer: it fails closed.",
                    alias="capability_mismatch", http_status=403,
                )
            for key in ("by", "from", "epoch"):
                if key in payload:
                    raise Refusal(code="author_from_signature",
                                  message=f"the body names {key!r}; the plane records who, from and the epoch",
                                  remediation="Send `to` and `reason` only.", http_status=400)
            return {"state": "accepted", **ownership.transfer(
                queue, run_id, to=payload.get("to"), reason=payload.get("reason"), by=actor,
                at=events.now_iso())}

        return await _handle(request, "run_transfer", work)

    @app.post("/runs/{run_id}/pack")
    async def post_run_pack(run_id: str, request: Request) -> JSONResponse:
        """Where a run's pack lives, and its sha256 — a reference, never content."""

        def work(actor: str, payload: dict) -> dict:
            return {"state": "accepted", "pack": ownership.set_pack(
                queue, run_id, uri=payload.get("uri"), sha256=payload.get("sha256"), by=actor,
                admins=declared_admins, at=events.now_iso())}

        return await _handle(request, "run_pack", work)

    @app.get("/sops/{sop_id}/proposals")
    async def get_sop_proposals(sop_id: str, request: Request) -> JSONResponse:
        """What the adjudications say the next version should account for."""

        def work(actor: str, payload: dict) -> dict:
            try:
                return library.proposals(sop_id, queue)
            except (SopError, ValueError) as exc:
                raise _work_refusal(exc) from exc

        return await _handle(request, "sop_proposals", work)

    @app.post("/sops/{sop_id}/propose")
    async def post_sop_propose(sop_id: str, request: Request) -> JSONResponse:
        """Draft the next version from pending adjudications. Never activates.

        The signed actor is the author, and the policy applies to them as to
        any reviser — a proposal is an agent revision unless the operator says
        the caller is human. `nothing_pending` is a state, not an error.
        """

        def work(actor: str, payload: dict) -> dict:
            _reject_author_in_body(payload)
            try:
                draft = library.propose(
                    sop_id, queue,
                    author=actor,
                    author_kind=policy.kind_of(actor, declared_humans),
                )
            except (SopError, WorkError, ValueError) as exc:
                raise _work_refusal(exc) from exc
            if draft is None:
                return {"state": "nothing_pending", "sop": None}
            return {"state": "drafted", "sop": json.loads(draft.to_json())}

        return await _handle(request, "sop_propose", work)

    # `GET /sops/{id}/chain` is gone with v3. It walked `next_sop`, and v3
    # dropped that field (ASOP.md §11.4): composition INSIDE a procedure is
    # nesting, which `GET /sops/{id}` already returns in `steps`, and
    # sequencing BETWEEN procedures is orchestration, which the contract puts
    # in the harness rather than the artefact. A route that walked a link
    # nothing writes any more would answer every call with a one-entry chain.

    @app.get("/sops")
    async def get_sops(request: Request) -> JSONResponse:
        """Every SOP with an active version."""

        def work(actor: str, payload: dict) -> dict:
            return {"state": "accepted", "sops": [asop_record(s) for s in library.list_active()]}

        return await _handle(request, "sop_list", work)

    @app.get("/sops/{sop_id}")
    async def get_sop(sop_id: str, request: Request) -> JSONResponse:
        """One version, or the active one when `?version=` is omitted.

        A miss is `sop: null` with HTTP 200, not a 404. Resolving a pin must
        never fail loudly — an instance pinned to a version that was later
        superseded still has to be able to read it, and a caller that treats
        "no active version yet" as an outage stops asking.
        """

        def work(actor: str, payload: dict) -> dict:
            raw = request.query_params.get("version")
            version = None
            if raw:
                try:
                    version = int(raw)
                except (TypeError, ValueError):
                    raise Refusal(
                        code="not_an_integer",
                        message=f"version must be a whole number, got {raw!r}",
                        remediation="Pass ?version=2, or omit it for the active version.",
                        http_status=400,
                    ) from None
            sop = library.get(sop_id, version=version)
            # `digest` is this store's digest of the version (ASOP v3.6 §3.10:
            # "a member's digest is the store's") — what a chain manifest must
            # pin it by. Absent on a contract older than 0.6.0, which has none.
            return {
                "state": "accepted",
                "sop": asop_record(sop) if sop else None,
                **({"digest": chains.store_digest(sop)} if sop and chains.SUPPORTED else {}),
            }

        return await _handle(request, "sop_get", work)

    # -- shared memory (ADR 0006, agentco/memory.py) ------------------------
    #
    # Every handler passes the caller's EFFECTIVE clearance (this hub's ∧ the
    # actor's) into the store, which applies it before anything else. No
    # handler filters on its own; a route that forgot would still be walled.

    def _memory_view(item) -> dict:
        return item.to_dict()

    # `_handle` answers every /memory route `memory_disabled` before any handler
    # runs, so these are only reached with the store and the walls built.
    def _mem():
        assert memory is not None
        return memory

    def _walls():
        assert walls is not None
        return walls

    def _optional_version(payload: dict) -> Optional[int]:
        raw = payload.get("expected_version")
        return None if raw is None else _int(payload, "expected_version", -1)

    @app.post("/memory")
    async def post_memory(request: Request) -> JSONResponse:
        """Write an authoritative item at a label you and this hub are cleared for."""

        def work(actor: str, payload: dict) -> dict:
            label = payload.get("label") or {}
            if not isinstance(label, dict):
                label = {}
            fields = {k: v for k, v in payload.items()
                      if k not in ("label", "layer", "space", "agentLabel", "idempotencyKey")}

            def create() -> dict:
                item = _mem().create(
                    actor=actor, clearance=_walls().effective(actor),
                    owner=label.get("owner"), level=label.get("level"), layer=payload.get("layer"),
                    space=payload.get("space"), **fields,
                )
                return {"state": "accepted", "item": _memory_view(item)}

            # The outbox sends its line id here, so a replayed line returns the
            # recorded item. Scoped (actor, verb, key); a refusal records nothing,
            # so a retry after one is refused again rather than replayed.
            return idempotency.once(conn, actor, "memory_create",
                                    idempotency.clean(pl.opt_str(payload, "idempotencyKey")), create)

        return await _handle(request, "memory_create", work)

    @app.get("/memory")
    async def get_memory_list(request: Request) -> JSONResponse:
        """The items you are cleared for, optionally by `?layer=` / `?kind=` / `?tag=`."""

        def work(actor: str, payload: dict) -> dict:
            params = request.query_params
            items = _mem().list(
                _walls().effective(actor), layer=params.get("layer"), kind=params.get("kind"),
                include_retired=params.get("retired") in ("1", "true"),
                include_cold=params.get("cold") in ("1", "true"),
                tags=params.getlist("tag"),
            )
            return {"state": "accepted", "items": [_memory_view(i) for i in items], "count": len(items)}

        return await _handle(request, "memory_list", work)

    @app.get("/memory/search")
    async def get_memory_search(request: Request) -> JSONResponse:
        """`?q=words` over the items you are cleared for — the wall first, then the match."""

        def work(actor: str, payload: dict) -> dict:
            items = _mem().search(_walls().effective(actor), request.query_params.get("q") or "",
                                  include_cold=request.query_params.get("cold") in ("1", "true"),
                                  tags=request.query_params.getlist("tag"))
            return {"state": "accepted", "items": [_memory_view(i) for i in items], "count": len(items)}

        return await _handle(request, "memory_search", work)

    @app.get("/memory/clearance")
    async def get_memory_clearance(request: Request) -> JSONResponse:
        """Your effective clearance here: what a harness partitions its sessions by
        (ADR 0006 §2: one partition and one session per owner)."""

        def work(actor: str, payload: dict) -> dict:
            effective = _walls().effective(actor)
            return {"state": "accepted", "clearance": effective.as_dict(),
                    "levels": list(_walls().levels), "space": effective.space}

        return await _handle(request, "memory_clearance", work)

    def _trace_outcome(item) -> str:
        """The plane's verdict on a run, from its own work item — never the
        reporter's word (ADR 0006 §4: "verified outside the agent").

        Verified means the item declared a gate and the gate answered: DONE
        through a gate is a verified success, VERIFY_FAILED is a verified
        failure. An ungated item, or one its executor marked FAILED on its own
        say-so, is unverified, and an unverified outcome credits nothing."""
        if not item.is_gated:
            return "unverified"
        if item.status == WorkStatus.DONE:
            return "success"
        if item.status == WorkStatus.VERIFY_FAILED:
            return "failure"
        return "unverified"

    @app.post("/memory/traces")
    async def post_memory_trace(request: Request) -> JSONResponse:
        """The executor of a finished work item reports which memory items its
        run INVOKED and which it merely retrieved. Once per work item."""

        def work(actor: str, payload: dict) -> dict:
            item_id = str(payload.get("workItemId") or "")
            item = queue.get(item_id) if item_id else None
            if item is None:
                raise Refusal(code="work_item_unknown", message=f"no work item {item_id!r}",
                              remediation="Report the trace of a work item this hub holds.",
                              http_status=404)
            if item.status not in (WorkStatus.DONE, WorkStatus.FAILED, WorkStatus.VERIFY_FAILED):
                raise Refusal(
                    code="not_terminal",
                    message=f"{item_id} is {item.status.value}; its outcome is not known yet",
                    remediation="Report the trace once the item is done, failed or verify_failed.",
                    http_status=409,
                )
            executor = ((item.metadata or {}).get("lease_report") or {}).get("reported_by")
            if executor != actor:
                raise Refusal(
                    code="not_the_holder",
                    message=f"{actor!r} did not report {item_id}'s result",
                    remediation="Only the actor that executed the work reports which memory it used.",
                    http_status=403,
                )
            outcome = _trace_outcome(item)
            result = _mem().record_trace(
                actor=actor, clearance=_walls().effective(actor), trace_id=f"work:{item_id}",
                outcome=outcome, invoked=payload.get("invoked") or [],
                retrieved=payload.get("retrieved") or [],
            )
            return {"outcome": outcome, **result}

        return await _handle(request, "memory_trace", work)

    @app.post("/memory/replay")
    async def post_memory_replay(request: Request) -> JSONResponse:
        """Periodic replay: revive the coldest items you can see, on probation."""

        def work(actor: str, payload: dict) -> dict:
            return {"state": "accepted", **_mem().replay(
                actor=actor, human=policy.kind_of(actor, declared_humans) == policy.HUMAN,
                clearance=_walls().effective(actor))}

        return await _handle(request, "memory_replay", work)

    @app.get("/memory/reviews")
    async def get_memory_reviews(request: Request) -> JSONResponse:
        """Pinned items whose calendar review date has come."""

        def work(actor: str, payload: dict) -> dict:
            from datetime import date as _date

            items = _mem().reviews_due(_walls().effective(actor), _date.today())
            return {"state": "accepted", "items": [_memory_view(i) for i in items], "count": len(items)}

        return await _handle(request, "memory_reviews", work)

    @app.get("/memory/{item_id}/state")
    async def get_memory_state(item_id: str, request: Request) -> JSONResponse:
        """Strength, exposure age, activation, cold/probation, and the credit history."""

        def work(actor: str, payload: dict) -> dict:
            return {"state": "accepted", **_mem().state(item_id, _walls().effective(actor))}

        return await _handle(request, "memory_state", work)

    @app.post("/memory/{item_id}/rate")
    async def post_memory_rate(item_id: str, request: Request) -> JSONResponse:
        """`{rating: "up" | "down"}` — the owner's rating, the strong event. Human-only."""

        def work(actor: str, payload: dict) -> dict:
            rating = payload.get("rating")
            if rating not in ("up", "down"):
                raise Refusal(code="memory_invalid", message="'rating' is 'up' or 'down'",
                              remediation="Send {\"rating\": \"up\"} or {\"rating\": \"down\"}.",
                              http_status=400)
            return {"state": "accepted", **_mem().rate(
                item_id, actor=actor, human=policy.kind_of(actor, declared_humans) == policy.HUMAN,
                clearance=_walls().effective(actor), up=rating == "up")}

        return await _handle(request, "memory_rate", work)

    @app.post("/memory/{item_id}/revive")
    async def post_memory_revive(item_id: str, request: Request) -> JSONResponse:
        """Demand pull: bring a cold item back, on probation."""

        def work(actor: str, payload: dict) -> dict:
            return {"state": "accepted", **_mem().revive(item_id, actor=actor, clearance=_walls().effective(actor))}

        return await _handle(request, "memory_revive", work)

    @app.post("/memory/{item_id}/reconsolidate")
    async def post_memory_reconsolidate(item_id: str, request: Request) -> JSONResponse:
        """Confirm a revived or down-rated item still stands as written."""

        def work(actor: str, payload: dict) -> dict:
            return {"state": "accepted",
                    **_mem().reconsolidated(item_id, actor=actor, clearance=_walls().effective(actor))}

        return await _handle(request, "memory_reconsolidate", work)

    @app.get("/memory/{item_id}")
    async def get_memory_item(item_id: str, request: Request) -> JSONResponse:
        def work(actor: str, payload: dict) -> dict:
            return {"state": "accepted", "item": _memory_view(_mem().get(item_id, _walls().effective(actor)))}

        return await _handle(request, "memory_get", work)

    @app.get("/memory/{item_id}/history")
    async def get_memory_history(item_id: str, request: Request) -> JSONResponse:
        def work(actor: str, payload: dict) -> dict:
            return {"state": "accepted", "history": _mem().history(item_id, _walls().effective(actor))}

        return await _handle(request, "memory_history", work)

    @app.post("/memory/{item_id}/revise")
    async def post_memory_revise(item_id: str, request: Request) -> JSONResponse:
        def work(actor: str, payload: dict) -> dict:
            changes = {k: v for k, v in payload.items()
                       if k not in ("expected_version", "agentLabel", "idempotencyKey")}

            def revise() -> dict:
                item = _mem().revise(item_id, actor=actor, clearance=_walls().effective(actor),
                                     expected_version=_optional_version(payload), **changes)
                return {"state": "accepted", "item": _memory_view(item)}

            # As on `POST /memory`: a replayed outbox line gets the recorded
            # version back rather than a second bump or a stale-version refusal.
            return idempotency.once(conn, actor, "memory_revise",
                                    idempotency.clean(pl.opt_str(payload, "idempotencyKey")), revise)

        return await _handle(request, "memory_revise", work)

    @app.post("/memory/{item_id}/pin")
    async def post_memory_pin(item_id: str, request: Request) -> JSONResponse:
        """Pin with a calendar review date, or unpin (`pinned: false`). Human-only."""

        def work(actor: str, payload: dict) -> dict:
            item = _mem().set_pinned(
                item_id, actor=actor, human=policy.kind_of(actor, declared_humans) == policy.HUMAN,
                clearance=_walls().effective(actor), pinned=payload.get("pinned", True) is not False,
                review_by=payload.get("review_by"), expected_version=_optional_version(payload),
            )
            return {"state": "accepted", "item": _memory_view(item)}

        return await _handle(request, "memory_pin", work)

    @app.post("/memory/{item_id}/space")
    async def post_memory_space(item_id: str, request: Request) -> JSONResponse:
        """Widen an item to an ancestor space, or narrow it back (ADR 0009 §3, §4).
        Human-only; never sideways into another team's space."""

        def work(actor: str, payload: dict) -> dict:
            item = _mem().set_space(
                item_id, actor=actor, human=policy.kind_of(actor, declared_humans) == policy.HUMAN,
                clearance=_walls().effective(actor), to=payload.get("to"),
                expected_version=_optional_version(payload),
            )
            return {"state": "accepted", "item": _memory_view(item)}

        return await _handle(request, "memory_space", work)

    @app.post("/memory/{item_id}/retire")
    async def post_memory_retire(item_id: str, request: Request) -> JSONResponse:
        """Hide from retrieval, keep for audit. Human-only; nothing is deleted."""

        def work(actor: str, payload: dict) -> dict:
            item = _mem().retire(
                item_id, actor=actor, human=policy.kind_of(actor, declared_humans) == policy.HUMAN,
                clearance=_walls().effective(actor), expected_version=_optional_version(payload),
            )
            return {"state": "accepted", "item": _memory_view(item)}

        return await _handle(request, "memory_retire", work)

    # -- ASOP v3.6 chain records (agentco/chains.py) ------------------------

    @app.post("/chains/manifests")
    async def post_chain_manifest(request: Request) -> JSONResponse:
        """Record a chain manifest. Any authenticated engine may: the record is
        checked against THIS store's versions and digests, and the first one
        for a chain is what it starts under. Moving it later is a person's."""

        def work(actor: str, payload: dict) -> dict:
            return chains.record_manifest(
                conn, library, actor=actor, doc=payload.get("manifest"),
                agent_label=payload.get("agentLabel"),
            )

        return await _handle(request, "chain_manifest", work)

    @app.get("/chains/{chain}")
    async def get_chain(chain: str, request: Request) -> JSONResponse:
        """The manifest a chain runs under now, every manifest recorded for it,
        and its adoptions. `chain: null` with 200 for a chain nobody pinned,
        for the reason `GET /sops/{id}` answers a miss that way."""

        def work(actor: str, payload: dict) -> dict:
            return {"state": "accepted", "chain": chains.chain_view(conn, chain)}

        return await _handle(request, "chain_get", work)

    @app.get("/chains/{chain}/impact")
    async def get_chain_impact(chain: str, request: Request) -> JSONResponse:
        """What adopting `?to=<manifest digest>` would change, computed. Read it
        before recording the adoption; anyone may, an agent proposing one too."""

        def work(actor: str, payload: dict) -> dict:
            return {"state": "accepted",
                    **chains.impact(conn, chain, request.query_params.get("to") or "")}

        return await _handle(request, "chain_impact", work)

    @app.post("/chains/{chain}/adoptions")
    async def post_chain_adoption(chain: str, request: Request) -> JSONResponse:
        """A declared human moves the chain to manifest `to`. The impact is
        computed here; a body carrying one, or naming who adopted, is refused."""

        def work(actor: str, payload: dict) -> dict:
            # Who is asking, before what they sent (spec 0.6.1 §10's order).
            chains.require_person(actor, declared_humans, "record an adoption")
            named = sorted({"impact", "adopted_by", "adopted_at", "from"} & set(payload))
            if named:
                raise Refusal(
                    code="author_from_signature",
                    message=f"the body names {named}; the plane computes or signs each of them",
                    remediation=(
                        "Send only `to` (and `reason`). Who adopted is the signature, when "
                        "is the clock, `from` is what the chain runs under now, and the "
                        "impact is computed from the two manifests — never typed."
                    ),
                    http_status=400,
                )
            return chains.adopt(
                conn, chain=chain, to=payload.get("to") or "", actor=actor,
                humans=declared_humans, reason=payload.get("reason"),
                agent_label=payload.get("agentLabel"),
            )

        return await _handle(request, "chain_adopt", work)

    @app.post("/approvals")
    async def post_approval(request: Request) -> JSONResponse:
        """A declared human approves an artefact at a digest, optionally only a
        subset of its subjects (`asop.approval/1`)."""

        def work(actor: str, payload: dict) -> dict:
            chains.require_person(actor, declared_humans, "record an approval")
            named = sorted({"approved_by", "approved_at"} & set(payload))
            if named:
                raise Refusal(
                    code="author_from_signature",
                    message=f"the body names {named}; the signature and the clock already did",
                    remediation="Send `artefact`, `digest` and, to approve part of it, `subset`.",
                    http_status=400,
                )
            return chains.record_approval(
                conn, actor=actor, humans=declared_humans,
                artefact=payload.get("artefact"), digest=payload.get("digest"),
                subset=payload.get("subset"), agent_label=payload.get("agentLabel"),
            )

        return await _handle(request, "approval_record", work)

    @app.get("/approvals")
    async def get_approvals(request: Request) -> JSONResponse:
        """Every approval of `?artefact=`; with `&digest=`, whether the latest
        binds that digest."""

        def work(actor: str, payload: dict) -> dict:
            params = request.query_params
            artefact = params.get("artefact")
            if not artefact:
                raise Refusal(
                    code="invalid_request",
                    message="?artefact= is required",
                    remediation="Name the artefact, by the name a `requires` or a fan-out uses.",
                    http_status=400,
                )
            return {"state": "accepted",
                    **chains.approvals_of(conn, artefact, params.get("digest"))}

        return await _handle(request, "approval_get", work)

    @app.get("/metrics")
    async def get_metrics(request: Request) -> JSONResponse:
        def work(actor: str, payload: dict) -> dict:
            return {
                "gate1": metrics.gate1_status(conn, operator=app.state.operator),
                "latency": metrics.verb_latency(conn),
                "timeToFirstEvent": metrics.time_to_first_event(conn),
                "conflictPrecision": metrics.conflict_precision(conn),
                # Keys lenient routes ignored, per verb, since this process started.
                "ignoredFields": app.state.ignored.as_dict(),
            }

        return await _handle(request, "metrics", work)

    @app.get("/divergence")
    async def get_divergence(request: Request) -> JSONResponse:
        """Read the accumulated digest WITHOUT delivering it.

        Delivery marks pointers as reported and is a cadence-boundary action
        (`agentco-registry digest --deliver`). A GET that silently consumed
        the backlog would mean whoever refreshed the page first was the only
        person who ever saw it.
        """

        def work(actor: str, payload: dict) -> dict:
            return divergence.collect(conn)

        return await _handle(request, "divergence", work)

    return app


def get_conn(app: FastAPI) -> sqlite3.Connection:
    return app.state.conn
