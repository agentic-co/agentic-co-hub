# Shared memory

The design is [ADR 0006](decisions/0006-hub-memory-design.md). This page states what is
**built**, slice by slice, and what is not. Everything not listed as built is not built.

## The switch: `AGENTCO_MEMORY`, off by default

> **Experimental in version 1** ([ADR 0011](decisions/0011-v1-definition.md), decision 5). Shared
> memory ships off by default, and the 1.0 wire promise does not cover `/memory`: its routes, fields
> and parameters may change in a minor release.

Shared memory is **off** unless an operator sets `AGENTCO_MEMORY=on` (owner decision 2026-10-18):
its slices land on main before the whole of ADR 0006 does, and a hub must not start holding and
serving owner-labeled items because it was upgraded. `on`, `true`, `1` and `yes` enable it; `off`, `false`, `0`, `no`, empty and unset leave it off. Any
other value refuses to start.

While **off**:

- every `/memory` route answers **`404 memory_disabled`** — one uniform body whatever the route, after
  authentication, with the remediation naming the switch. 404 rather than 503 because the feature does
  not exist on this hub, as opposed to being temporarily unavailable;
- the memory store is **never opened** (no JSONL file, no SQL store object), so nothing can be written,
  read or announced;
- the migration still applies, harmlessly: the memory tables exist and stay empty;
- the pulse reports `memory: disabled` in its plane facts, and MCP `whoami` reports `memory: disabled`.

While **on**: everything below, exactly as built.

## Built: the item store (M1)

A memory item is a short authored record held next to the ASOPs (`agentco/memory.py`):

| Field | Meaning |
|---|---|
| `item_id` | assigned by the hub (`mem-…`) |
| `label` `{owner, level}` | the owner label. **Fixed for the item's life**: content for another label is a new item, never a relabel |
| `layer` | `personal`, `shared` or `public`. `session` and `episodic` are refused: they stay in the harness. The `public` layer holds exactly the items whose owner is `public` |
| `authority` | the one hub that owns the item. An item written here is authoritative here; an item applied from another hub is a **read-only replica** that only moves forward by a newer version from its authority |
| `version` | +1 per authoritative write |
| `kind`, `title`, `body`, `tags` | the content (`kind`: `lesson`, `constraint`, `fact`, `note`) |
| `applies_to` | optional `{asop_id, step?}`: the procedure the lesson belongs in (ADR 0006 §6) |
| `provenance` | **required** `{kind, ref}`: where it came from, as a pointer |
| `pinned`, `review_by` | the class exempt from decay and reinforcement, with a calendar review date |
| `status` | `active` or `retired`. Nothing is deleted |

Every write appends the whole record to an audit (`memory_versions`, or `<store>.audit` for JSONL).

On the SQL backends the audit row and the item commit in one transaction, and `MemoryChanged` is
put on the feed after that commit, not inside it. A write that rolls back announces nothing. If the
announcement fails, the write stands and the failure is logged on the hub; that event is not resent.

Backends: JSONL at `AGENTCO_MEMORY_STORE` (default `memory.jsonl`) when `AGENTCO_DB` is unset;
the `memory_items` / `memory_versions` tables (migration 0013) on SQLite or Postgres when it is set.
This hub's id is `AGENTCO_HUB_ID` (default `local`).

### Routes

| Route | Who |
|---|---|
| `POST /memory` `{label, layer, title, body, provenance, kind?, tags?, applies_to?, idempotencyKey?}` (`idempotencyKey` is optional) | any actor cleared for the label |
| `GET /memory?layer=&kind=&tag=&retired=1` | returns only what the caller is cleared for |
| `GET /memory/{id}`, `GET /memory/{id}/history` | same; an item you are not cleared for answers exactly like one that does not exist (`memory_unknown`, 404) |
| `POST /memory/{id}/revise` `{fields…, expected_version?, idempotencyKey?}` | cleared actor; authoritative items only (`replica_read_only` otherwise) |
| `POST /memory/{id}/pin` `{pinned?, review_by}` | declared human only |
| `POST /memory/{id}/retire` | declared human only |

`tag=` works on `GET /memory` and `GET /memory/search`. Repeat it to require several tags
(`?tag=export&tag=retry`); all must be on the item, matched exactly and case-sensitively as
stored. It runs after the clearance wall and before search ranking and its limit, so it only
narrows. An empty `tag=` matches nothing. `/memory/search` still needs `q`. A hub from before
this filter ignores `tag=` and returns the unfiltered list.

### Clearance (`agentco/clearance.py`)

A clearance is a level per data owner. An item opens when its owner is granted and its level is at
or below the grant; levels compare only within one owner. Two apply and both must say yes:

- **the hub's**: `AGENTCO_HUB_CLEARANCE=acme:confidential,globex:internal` (or JSON);
- **the actor's**: the key table's object form, `{"kofi": {"secret": "…", "clearance": {"acme": "internal"}}}`.

