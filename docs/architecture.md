# Architecture

> **Status: outline.** This document states the shape and the invariants. Sections marked
> *(planned)* are designed but not extracted yet — see [roadmap](roadmap.md).

## The problem, stated precisely

An organisation has N people running M agent harnesses, where no two harnesses are the
same and nobody controls all of them. They already share one anchor: a system of record
(Azure DevOps, Jira, Linear, GitHub Issues). The system of record is not inadequate — the
layer *above* it does not exist:

1. **Nobody holds the objectives** the organisation just decided to run on, in a form an
   agent can read.
2. **Nobody can see** that two agents are working the same directory.
3. **Nobody can tell** that a document moved after someone built against it.
4. **No escalation from any harness has a delivery guarantee.** An agent that asks a
   human a question and gets no answer has failed silently, in someone else's system.

AgentCo is the smallest thing that holds exactly those four.

## Boundaries — what the plane owns

The plane is authoritative for exactly three classes of thing:

- **Objectives** — because nothing else holds them.
- **Coordination claims** — the assertions people and agents make about each other's
  work: who is in which directory, what version something was built against.
- **Its own audit** — the record of decisions it made.

Everything else is a **cache**, carrying `observed_at` and `source`. Dropping every cache
must change no answer the plane gives. That test is what stops a coordination layer
becoming a second system of record by accretion.

> **The law:** never hold a competing version of a fact another system owns.

## Primitives

### `ScopeClaim` — the concurrency primitive

An advisory declaration: *"I am working in these directories, with this intent."*

Scope is `(repo, path-prefix set)` at **directory granularity** — prefixes, not globs. A
prefix must name at least `k` segments below the repo root (`k = 2` initially), so a claim
on `src/` is refused with a remediation naming the requirement.

This specificity rule is load-bearing rather than fussy. Ten people each holding a claim
on `src/` is the *default* outcome if nothing refuses it; every claim then intersects
every other, conflicts fire constantly, and within days everyone learns the registry is
noise. Making concurrency visible is most of the value and none of the political cost —
**but only if the visibility is precise.**

Intersection is segment-wise prefix overlap computed as a set operation, so `src/budget`
and `src/budgeting` do **not** collide. A conflict fires only between two *different*
holders and carries **both intents**, so *prototype vs implement* reads differently from
*implement vs implement*.

The registry publishes its own precision: conflicts fired ÷ conflicts acted on. Below a
floor, the granularity rule is wrong and the fix is `k`, not more claims.

### `Snapshot` — a pointer, never a copy

*"I am working from this version of that."* One call records a URI plus a cheap version
token — a git SHA, a content hash, a document eTag. **The body is never stored**, which is
asserted against the database file's raw bytes rather than through the API.

*Never fetched* holds for the HTTP resolver too: `resolve_https` sends a HEAD request and keeps
it a HEAD across redirects (urllib would otherwise re-issue a redirect as GET and transfer the
body). Every redirect hop is checked for admission before it is followed, the connection goes to
the address that passed the check, and environment proxies are ignored for that request
(`agentco/snapshots.py`, `tests/test_v1_snapshot_admission.py`). A pointer whose URL gives no
`ETag` or `Last-Modified` is recorded as unresolved rather than fetched.

This is the invariant most worth defending, because violating it is how a coordination
layer quietly becomes the document store it promised not to be.

### `DivergenceObserved` — at the cadence boundary, deliberately

When a snapshotted pointer's version token changes, that is recorded and **accumulated**.
It is delivered at a cadence boundary — a daily batch, a weekly review — never in real
time.

The gating *is* the product. Real-time notifications on every document change are exactly
what the people who need this are already drowning in.

Honest limits, stated because they decide the value: it covers only artifacts somebody
snapshotted (**no snapshot, no signal**); it needs a stable URI plus a cheap version
token, so a local file on somebody's laptop has nothing and no design fixes that; and it
detects *that* something moved, not *whether it matters*. Deciding that is the human's
job.

### The change feed

