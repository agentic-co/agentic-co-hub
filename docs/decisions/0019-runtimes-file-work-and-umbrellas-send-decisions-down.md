# 0019 — Runtimes file work on their own hub, assignees settle it, and an umbrella sends decisions down

**Date:** 2026-12-14 · **Status:** ACCEPTED (owner direction: "a runtime should be able to create a work
item on its hub, and the hub's items should reach the runtime"); BUILT on the hub side · **Amends:** the
"no tool may file" rule of [`docs/outbox.md`](../outbox.md), as far as the direct, signed `POST /work` is
concerned · **Builds on:** [`0013`](0013-harness-pull-work-push-events.md), [`0017`](0017-umbrella-hubs.md)

> A decision with no revisit condition is doctrine. Every record here carries one.

## Context

A hub's queue could be read and executed by a runtime, but the runtime had no sanctioned way to put work
INTO it, and nothing let a person's own answer ("done", "not mine", "later") reach the hub for an item that
is theirs. Two things were true at once:

- `POST /work` already accepts any authenticated, unrestricted actor. The code never said "only the operator
  files". The rule "any tool may push, no tool may file" lived in the outbox's verb set and in prose, and it
  was about the zero-config, fire-and-forget path, where a line is relayed later under the machine's own
  credential.
- Items filed for a person have no lease. `POST /work/{id}/report` is fenced on a lease a person never takes,
  so a human item could be listed and never answered.

So the question is not "can a runtime file" but "under which credentials, with which limits, and who can answer".

## Decision

### 1. Who may file, and what that does not mean

`work_create` is reachable by:

| Credential | May file | Notes |
|---|---|---|
| the operator | yes | unchanged |
| a runtime or agent credential with no `routes` list, or one that lists `work_create` | yes, **on its own hub only** | this record |
| an umbrella, with the credential a member issued to it | yes, **on that member only** | section 3 |
| a `class: transport` credential | **never** | not in `TRANSPORT_VERBS`; a relay carries answers, not work |
| a credential whose `routes` omit `work_create` | no | the operator's per-actor lever, unchanged |
| the outbox drainer | no | `work_create` stays outside `PUSH_VERBS`. The cheap, deferred path still carries only statements about work already in hand |

A credential is only ever valid on the hub that issued it, so "its own hub only" is a property of how keys
work, not a new check. There is no cross-hub filing with a credential from a third hub.

What filing by a non-operator guarantees, all of it already true and now stated and tested
(`tests/test_runtime_filing.py`):

- **Attributable.** `metadata.filed_by` is the signer, stamped by the hub. A payload that names `filed_by`
  is refused `metadata_reserved`. The filer keeps sight of what it filed, even once it is assigned to somebody
  else (`authz.item_in_reach`).
- **Idempotent.** A natural key makes a re-run a no-op that returns the existing item. A runtime that files from
  a scheduled sweep MUST send one. The key is the caller's identity for the work; the hub does not invent one.
- **Labelled.** The filer sets `metadata.origin` (`runtime`, `umbrella`, `inbox`, and so on). It is
  self-reported, like an agent label: it says where the filer says the item came from, and `filed_by` says who
  signed.
- **Not self-gated.** The gate rules are unchanged: a filer cannot make itself the verifier of its own item.

**Revisit** if a deployment needs a runtime to be allowed to file only for its own party. That is a per-key
`assign_within_party` flag in the key table, and it is cheap to add. It is not built because no deployment has
asked for it, and refusing cross-party assignment by default would break the SOP-run path that binds roles to
other actors.

### 2. The assignee settles an item without a lease: `POST /work/{id}/resolve`

Body `{"outcome": "done" | "declined" | "snoozed", "result"?, "until"?}`. Verb `work_resolve`.

- **Authority is the signature.** The signer's party must own the item's assignee (`auth.owner_of`, the same
  rule `item_in_reach` uses). A runtime credential whose key-table entry says `owner: dana` answers for items
  assigned to `dana`, and for nobody else's. An unassigned item is nobody's to answer. Refusal:
  `not_the_assignee`, 403.
- **`done`** lands DONE and records `resolved_by` and `resolved_at`. The same answer twice is a no-op, so a retry
  after a lost response is safe. A **gated** item is refused (`gate_pinned`, 409): this is a second way to reach
  DONE and must not step past a gate, the same reason `retire` refuses.
- **`declined`** returns the item to the pool, unassigned and PENDING, and appends `{by, at, reason}` to
  `metadata.declined`. The item is not lost and nobody's opinion of it is erased.
- **`snoozed`** records `metadata.snoozed_until`. Nothing else changes. The hub does not hide the item: hiding
  is a reader's choice, and the hub has no clock-driven state to wake it with.
- **A leased item is refused** (409): somebody is working it. A settled item is not re-opened.
- Not a transport verb. A relay does not answer for a person with this route; it carries a signed answer
  (ADR 0008).

This is the smallest verb that makes the human half of the lifecycle exist on the hub. It adds no status.

### 2a. The assignee answers without settling: `POST /work/{id}/answer`

Added after section 2: `done`, `declined` and `snoozed` could not say anything without also moving
or parking the item. Body `{"text", "option"?, "idempotencyKey"?}`. Verb `work_answer`.

- **The same authority as `/resolve`.** The signer's party owns the assignee.
- **Nothing about the item's state changes.** `{text, option, by, at}` is appended to
  `metadata.answers` and `metadata.answered_at` is stamped. Readers tell an answered item from an
  unanswered one by `answered_at`. View rows carry `answers` (the last 10) and `answeredAt`.
- **A settled item is refused** (`work_conflict`, 409), as `/resolve` refuses it. A leased item is
  not: an answer takes nothing from its holder.
- `text` is 1 to 2000 characters and `option`, when sent, is one of a decision item's
  `metadata.options` labels (`answer_invalid`, 400). An item holds 50 answers (`answers_full`, 409).
- The feed gets `WorkAnswered` with the item's id, assignee and time, never the text.
- `answers`, `answered_at` and `answer_keys` are plane-owned metadata keys.

### 2b. The filer revises the text: `POST /work/{id}/revise`

An item whose source moved on showed the text it was filed with for as long as it stayed open. Body
`{"title"?, "description"?, "expected_version"?, "idempotencyKey"?}`, at least one of the first two.
Verb `work_revise`. The hub's copy is the current one.

- **Only the actor that filed it** (`metadata.filed_by`, stamped from the signature), else
  `not_the_filer`, 403. The exact actor: not the assignee, not another credential of the same party,
  not the operator. An item with no recorded filer (filed before the stamp existed, or in process)
  cannot be revised.
- **Open items only.** A settled item is `work_conflict`, 409, as for `/answer`. A leased one is not
  refused. An unknown id is `work_item_unknown`, 404.
- **`title`** is 1 to 500 characters and **`description`** (`metadata.description`) at most 20000,
  else `revision_invalid`, 400. Any other key is 422.
- **Every earlier text is kept** in `metadata.text_history` as `{version, title, description,
  replaced_by, replaced_at}`; `metadata.text_version` counts from 1 (absent means 1), with
  `text_revised_by` and `text_revised_at`. Read it with `GET /work/{id}`. An item takes 100
  revisions; the next is `revisions_full`, 409, and nothing is dropped.
- A stale `expected_version` is `work_conflict`, 409. Text equal to the current text changes
  nothing. A repeated `idempotencyKey` from the same actor returns the item unchanged.
- The feed gets `WorkRevised` with the item's id, assignee, version and time, never the text.
- `text_version`, `text_history`, `text_revised_by`, `text_revised_at` and `text_keys` are
  plane-owned metadata keys; `description` stays the filer's to set when filing.

### 3. An umbrella sends a decision down as a work item

[`0017`](0017-umbrella-hubs.md) says "writes go to the member through the ordinary routes, by a credential the
member issued". This record builds that path: `agentco umbrella file <member> "title" --kind decision|task
--as <viewer> [--assign <actor>] [--body-file F]`.

- It signs `POST /work` with the credential **that member** issued, from the members file. Nothing the member
  did not authorise becomes possible: its allowlist, natural-key rule and gate rules apply as to any caller.
- `--as` is required and must be a **viewer** the members file lists. The file is the umbrella's whole statement
  of who may act for it, and it already fails closed (mode 0600, no inline secrets). The viewer travels as
  `X-AgentCo-Agent-Label: umbrella/<viewer>` and as `metadata.umbrella_viewer`, so the member sees who asked.
- The item carries `origin: umbrella`, `work_kind: decision|task`, and the body as `metadata.description`. The
  natural key is derived from member, kind, title and body, so sending the same decision twice is one item.
- Only `decision` and `task` may be sent. The member's person answers through section 2.
- The umbrella stores nothing about the item. The member holds it; the umbrella reads its state the same way it
  reads everything else, through the member's `GET /views/me`.

**Revisit** with per-viewer credentials (0017 §2): until a deployment has viewers with different rights at one
member, one credential per member serves every viewer, and the label is the only record of who.

## What is NOT claimed

- That a runtime may file into somebody else's hub. It cannot; it has no credential there.
- That filing is free of consequence for the assignee. It is the same consequence it always was; it is now
  attributable and idempotent.
- That `snoozed` or `declined` mean anything to a reader that does not implement them. The hub stores the fact.

## Costs and consequences

- One route and one verb. `authz.VERBS` and `ROUTE_BODIES` are updated, and the tests that keep them equal to
  `app.py` pass.
- A human item can now be answered by a credential the operator declared as the person's. The operator's
  `owner:` entry is therefore consequential: it is what lets a runtime answer for its person. A runtime
  with no owner entry can answer only items assigned to itself.
- `resolved_by` and `resolved_at` join the plane-owned metadata keys.

## Revisit condition

Revisit if filing volume from runtimes needs a rate limit per actor, if a deployment needs `assign_within_party`
(above), or if answering an item needs more than three outcomes.