The effective clearance is their per-owner minimum. **Unstated is not cleared**: a hub or an actor
with no clearance reads only `public`. Levels are `AGENTCO_MEMORY_LEVELS`, low to high, default
`all,internal,confidential,private` — a choice, not a finding; the ADR gives no order.

## Built: the wall on every read path (M2)

Clearance is applied **in code, before** anything ranks, searches, filters or counts. Every path
below is tried by an under-cleared actor in `tests/test_memory_wall.py`.

| Read path | How it is walled |
|---|---|
| `GET /memory`, `GET /memory/{id}`, `/history` | the store's read methods take the effective clearance; counts exclude what it does not open |
| `GET /memory/search?q=` | the candidate set is the cleared list; match, order and count never see a walled item |
| `/revise`, `/pin`, `/retire` on an item you cannot see | the same `memory_unknown` 404, same body, as an id that does not exist |
| `GET /events` (HTTP) and the MCP `events` tool | `MemoryChanged` events carry the label, never content; `events.read` drops any the reader's clearance does not open, from the page and the count |
| internal feed readers: write-back, conformance, anything calling `events.read` with no viewer | no viewer → no memory events at all |
| the divergence digest | built from snapshots; it never reads memory |
| the pulse | its published event count excludes memory events |
| hub level | the hub's clearance narrows every actor's: lowering it hides items already stored |

`GET /memory/clearance` returns the caller's effective clearance — what a harness partitions by.

**Connector requirement (ADR 0006 §2).** An agent cleared for two owners can carry one owner's
content into the other's work through its own memory, and the hub cannot see that. A harness
cleared for more than one owner must run **one partition and one session per owner**, and open
each session only with the items that owner's clearance returns. This is the harness's to enforce.

### Known limits — open, documented, not claimed closed

The ADR walls **content**. These leak metadata, timing or existence and stay open; each one that a
test can observe has a test pinning the current behaviour, so closing it flips a test.

1. **Feed sequence gaps.** A reader does not see a walled event, but the `seq` numbers it sees
   skip over it and `nextCursor` moves past it: it learns that something it cannot read happened.
   (`test_known_limit_a_feed_sequence_gap_…`)
2. **Per-verb call metrics.** `/metrics` reports latency and counts per verb, `memory_create`
   included, to any authenticated reader. (`test_known_limit_metrics_…`)
3. **Metadata to the cleared.** A reader cleared for a label sees who wrote each version
   (`history`), the authority and the version numbers.
4. **Timing.** Response time is not equalised between a walled item and a missing one, and a write
   to a label changes nothing a reader can time today but is not designed against.
5. **Pulse liveness.** The pulse's per-actor "last seen" includes memory writes: that an actor was
   active, not what it wrote.
6. **Agent memory.** Whatever a cleared agent's harness does with an item after it is read.

## Built: usefulness and decay (M3)

`agentco/memory_engine.py` is pure and deterministic: no I/O, no wall clock, no randomness. The
store persists its state (`memory_state`) and an append-only credit history (`memory_credits`,
migration 0014; `<store>.state` / `<store>.credits` for JSONL).

- **The clock is exposure.** An item ages only when a run retrieved it and did not invoke it.
- **Credit only what was invoked, against a verified outcome.** `POST /memory/traces
  {workItemId, invoked, retrieved}` is reported once per work item, by the actor that executed it.
  The **plane derives the outcome** from that item's gate: done through a gate = verified success,
  `verify_failed` = verified failure, anything ungated or self-reported failed = unverified. An
  `outcome` in the body is ignored. Success raises strength and resets age; failure resets age, is
  counted, and does not raise strength; unverified changes nothing.
- **The owner's rating is the strong event**: `POST /memory/{id}/rate {rating: up|down}`, human-only.
- **Power-law decay with an activation floor**: `activation = max(floor, strength · (1 + age/age_scale)^−d)`.
- **Decay never deletes.** At `cold_threshold` an item goes cold: kept, auditable (`GET
  /memory/{id}/state`), out of default retrieval (`?cold=1` shows it). It returns by **demand
  pull** (`POST /memory/{id}/revive`) or **periodic replay** (`POST /memory/replay`, human-only
  until it runs on the pulse), **on probation** and flagged for **reconsolidation** (cleared by a
  revision or `POST /memory/{id}/reconsolidate`). A verified failure on probation sends it back.
- **Pinned items** take no decay and no reinforcement; `GET /memory/reviews` lists those whose
  calendar `review_by` has come.

### Parameters — none is validated

| Parameter | Default | Meaning |
|---|---|---|
| `decay_exponent` | 0.5 | the power law's exponent |
| `age_scale` | 10 | exposures per unit of age |
| `floor` | 0.05 | activation never goes below this |
| `cold_threshold` | 0.1 | at or below this, an item goes cold |
| `initial_strength` | 1.0 | a new item's strength |
| `success_gain` | 0.5 | per verified success |
| `rating_gain` / `rating_down_factor` | 2.0 / 0.5 | the owner's rating |
| `revive_strength` | 0.5 | strength on revival |
| `probation_successes` | 3 | verified successes that end probation |
| `replay_batch` | 5 | items one replay pass revives |
| `pinned_review_days` | 90 | suggested calendar review interval |