A totally-ordered, authenticated, replayable log. Cursor-based, **not** timestamp-based:
the cursor is opaque, monotonic and resumable, so a harness that has been offline for a
month gets everything it missed rather than a window.

Opacity is deliberate. A timestamp cursor loses events written inside one clock tick and
invites clients to do arithmetic on it, which turns a resumable feed into a windowed query
— and from then on, changing the storage is a breaking change.

**Retention, without a silent gap** (owner decision 10, 2026-10-18). The feed is kept forever
unless an operator prunes it — `agentco prune-events --days N [--apply]` (dry by default), or the
pulse on `--apply` when `AGENTCO_EVENT_RETENTION=<days>` is set (unset: never). A prune deletes only
a **contiguous prefix** — everything below the first event still inside the window, so an event
backdated into the window keeps all that follows it — and records the **retention floor**, the oldest
seq still held (`meta.events_retention_floor`). Then:

- every `GET /events` page carries `retainedFrom: <floor>` (1 means nothing was ever pruned);
- a cursor at or past `floor - 1` resumes exactly: nothing lost, nothing replayed;
- a cursor **older** than that is refused **`410 cursor_expired`**, naming the floor, with the remedy:
  resync current state from the stores (`GET /work`, `/sops`, `/runs`, `/chains`), then resume with
  `since=v1:<floor - 1>` — or read with no cursor, which begins at the floor. Never a quiet skip;
- the pulse reports `eventsRetainedFrom` in its plane facts, and what a prune did under
  `housekeeping.eventRetention`.

The same refusal reaches the MCP `events` tool and the `Registry` client (HTTP 410). The write-back
pass reads the local feed with a stored cursor, so an expired one fails that pass loudly.

### Work coordination *(partially extracted)*

A queue with a **fenced lease protocol**: compare-and-swap claim plus a fencing token, so
a worker whose lease expired cannot report results over the work that replaced it. One
uniqueness rule on the ingest path, so no source can invent its own idempotency mechanism.

**Renewing a lease** (owner decision 10, 2026-10-18). A long step keeps its lease alive with
`POST /work/{id}/renew {attempt, ttlSeconds}` (`Registry.work_renew`):

- only the **current fence holder** renews: another actor is `not_the_holder`; a superseded
  attempt is the stale-fence `work_conflict` (a lapsed-but-unreclaimed lease is still renewable, as it is still reportable); a step of a run moved by an administrative transfer is
  `not_the_owner`;
- a renewal changes **only the expiry**: the fence (`lease_attempt`) does not move, so the holder reports
  on the same attempt afterwards; the repair budget is untouched; nothing is emitted on the change feed;
- it is **capped** at a maximum total lease age, `AGENTCO_LEASE_MAX_AGE` (seconds or `90m` / `24h` / `2d`;
  default 24h, an unmeasured default), counted from the claim that took the lease. An expiry is never set
  past the cap, and a renewal at the cap is refused `lease_max_age`: work that runs longer should report
  and re-file;
- the pulse reports every held lease's age, time left and renewals against the cap (`housekeeping.leases`).

There is no MCP `work_renew` tool: the MCP surface is at its fourteen-tool ceiling
([ADR 0004](decisions/0004-mcp-surface-under-asop-v3.md), option C) and a fifteenth tool is a new
decision. The remote MCP backend already carries the call for when it is.

### Hub network *(planned; one slice of it built)*

Today a hub has at most one upstream and sends it a digest, nothing more
([0005](decisions/0005-federated-hub-topology.md)). The hub side of one topology, a person
answering a gate with a signed envelope ([0008](decisions/0008-control-loop-personal-and-company-hubs.md),
[`envelope.md`](envelope.md)), is built; the graph below is not. The accepted design is a graph:
any number of connections per hub, each opening a declared subset of four
channels — work, answers, memory, notices — under a signed per-owner clearance
that only narrows per hop and gates before routing. Work is pulled, not
assigned: the hub is a stigmergic board of leases and pointers, runtimes
self-select, may decline with a reason, and unclaimed work escalates to a human.
Full record: [`decisions/0007-hub-network-graph-and-channels.md`](decisions/0007-hub-network-graph-and-channels.md).

