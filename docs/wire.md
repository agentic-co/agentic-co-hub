# Request bodies: strict and lenient routes

Owner decision 2026-10-18. Every HTTP route declares what its body may contain (`ROUTE_BODIES` in
`agentco/app.py`); `tests/test_wire.py` fails CI on a route without a declaration.

## Strict — an unknown key is refused `422 unknown_field`

Routes where a dropped key can silently remove a safety property. Before this, a misspelt `verfiy`
on `POST /work` filed an **ungated** item with a 200.

| Route | What a dropped key could remove |
|---|---|
| `POST /work` | the gate (`verify`), blockers, assignment |
| `POST /work/pull` | the capabilities a claim is checked against |
| `POST /work/{id}/report` | the fence, the idempotency key, the attestation |
| `POST /work/{id}/resolve` | the outcome an assignee settles an item with, and the snooze time |
| `POST /work/{id}/answer` | the option an answer names, and the key that makes a retry one answer |
| `POST /work/{id}/revise` | the new text, the version it was read at, and the key that makes a retry one revision |
| `POST /snapshots`, `/sops/{id}/revise`, `/sops/{id}/activate` | the optional `idempotencyKey`: a retry from the same actor returns the recorded outcome |
| `POST /work/{id}/attest`, `/adjudicate` | the gate's evidence, the ownership epoch, `verifyAttempt` (the item's `verify_failures`), the idempotency key, the adjudication |
| `POST /scope-claims` | a claim's paths and lease, and its optional `idempotencyKey` |
| `POST /sops`, `/sops/{id}/revise` | a procedure's gates and chaining fields; on `/revise` also the hub-owned `provenance` pointer (below) |
| `POST /sops/{id}/run` | a run's blockers, chain pin, bindings |
| `POST /chains/manifests`, `/chains/{chain}/adoptions` | a chain's pins, a person's adoption |
| `POST /approvals` | a person's approval — an absent `subset` approves **every** subject |

A key a route refuses by name with its own code (`author`, `adopted_by`, `verify` on a run, …) keeps
that refusal: the specific code wins over `unknown_field`.

## Lenient — served, with `ignored: [...]`

Every other route: release a scope claim, snapshots, digests, activate, retire, promote, propose,
and every `GET`. The response carries `ignored`, the key is logged, and `GET /metrics` counts it
under `ignoredFields` (per process: it starts at zero on restart).

## Per-actor routes, the derived read agent, signed queries

ADR 0008 §3.3 and §6. A credential can be confined to named routes, and a read is made *as the
signer*.

**Route allowlist** (`agentco/authz.py`). In the key table's object form, next to `owner` and
`clearance`:

```json
{"relay-1": {"secret": "…", "routes": ["attest", "events"]}}
```