**Status: open** (owner, decision 8, 2026-10-18; ADR 0006). *Revisit when* real action traces measure
them. The three-valued outcome they act on (verified success / verified failure / unverified) is
**confirmed** by the owner the same day.

**Origin: engineering defaults chosen for this implementation, from no measurement.** ADR 0006
says no parameter is validated, and these are not. Override with `AGENTCO_MEMORY_PARAMS` (JSON)
and record where any value you set came from. One thing the tests already show: the power law's
tail is long. With these defaults an item at strength 1.0 goes cold after 990 unused exposures,
and one at strength 4.0 after about 16,000. Whether that is right is a measurement, not a
judgement this page can make.

## Built: spaces inside one hub (ADR 0009 §3)

A team that shares a hub with other teams of the same owner gets a **space**, a path such as
`agency/team-delivery`. The hub's root is `""`. The actor's space is declared in the key table beside
its clearance (`{"kofi": {"secret": "...", "clearance": {"acme": "internal"}, "space":
"agency/team-delivery"}}`) or injected with `create_app(spaces=...)`. An actor with none is at the root.

- **Reading:** an actor sees items in its own space and in every ancestor, merged. It never sees a
  sibling's space or a child's. The rule rides on the effective clearance, so list, search, get,
  history, reviews and traces all apply it, and the existing "unknown" answer covers an item in
  another team's space.
- **Spaces are a soft wall.** They separate for relevance, inside what the owner label already
  allows. They never open what the label does not. Anything that must be secret from another team
  belongs to a different owner.
- **Writing:** an item is written in its writer's own space, and an absent `space` means that one.
  A write naming another space, including an ancestor, is refused `space_not_writable`, because it
  would be a promotion nobody approved.
- **Moving:** a declared human widens an item to an ancestor or narrows it back down its own line
  with `POST /memory/{id}/space {to, expected_version}`. Each move is a new version, audited as
  `space`, and keeps the item's id and history. A move into another team's space is refused
  `space_move_lateral`. This is the primitive the promotion path will approve through; finding
  candidates is not built.
- **The feed:** `MemoryChanged` carries the item's space beside its label, and never its content.
- **Existing items** (migration 0017, and JSONL rows without the field) read as the root, so
  turning spaces on changes no reader's view until an actor is given a space.
- **Replicas** from another hub land at the root, because another hub's paths mean nothing here.

## Built: the outbox verbs `memory_create` and `memory_revise`

This verb is on `main` and ships in 1.0.0 (it was first planned for 1.1 and merged early; it is additive, and it is
experimental like the rest of `/memory`).

A harness with no AgentCo configuration can push a memory item by appending a `memory_create`
line to its outbox ([`outbox.md`](outbox.md#memory_create)). The payload is the `POST /memory`
body, the drainer's signature is the author, and the hub applies the same label, clearance and
`memory_disabled` rules it applies over HTTP. The optional `idempotencyKey` on `POST /memory` (the outbox sends its line id, so a replayed line writes one item) is part of the same change.

This writes an item **directly, at a label the signing credential is cleared for**. The review
pipeline of ADR 0006 section 3 (blind validator, aggregate check, batch approval) is still not
built, so nothing holds an item for review: whoever holds a credential cleared for a label can
put an item at it, through the outbox exactly as through HTTP.

`memory_revise` ([`outbox.md`](outbox.md#memory_revise)) writes a new version of an item, under
the same walls. It requires `expected_version`, and `POST /memory/{id}/revise` takes the same
optional `idempotencyKey`, so a replayed line bumps the version once.

**One intake.** The drainer publishes through the same signed `POST /memory` and
`POST /memory/{id}/revise` routes, and the hub has no separate code path for the outbox verbs: it
writes memory only through what those routes go through. The planned review step for memory intake (ADR 0006 section 3, roadmap "Version 1.1", not built)
therefore has two entry paths to cover, HTTP and the outbox, and covers both by sitting on that
one intake. Nothing on the hub side may write memory for an outbox verb around it.

`/memory` stays experimental and off by default (`AGENTCO_MEMORY=on`), and it remains outside the
1.0 wire promise; the verbs inherit all three.

## Not built yet

The review pipeline of ADR 0006 section 3 (blind validator, aggregate check, batch approval);
admission by surprise (a capture-time novelty check);
the residuals pipeline (M4), planned for 1.1 (not built) as one intake that covers both the HTTP route and the
outbox verb (see the roadmap's "Version 1.1" section); MCP tools, CLI, capture and the lesson → ASOP hand-off (M5); the
memory channel between hubs (ADR 0007).