## Storage

Three backends, one set of interfaces. JSONL under an advisory file lock is the default;
`AGENTCO_DB=<path>` selects SQLite — one file, or `AGENTCO_DB=postgresql://...`/`postgres://...`
selects Postgres — one database ([roadmap](roadmap.md#where-the-stores-live) has the
resolution table and the reasoning).

The protocol does not change between any of them, and that is enforced rather than
intended: the lease logic has exactly one implementation, and both database-backed stores
inherit it, overriding only how a row is read and written. Under SQLite the compare-and-swap
is `BEGIN IMMEDIATE` — the write lock is taken *before* the read the write is conditioned on
— followed by an update conditioned on the attempt it was decided against. A read, then a
write, with the transaction opened around only the second half, is the shape that passes
every single-process test and fails the moment a second machine pulls the same queue.

Postgres gets there by a different route rather than by copying SQLite's lock: a thin
connection adapter (`agentco/pgadapter.py`) presents the same `sqlite3.Connection` surface
this codebase's SQL is written against — `?` placeholders, `with conn:`, `cur.lastrowid` —
over a real `psycopg` connection, so none of `events.py`/`leases.py`/`snapshots.py`/
`metrics.py`/`divergence.py`/`sqlstore.py` needed a second, PG-dialect copy of a single
query. What the adapter does NOT paper over is `BEGIN IMMEDIATE`'s whole-database lock
itself — Postgres has no such lock, and does not need one: the fenced claim's own
compare-and-swap `WHERE` clause, plus `SELECT ... FOR UPDATE` on the one contested row, and
`pg_advisory_xact_lock` on a brand-new natural key with no row yet to lock, carry the same
correctness under Postgres's READ COMMITTED that the whole-database lock buys for free
under SQLite. `sqlstore.py`'s docstrings on `SqlQueue._mutate` and `.create` say which
primitive and why, at the two places it actually matters.

Schema changes go through numbered migrations recorded in the database itself, applied
once and one transaction each, so every database is at version N or at N-1 and never halfway
through. Migration 1 is the schema that already exists in deployed registries, written to be
safe to apply to them — a migration system that only works on empty files is one nobody can
adopt. Where SQLite's DDL is not portable (`AUTOINCREMENT`, `INSERT OR IGNORE`), that one
migration carries a Postgres-dialect rewrite (`GENERATED ALWAYS AS IDENTITY`, `ON CONFLICT
... DO NOTHING`) alongside it; every other migration's DDL already runs unchanged on both.

### `ASOP` — a procedure that is a versioned sequence of gated steps

A standard operating procedure is an object, not a block of text pasted into
every item that follows it. Since **ASOP v3** (ratified 2026-09-04,
[`ASOP.md`](https://github.com/mabidoli/asop/blob/main/ASOP.md)) the object is a versioned,
ordered sequence of **steps**, and a step is what earlier versions called the
procedure.

Two things follow from that grain, and they are the whole of what v3 changed.

**A run is a tree.** `run(asop_id, inputs, bindings)` files a parent work item
pinned to `(asop_id, version)` carrying the run's inputs, plus one child per
step pinned to `(asop_id, version, step)`. Each child carries a COPY of its
step's text, its gate, and `blocked_by` taken from the step's `after` — so a
plan-vs-actual review reads the words the executor was actually handed even
after the procedure moves on, and a parent cannot close while a step is open.
Filing goes through the same parent/child path everything else uses, so the
decomposition bounds (7 children, 3 deep) apply to a run tree as they do to a
goal.

**The gate is on the step, authored with the version.** Before v3 the record
had no gate and whoever filed the work supplied one. Where the filer sits on
the executor's side — the ordinary case for a single-operator organisation —
that is the executor's own side authoring the check it will be graded by,
which is the failure the contract exists to prevent. So a run supplies no gate
and is **refused** if it passes one.

**Bindings come from the caller.** An ASOP names *roles* — `implementer`,
`validator` — never agents, which is what makes the artefact shareable: two
organisations run the same version with different agents and their outcomes
are still counted against the same thing. Which agent fills a role is a fact
about a harness's own roster, so the plane never invents one. A role with no
binding refuses (`role_unbound`), bindings that break a `distinct` constraint
refuse (`constraint_unsatisfiable`), and so does a judged step bound to the
same actor as the step it judges — the one constraint the contract requires
whether or not the author wrote it down.

So does a binding naming an actor the registry has no key for. A binding is a
LABEL and the runtime pulls as its own configured actor; get the label wrong
and the step is filed, ready, correct in every other respect, and claimable by
nobody, because an actor that cannot authenticate can never pull. Refused at
filing, where the name is still in front of whoever typed it. An empty key
file means UNDECLARED and checks nothing — that is what an in-process caller
and a JSONL-only install have, and refusing every run on the absence of a
registry would be refusing on missing configuration rather than on a fact.
The four declaration postures (humans, verifiers, adjudicators, actors) differ
deliberately and are stated side by side in `agentco/policy.py`'s module
docstring, so that nobody changes one to match another.

The other half of that is time, and it is `agentco pulse`'s: a step bead
sitting ready, bound to an actor that has never pulled it, past that actor's
declared cadence (or a day, undeclared), is an `attention` finding naming the
actor and how long it has waited. A key file cannot answer this one — an actor
can authenticate and still never run — and nothing else in the plane would
ever mention it, because a run nobody pulls looks exactly like a queue with
nothing in it.

**A template is not an instance.** An ASOP never enters the queue — if it did
it would be claimable, and a template that can be completed is a bug.

Every run refusal fires before anything is filed, so a refused run leaves the
queue byte-identical: a draft or retired version (`sop_refused`), a missing
declared input (`inputs_missing`), an unbound role, an unsatisfiable
constraint, and a tree that would break the decomposition bounds.

Pinning is what makes the procedure evaluable at all: a run that referenced
"the ASOP" rather than "v3" would attribute its outcome to text that has since
changed. `outcomes_by_version()` groups runs by version **and by step**,
reporting **counts** rather than a bare success rate — a rate is gameable in
both directions, since a procedure applied to progressively harder cases looks
like it is degrading, and failures re-filed as new runs look like improvement.
In-flight work counts as neither outcome, and a version with nothing finished
reports `None`, never `0`. The per-step rows are the reason the grain moved:
"did the rewrite of step 2 help" is a comparison of two step rows, and before
v3 there was no such row.

That pin is the same relationship a snapshot has to a document, so the same
question applies: `drifted()` reports in-flight runs whose procedure has moved.
It reports and never migrates — re-pointing running work at a newer procedure
changes the job under whoever is doing it.

**A run closes itself.** When a step's report lands `done` — by its own
attestation, by a verifier's verdict, or by a park clock resolving `pass` —
the write that lands it also checks the container that step belongs to, in
the same transaction. If every step of that container is `done`, the
container closes and a run-level plan-vs-actual is written from the per-step
reviews (§5.5, §6.2). Only `done` counts: `verify_failed` and
`awaiting_verify` release nothing downstream (§5.2), and a run that closed
over a parked gate would be reported finished while somebody is still being
asked to look at it. A nested step is itself a container, so the close walks
bottom-up, bounded by the same three levels the tree is.

It matters because `outcomes_by_version` reads a run parent's status as the
RUN's outcome. Left to a person to close, every finished run counted as
in-flight — the per-version measurement is the whole reason the grain moved,
and it was quietly not working. An ordinary goal filed by a planner is never
closed this way: nobody said its children are the whole of it, and the pin is
what tells the two apart. `agentco pulse --apply` repairs containers stranded
before this shipped by calling the same function, never a second copy of it.

**A step may be another ASOP.** `uses: {asop_id, version}` files the inner
procedure's tree as that step's children, pinned to the inner version. Depth
counts against the three-deep bound, checked while the run is planned rather
than half-way through filing it. Sequencing *between* procedures is
deliberately not here: that is orchestration, and the contract puts it in the
harness (§11.4). `next_sop` and the chain walk it fed were dropped with v3.

#### Lifecycle

Drafting a revision does not promote it. The version in use stays in use until
it is explicitly activated, so writing an improvement is a safe act rather than
one that quietly takes the live procedure out of service. `retire` withdraws a
version with no successor: no new runs file from it, runs already in flight
finish under their pin, and the record is kept forever — a retired version that
stopped resolving would make every outcome counted against it unreadable.

Revision and activation are policed when the reviser is an agent
(`agentco/policy.py`), now per step.

A step carrying `money` or `irreversible` must be gated `human`, refused at
authoring by the record itself — v2 enforced that at filing, and the tag half
was lost when v3 tied the human-gate rule to a role's kind. The record knows
those two names; a registry that ADDS to the set through
`AGENTCO_PROTECTED_TAGS` enforces its own additions plane-side, because the
contract cannot enforce a set it was never told. Without that half, an added
tag would freeze a step against agent edits while still letting anyone author
it closable by nobody, which is the half that matters.

The protected rule is **absolute**, not differential: if any step of the
version being revised — or of the version that would result — carries `money`
or `irreversible`, an agent may not revise or activate it at all. A
differential reading (refuse only when that step's own body changed) let an
agent rewrite everything *around* a `money` step and then put the result into
service, on the reasoning that it had not touched the step. It had changed the
procedure the step runs in, which is the thing a person was meant to look at.

The ratchet is differential, because it is about a demotion and a demotion
needs something to be demoted *from*: a step's class moves toward human only,
where "human" means its role's kind or its gate's kind is human, and removing
a human step is the same demotion by deletion. That leaves one hole, which a
**first activation** closes: when no version has ever been active, the version
being activated is also the baseline, so every differential check is vacuous
and an agent could put a brand-new draft with a human step straight into
service. On a first activation the ratchet is absolute too — agents may draft,
only humans activate (§6.4). It is checked after the protected rule, because
every protected step is human-gated now, so both fire on the same step and
only one of them names why: "this step is money" is the answer, "this step is
human-gated" is a consequence of it.

No agent revision moves a field into a state a human moved it away from. Who
is human is what the operator declared in `AGENTCO_HUMANS` — never inferred,
and an undeclared registry polices everyone.

Two verbs are human-only outright, because there is no proposed version to
compare and so no diff a rule could read: **`retire`**, and **`promote`**.

#### The improvement loop

It exists now, and it is per step. A divergence is **adjudicated** by a party
that is not the executor: `good` feeds that step's `proposals`, `bad` feeds
that step's `common_mistakes` (capped at three per step — the cap is the
discipline). `propose()` drafts the next version from the adjudications nobody
has consumed, and a step that diverged more than once in one pass also earns a
structural proposal on the sequence, because the same divergence recurring at
the same boundary is evidence for a split or a reorder rather than another
line of prose.

Who may adjudicate is **declared**, like who may verify — `ASOP_ADJUDICATORS`
alongside `ASOP_VERIFIERS` (the `AGENTCO_*` names are read as fallbacks). Both
fail **closed** (ASOP §5.3, §9): an undeclared verifier set lets no route answer
a judged or human gate — only a declared human may — and an undeclared
adjudicator set lets only declared humans adjudicate. The verifier set used to
fail open on the argument that refusing attesters makes judged gates resolve on
their clock; it does not, because the clock path never attests. The timer
hazard is reported by `agentco verifiers`, not prevented.

**`promote(run_id)`** is the front door: a completed run tree becomes a draft
ASOP, beads to steps, executors to roles, `blocked_by` to `after`. It is
refused when an active ASOP already covers the run's `task_type` — two
procedures for one type of task means outcomes counted in two places and
compared in neither, and the path for a variant is a new *version*. Human-only
in v3; agents may draft revisions, a person decides that a shape is a
procedure.

#### Legacy records

Rows written before v3 are upgraded, never dropped. Migration 0009 adds an
`asops` table and copies every `sops` row forward as a one-step ASOP; the
`sops` table itself is left byte-identical as provenance. The JSONL store
applies the same upgrade on read, because a file store has no migration runner
to hang one off. A v2 record carried no gate, so the upgrade has to choose
one, and it fails **closed** to a `human` gate: a deterministic gate would
assert that the record's `validation` prose is a command that exits 0, which
nothing ever checked, and a judged gate would route to a route nobody
declared. The blast radius is small by construction — only a v2 record that
was ACTIVE at the moment of the upgrade can be run at all — and one human
revision replaces it with the real gate.

### Review routing *(planned)*

A decision reaches a **named** human, with an acknowledgement, a claim deadline, an
explicit defer reason, and escalation to a role when unclaimed. An offer transfers
execution, never responsibility: the offering side keeps the finalizer, and work cannot
reach a terminal state until the accepting side publishes a terminal attestation or the
offer expires and returns.

A cross-boundary handoff into the void is the failure this exists to close.

### Shared memory *(partly built, experimental, off unless `AGENTCO_MEMORY=on`)*

Lessons and ASOPs are one memory system. Every item carries an owner label
`(owner, level)`, has exactly one authoritative hub (others hold versioned
replicas and propose changes upward), and is retrieved only after deterministic
label enforcement — a gate before ranking, never a weight. Usefulness is judged
by use against an externally verified outcome; decay is power-law on an exposure
clock with a pinned exempt class, and never deletes. Proven lessons graduate into
ASOP revisions. Session and episodic memory stay in the harness. Full record:
[`decisions/0006-hub-memory-design.md`](decisions/0006-hub-memory-design.md); what is built, and
what is not (the residuals path, the lesson hand-off, the memory channel between hubs), is in
[`memory.md`](memory.md).

## Umbrella hubs

A hub that centralizes other hubs takes the **umbrella** role, and the hubs it centralizes are its
**member hubs**. The role is generic and is not tied to a kind of hub: a person's hub with their client
hubs, a business-unit hub with its team hubs, and an organization hub with its business-unit hubs are the
same relationship. An umbrella shows member content only as a **live lens**. `GET /views/umbrella` (and
`agentco umbrella view`) reads each member's `GET /views/me`, signed with a credential the member issued
for that viewer, labels every result with its source and age, and returns it without storing it. A member
that is down or refuses is a row with a status; it does not fail the read. Membership is declared on both
ends (the member issues the credential, the umbrella lists the member in `AGENTCO_UMBRELLA_MEMBERS`), and
with no declaration nothing flows. Step 1 reads one hop only. Decision record:
[`0017`](decisions/0017-umbrella-hubs.md).

### The ritual view

A person who runs a recurring review across several organizations needs more than `/views/me`: what
finished since the last review, what is open, and what is waiting on their choice. `GET /views/ritual?since=<ISO 8601>`
returns that for the signer (open items as `/views/me`, items closed since `since`, items marked as
decisions with a `summary` and `options` of `{label, pros, cons}` read from item metadata, and counts).
It is a sibling route, `/views/me` still takes no parameters, and it carries titles and those two
fields only, every string capped. `GET /views/umbrella/ritual` and `agentco umbrella ritual [--since ISO |
--since-hours N] [--json | --markdown]` fan it out to every member with the same machinery as the
umbrella read and render ONE markdown summary grouped by member (needs your decision, done since, open,
counts). Each member's answer is rebuilt from a whitelist and no member's material is an input to another
member's request, so members never see each other. Nothing is stored. Decision record:
[`0018`](decisions/0018-ritual-view.md).

## Integration surface

Two encodings over **one semantic core**: plain HTTP, and MCP for harnesses that speak it.
A third encoding is added when it ships, not before.

A conformance suite holds the transports to the core: `agentco conform --level` runs the same
scenarios over the MCP roster, the remote MCP relay and HTTP, and the L1 outbox, and reports where
they differ (`agentco/conformance.py`, `tests/test_conformance.py`). Every MCP tool is also a thin
wrapper calling the same function the HTTP handler calls.

Authentication is per-actor HMAC to start — one line of config, no identity-provider
consent required — with OIDC as the path for organisations that want it (not built). **The
actor is always taken from the token, never from the payload.** An unknown actor and a bad
signature get the same `401 unauthenticated`, and a GET's query string must be covered by the
signature unless the operator opted out with `ASOP_REQUIRE_SIGNED_QUERY=0`.

That is narrower than it sounds and the difference matters. The *actor* — who made the
call — cannot be forged. The `holder` field of a scope claim is a separate, payload-supplied
value, so a caller can file a lease naming a colleague. The lease records that as
`holderAttested`, and **the conflict record other people read carries that flag too**
(`docs/wire.md`, "Scope conflicts carry `holderAttested`"), so a conflict raised by an
unverified claim is distinguishable from a verified one. The conflict still fires; the
flag lets the reader weigh it.

## Connectors

Everything organisation-specific is a connector, and connectors are configuration:

- **Systems of record** — Azure DevOps, Jira, Linear, GitHub Issues *(planned)*
- **Delivery** — Teams, Slack, email *(planned)*
- **Identity** — OIDC providers *(planned)*

Naming Azure DevOps is fine; it is a product thousands of organisations run. Naming *your*
organisation's instance is configuration and does not belong in this repository.

## The ASOP contract package

The gate schema (`deterministic` / `judged` / `human`, with attestation) and
the record shape (`SopStatus`, the `ASOP` and `Step` dataclasses,
`validate_asop`, `validate_step`, and the legacy `SOP`/`validate_fields` kept
readable for the upgrade) live in `asop-spec` — a separate distribution (import
name `asop`), in its own repository and published independently of this one. `Refusal`,
the one exception type the contract speaks in, moved with them.

The reason is the AgentCo Harness: a standalone execution runtime in a
separate repository, extracted from the same private implementation this
plane was, that grew its own gate schema under a different name for the same
axis (`class` instead of `kind`) with its own optional fields (a staged
`checks` ladder, `cwd`/`timeout_s`/`rubric`/`judge_route`). Two schemas
answering the same three-way split — deterministic re-run, judged by a
different route, addressed to a human — is not a divergence either side
chose; it is two extractions from one system that had not yet had to agree
with each other. `asop.gates.validate_gate` is that agreement: one normalised
shape, with the one thing that actually differs between callers — whether
the park-clock group is mandatory — exposed as an argument (`require`)
rather than hidden as an assumption.

This plane imports `asop` as an ordinary dependency (`asop-spec>=0.4.0,<1` in
`pyproject.toml`, resolved from PyPI; the lock is at 0.6.1 and CI also installs
0.4.0, 0.5.0 and 0.6.0). `agentco/gates.py`, `agentco/errors.py` and `agentco/sop.py`
are now thin shims: they call into `asop.gates` / `asop.errors` / `asop.sop`
with this plane's own calling convention (`require=("clock",)`, its own
`MAX_PARK_SECONDS` ceiling) and re-export what callers in this repo already
expect, so nothing outside those three files had to change.
`agentco.errors.Refusal is asop.errors.Refusal` holds by construction — the
plane does not define its own `Refusal`, it imports the shared one — which
is what lets a `try/except Refusal` written against either side catch a
refusal raised by the other.

What did **not** move: `SopLibrary` (the versioned store — drafting,
revising, activating, instantiating work items, grouping outcomes by
version), file locking, and the revision policy. Those are about how a
procedure is KEPT, which is plane policy, not part of what a procedure IS.
Likewise `Unauthenticated` (an HTTP-transport concern) and `scope_too_broad`
(a `ScopeClaim` concern) stay in `agentco/errors.py` — a harness adopting
the ASOP contract has no reason to know what a scope claim is.

## Failure semantics

**Fail static.** If the plane is unavailable, nothing is blocked. Every tool falls back to
what it does today, and the plane reconciles on restart. This is true by construction while
the plane is advisory-only; the stage that introduces actuation makes it false, and that
stage requires a second operator before it ships.

## Deliberately not doing

- Becoming the place work lives.
- Blocking anybody's work.
- Holding document bodies.
- Writing to a system of record without an explicit, separately-gated path.
- Measuring individual people's throughput. A finding a person cannot dismiss is
  surveillance; a dismissal with a reason is data.