`routes` names the verbs `_handle` is called with (`events`, `attest`, `work_pull`, `work_list`, …;
`authz.VERBS` is the complete list and a test keeps it equal to the verbs `app.py` uses). Checked
right after authentication and **before the body is read**; a refusal is `403 route_not_allowed`
whose remediation names the operator act (add the verb to that entry's `routes`, or remove `routes`).

- No `routes`: unrestricted, as every table written earlier. An empty list reaches nothing.
- A malformed `routes` (not a list of strings) fails closed for that actor only; signing for everyone
  else is unaffected. An unknown name grants nothing, so a typo narrows access, never widens it.
- Read on every request, so an edit applies on the next request, as revocation does.
- `transport` is a **reserved group** for the answer route and its receipts. Neither exists yet, so it
  expands to nothing today and `["transport"]` reaches nothing; name the verbs you mean until the
  envelope work fills the group in.

A transport credential therefore cannot reach `GET /work`, which returns every item's `result` and
gate metadata.

**The partition transport class** (ADR 0008 §8 B1/B2). A relay that carries a person's answers
across a partition is declared with `"class": "transport"` and a REQUIRED `owner`, the person it acts
for (its *party*, `auth.owner_of`):

```json
{"relay-a": {"secret": "…", "owner": "dana", "class": "transport"}}
```

An entry with no `owner`, or a `class` this build does not know, is not loaded: it authenticates
nobody. It cannot be the owner's own key (an entry may not own itself). A `routes` list beside it can
only narrow what follows. The class reaches only:

| Route | What it gets |
|---|---|
| `GET /hub` | `{hubId, label}`: the generated 32-hex id and the configured label (every actor may read it) |
| `GET /work?ready=1` | ready items assigned to the party or to an actor the party owns; never unassigned, never anyone else's. Any other query parameter (`agent`, `status`, …) is `400 transport_query_refused`; without `ready=1` it is `403 route_not_allowed` |
| `GET /work/{id}` | the party's vehicles (`metadata.verifies` set) and the item each verifies; anything else answers exactly like a missing id (`404 work_item_unknown`) |
| `GET /events` | `HumanKeyEnrolled` and `HumanKeyRevoked` rows only; other rows are dropped from the page (the cursor still advances) and `?kind=` naming another kind returns nothing |

The answer route and its receipts will join this set (`authz.TRANSPORT_ANSWER_VERBS`, empty today).
Every other route, including `POST /work/{id}/attest`, `POST /work`, `POST /work/pull`, `GET /runs`,
`GET /sops` and memory, is `403 route_not_allowed`. For every other actor `GET /work/{id}` returns the
item or `404 work_item_unknown`.

**The agent of a ready-work read is the signer.** `GET /work?ready=1` filters by the actor that signed
the request; the query's `agent` is never used to choose. Naming anyone else, on `?ready=1` or on a
plain list, is `400 agent_from_signature`; naming oneself is accepted. Behaviour change: a
non-operator `?ready=1` used to return the whole ready set; it now returns what that actor could pull
(unassigned items and its own), the same set `POST /work/pull` offers.
*Exception:* the registry's declared operator (`AGENTCO_REGISTRY_OPERATOR`) may name any agent or
none. It already reads the whole queue through the unfiltered list, so the filter protects nothing
from it, and it is how an operator sees queue health across lanes. A human or an administrator who is
not the operator gets no exception.

**Signed queries — required by default since 1.0.** A signature over the old string, without the
canonical query line, is refused `401` on any request that has a query, with no configuration. The
client library (`Registry._call`, and so the CLI, the outbox drainer, the MCP remote backend and the
federation push) signs the query already, and so do `agentco/conformance.py`'s loopback client and
`tools/loadtest.py`; `tests/test_signed_query_clients.py` runs them against a hub with the variable
**unset**.

`ASOP_REQUIRE_SIGNED_QUERY` is kept for one release as the **opt-out**. Unset, empty, `1`, `true`
or any value this build does not recognise means *required*. Only an explicit `0`, `false`, `no` or
`off` (case-insensitive, surrounding whitespace ignored) re-allows the legacy signature, and while it
does, known issue 6b is open for whoever still signs the old string. A typo can therefore never
re-open it. The variable is removed together with the legacy signature in the release after 1.0.

**Upgrade note (pre-1.0 to 1.0).** Behaviour change: a client that signs `METHOD\npath\ntimestamp\nsha256(body)`
and sends a query now gets `401 unauthenticated`. Requests with no query are unaffected, and so is
every client that signs the fifth line. Before upgrading a hub, find any such client (the `401`s on
`GET /events?…` and `GET /work?…` are the signal) and move it; if one cannot move yet, set
`ASOP_REQUIRE_SIGNED_QUERY=0` on the hub for this release only. Hubs that already set `=1` need no
change.

## Scope conflicts carry `holderAttested`

A conflict record (`conflicts[]` on the `POST /scope-claims` answer, the same records the session
hook reads through `leases.conflicts_for`) is
`{withHolder, holderAttested, theirIntent, overlaps: [{mine, theirs}]}`. `holderAttested` is
`true` when the *other* lease named its `holder` in the payload and that name is not the actor who
filed it, so the conflict rests on an unverified claim; the session block then reads
`vs kofi (attested, unverified)`. The conflict still fires: the flag is information for the reader,
not a filter. Additive: a client that ignores unknown keys is unaffected. On a `ScopeConflict`
event the key is spread from the same record, so there `holderAttested` qualifies `withHolder`
(the claimant's own flag is on its `ScopeClaimed` event).

## Scope claims: what counts as the same place

`POST /scope-claims` takes `repo` and `prefixes`. Two claims intersect when they name one repository
and overlapping directories, judged as the forges and checkouts judge them, not byte for byte.

- **Repo.** Compared NFC-normalised and case-folded: `Acme/Web-Platform` and `acme/web-platform` are
  one repository (GitHub and Azure DevOps agree). Surrounding whitespace is trimmed.
- **Prefixes.** Each path segment is compared NFC-normalised and case-folded, with trailing dots
  and spaces dropped (Windows ignores them). `src/Budget`, `src/budget`, `src/budget.` and the NFD
  spelling of `src/café` are one directory. A dot inside a name is kept: `src/v1.2` is not `src/v1`.
  Case is folded even though git paths are case-sensitive: a false conflict on a case-sensitive
  checkout costs a conversation, a missed one costs lost work. Overlap is still segment-wise, so
  `src/budget` and `src/budgeting` stay disjoint.
- **Refused, not repaired.** A `repo` or prefix containing an invisible character (zero-width
  space/joiner, byte-order mark, bidi marks, soft hyphen, C1 controls, line/paragraph separators) is
  refused with `control_character`; a prefix segment made only of dots or spaces is refused with
  `bad_path_segment`. Nothing is silently stripped.
- **Echo.** The response, the events and the conflict records carry the spelling the claimant sent
  (after the existing slash and dot-segment cleanup); the folded form is only used to compare, to
  find stored leases, and to pick the per-repo claim lock. A prefix list is de-duplicated by the
  folded form, first spelling kept. Wire shapes are unchanged.
- **Leases already stored** were written verbatim and are matched at read time by the same rule, so
  no migration is needed. A stored prefix that today's rules would refuse is still read and still
  compared; it just cannot be created again.
- `Scope(...)` applies the same validation as `Scope.parse(...)`.

## Ownership epochs

`owner.epoch` on `GET /runs/{id}`, the `epoch` a transfer returns, the one a `not_the_owner`
refusal states, and the `epoch` `POST /work/{id}/attest` takes are all in the ASOP 0.6.1 §7.2
count: 0 for a run never transferred, +1 per transfer. An attest without `epoch` claims 0; an item outside a run is at epoch 0 and refuses any other value (`not_the_owner`). Records
stored in this hub's earlier count (1 at filing) are rebased once at start (`docs/asop.md`).

## The `provenance` pointer on `sop_revise`

*Ships in 1.0.0 (migration 0019).* `POST /sops/{id}/revise` (and the `sop_revise` MCP tool and outbox line, through
`changes`) accepts `provenance`: exactly `{"kind": "run", "ref": "run:w-0001"}`, two non-empty
strings (`kind` up to 64 characters, `ref` up to 2048), the same pointer a memory item carries
([ADR 0006](decisions/0006-hub-memory-design.md) section 3). It says where this change came from as
data a reader can follow. It is stored with that version only and never carried forward, so a
revision that names none records none, and it is returned as `provenance` on every response that
returns the version (`sop_get`, `sop_revise`, `sop_activate`, `sop_retire`, the active list). A
malformed pointer is a 4xx refusal and nothing is written. `POST /sops` still refuses the key: a first
version has no earlier thing to have come from.

It is **hub-owned, not an `asop-spec` field**: the installed record contract does not model it, so
it is not in the generated field-provenance table below and the record's digest does not cover it.
If a spec release adds a field of the same name, `tools/asop_fields.py watch` will report it as one
the hub does not forward, and this copy should be retired in favour of the spec's.

## Who reads what on `GET /events`

The feed is one table, filtered on the way out by who is reading:

- `MemoryChanged` opens only to a reader cleared for its label (ADR 0006); with memory off there
  are none.
- `DigestReceived` (federation, ADR 0005) is **sender-scoped**: a declared federated child
  (`ASOP_FEDERATED_CHILDREN`) reads only the digests it sent; every other reader reads all of them.
- Everything else is visible to every signed reader.

A hidden row is left out of `events` and `count`, and `nextCursor` still moves past it, so a page
the reader cannot see does not stall a poller. The MCP `events` tool reads the same function, so
the same rules apply locally and over the relay.

## What the message says

Each unknown key gets the closest valid key and its **provenance**, from the bundled table
`agentco/field_provenance.py` (no network call, ever):

- `'entry_gates' exists since asop-spec 0.6.0 (asop/chain field); this hub has 0.5.0 installed: upgrade to asop-spec>=0.6.0`
- `'handoffs' is an asop-spec asop/chain field (since 0.5.0), … but this route does not take it here`
- `'verfiy' (did you mean 'verify'?) — 'verfiy' is unknown in every released asop-spec (0.4.0, 0.5.0, 0.6.0) and to this hub`

The table is generated from the released contracts: `python tools/asop_fields.py regenerate
[VERSION …]`. A test fails if the installed contract has a field the table does not.

## The weekly watch

`.github/workflows/asop-spec-watch.yml` (weekly, and on demand) runs `tools/asop_fields.py watch
--github`: if PyPI has an asop-spec newer than the lock, it diffs that release's record, step, gate,
attestation and chaining fields against the table and the ASOP record's columns, and opens **one**
issue — `asop-spec X.Y.Z adds fields the hub does not forward: …` — with the update checklist (lock,
allowlists, columns, provenance table, docs). An open issue with the same title is never duplicated.

## Renamed refusal codes (owner decision 9, 2026-10-18; spec 0.6.1 §10)

The hub follows the spec's 0.6.1 text (mabidoli/asop PR #9, c6aad52). Order: **who is asking is
settled before what they sent** — a non-human gets `human_required` before any refusal about the body.

| Situation | Code now | Formerly (deprecated `aliases`) |
|---|---|---|
| a non-human attempts `chain_adopt`, `approve` or `run_transfer` | **`human_required`** (403) | `capability_mismatch` |
| a declared human who is not an administrator attempts `run_transfer` | **`transfer_refused:administrator`** (403) | `capability_mismatch` |
| a transfer with no reason | **`transfer_refused:reason`** (400) | `transfer_invalid` |
| a transfer to the store that already owns the run | **`transfer_refused:same_owner`** (400) | `transfer_invalid` |
| a transfer whose `to` is not an exact name, or not this hub or a registered store | **`transfer_refused:malformed`** (400) | `transfer_invalid` |
| an impact or adoption naming a target manifest not recorded for the chain | **`manifest_unknown`** (404) | `manifest_member_unknown` |

The administrator registry is `ASOP_ADMINISTRATORS`; the deprecated `AGENTCO_ADMINS` is read only when
it is unset, and is ignored when both are set (docs/asop.md, run ownership).

`transfer_refused:stale` (the spec's rule for a `from`/`epoch` that is not the run's current owner and
epoch + 1) cannot arise here: the route computes `from` and the epoch and refuses either in the body.

**Unchanged, per §10's table of human-only verbs ("No existing code changes"):** `sop_retire` and
`promote` → `revision_policy:human_only`; a `human` gate's attestation → its existing codes; a `human`
role's step → `capability_mismatch`; and the hub's own memory verbs — pin, retire, rate, replay — keep
`capability_mismatch`, the code they shipped with. `capability_mismatch` otherwise means a capability or
role binding failure; `manifest_member_unknown` means an absent or draft member.

**Legacy uses and `aliases`.** Each renamed refusal's payload carries the old code in `aliases`,
deprecated on arrival. The spec lists the same pairs in `asop.refusals.LEGACY_USES`, which readers must
accept through v3.7 (`LEGACY_UNTIL`); the hub drops `aliases` after one minor. The codes live in the
hub's own `agentco/errors.py` (`RENAMED`), because 0.6.1 was unreleased when they shipped;
`tests/test_refusal_codes.py` fails if the installed contract spells them differently or does not list a
hub rename as a legacy use (skipped while the installed contract predates them).
