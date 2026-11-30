# The connection harness — implementation plan

> This is the internal build plan. The user-facing "how do I connect my harness"
> guide is [`participation.md`](participation.md) — a near-identical filename was
> the first thing a reader tripped over, so the two are named apart deliberately.

> **Goal:** a coordination plane any agentic harness can connect to, without the
> plane knowing or caring which one it is.

Design decisions and their revisit conditions:
[`decisions/0002-participation-ladder.md`](decisions/0002-participation-ladder.md).
The contract being implemented: [`asop.md`](asop.md).

---

## Where the work actually is

The primitives are built. What is missing is almost entirely the **participation
edge** — the parts that let a harness the plane has never met do more than read.

| Capability | State | Level it unlocks |
|---|---|---|
| Scope claims, snapshots, change feed, work queue, leases | built, some proven | L2 |
| Decomposition bounds — parent/child, review bound, depth, repair beside | built (`work.enforce_decomposition`) | — |
| Verifier binding — `verify` counts only for `AGENTCO_VERIFIERS` once declared (DECIDE-L3 #1) | built (`policy.bind_capabilities`, in `claim` and `attest`) | L3 |
| Tier-1 splice (`inject`), session hook | built | L0 |
| MCP surface, HTTP surface, HMAC | built | L2 |
| Versioned SOPs, `outcomes_by_version`, drift | built | — |
| `verify` payload, gate statuses, attestation | built — on all three transports | L2/L3 |
| **Outbox + drainer + receipts** | built ([`docs/outbox.md`](outbox.md)) | **L1** |
| `verify` capability, judged routing, park clocks, quarantine digest | built (`agentco verifiers --route --sweep --quarantine`) | L3 |
| Write-back to an external system of record | built, opt-in ([`docs/writeback.md`](writeback.md)) | — |
| **Revision policy** — three rules an agent revision obeys, on `revise` and `activate` | built ([`agentco/policy.py`](../agentco/policy.py)) | — |
| **Adjudication tagging** — `good`/`bad`, adjudicator ≠ executor | built (`Queue.adjudicate`) | — |
| **Plan-vs-actual** — plan under the pin, review at completion | built (`work.plan_vs_actual`) | — |
| **Revision proposals** — accumulated from adjudications, drafted through the policy | built (`SopLibrary.propose`, `agentco lessons`) | — |
| **Lesson provenance** — the eval tells a loop-fed lesson from a hand-fed one | built (`SopLibrary.lesson_provenance`, `evals run --work-store`) | — |
| **`sop_revise` / `sop_activate` on MCP** and in the outbox push set | built (P4.4, P4.5) — tools eleven and twelve when written; the surface is now fourteen tools and nine push verbs | L2 |
| Conformance suite — core vs. HTTP, MCP, outbox; `agentco conform --level` | built (`agentco/conformance.py`) | all |

Nothing in the table is absent any more. **Shared learning, the headline claim,
has its write path on the primary surface** — `sop_revise` and `sop_activate` on
MCP, behind the revision policy — and the loop that feeds it: adjudication,
plan-vs-actual, proposals drafted by `agentco lessons`, and provenance the eval
harness reads. Phase 5 closed the two-write-path risk with a suite rather than a
habit. Phases 0 through 5 are built; the phases below are the record of how, and
the risks section is what still has to stay true.

---

## Phase 0 — Clear the ground

Small, no new concepts, and everything downstream is cheaper afterwards.

**Resolve the `divergence` collision.** The word names two unrelated things:
snapshot pointer movement (`agentco/divergence.py`, shipped and documented) and
ASOP plan-vs-actual. The spec already supplies the better word for the second —
it calls the tag *"an adjudication, not a confession"*. ASOP divergence becomes
**adjudication**; snapshot divergence keeps its name and its docs.

**Thread `agentLabel`.** An unverified, self-reported harness name carried
beside every authenticated actor, rendered with an explicit marker wherever it
surfaces. One field, one rendering rule, touched once now rather than in five
places later.

*Proven by:* a test that `agentLabel` never appears in any position where the
authenticated actor is expected, and that a payload attempting to set `actor`
is refused on every transport including the outbox.

---

## Phase 1 — Gates

The `verified` property, which everything else in the contract rests on.

- **`verify` payload on work items**, validated at the *write boundary*. A
  malformed gate is rejected, never silently no-op'd — a gate that quietly does
  nothing is worse than no gate, because it reports green.
- **Two statuses**: `awaiting_verify` and `verify_failed`. **Neither releases
  downstream `blocked_by`.** This is the momentarily-done race, and it lands
  directly on `WorkItem.unmet_blockers` and derived blockedness — the trickiest
  integration in the phase.
- **Attestation record**: check identity, exit status, environment fingerprint,
  timestamp, submitter identity. The plane verifies the record's *shape* and
  stores the claim. It never runs the command.
- **`attest` tool** (MCP) and endpoint (HTTP).
- **Refusal rule**: a report on a gated item *without* an attestation is
  refused. This is what keeps first-class verbs from costing integrity — the
  atomicity that bundling would have given is bought back as a refusal.
- **Re-verify invariant**: a fix item never substitutes for the work it repairs.
  The failed unit keeps its failed status, still blocking everything downstream,
  until **its own** gate re-runs and passes.
- **Retry policy**: first failure spawns one sibling fix item; second escalates
  to a human; never a third autonomous attempt.
- **Legacy scope guard**: gates apply only where a `verify` payload exists.
  Existing items keep legacy semantics. No backfill, no flood.

*Proven by:* mutation. Remove the "neither status releases blockers" clause and
the momentarily-done test must fail. Remove the write-boundary validation and a
malformed gate must reach storage. A test that cannot fail when the mechanism is
removed proves nothing, and this phase is where that bar matters most.

---

## Phase 2 — The outbox (L1)

The universal write path, and the phase with the most novel failure modes.

- **Format**: `.agentco/outbox.jsonl`, append-only, one verb per line, restricted
  to the *push* set. "Any tool may push. No tool may file" is a rule about the
  outbox before it is a rule about anything else.
- **`agentco drain`**: validates each line, signs with the machine credential,
  publishes, watermarks what it processed. Deployment guidance for launchd and
  systemd, because a drainer nobody scheduled is a file nobody reads.
- **Idempotency** via a client-generated line id, deduped through the existing
  ingest uniqueness rule. A drainer that runs twice must not double-publish.
- **Quarantine, not silence**, for malformed lines — the same shape
  `SopLibrary._write_all` already uses. An agent that writes garbage must find
  out.
- **Receipts** — `.agentco/receipts.jsonl`, written by the drainer, surfaced in
  the next Tier-1 splice along with rejections. This is **not optional polish**:
  an outbox write is fire-and-forget, and without a receipt the L1 experience is
  exactly *"I pushed and nothing happened"*, which the project names as the most
  adoption-lethal outcome available.
- **Single-drainer enforcement** via lockfile, and bounded file growth via
  watermark truncation.
- **Discovery**: the Tier-1 managed block gains a *how to publish* section. This
  is the whole mechanism by which an unconfigured agent learns the outbox exists
   — L1 without it is a feature nobody can find.

*Proven by:* a real second OS process writing the outbox concurrently with a
drain; a kill -9 mid-write leaving a file the drainer recovers from with exactly
one line quarantined; two drainers racing and publishing each line once.

---

## Phase 3 — The L3 verifier

Mostly assembly — capability routing already exists and is tested.

- **`verify` capability**; judged gates become verify work items, invisible to
  workers without it.
- **Liveness**: every gate declares maximum park time, escalation path, and a
  default. Silence past the deadline resolves by the declared default.
- **No verifier configured** is a first-class state: gated work resolves by
  default on the clock rather than parking forever. An org that never sets up
  L3 must still be able to use gates.
- **Stuck-gate quarantine** to a periodic digest. Since DECIDE-L3 (2026-09-03)
  a failed gate's re-verify offer has a clock too: past the gate's park time
  with nobody having claimed the vehicle, quarantine withdraws the offer and
  the digest names the item — never resolving it, because a failed gate that
  passed on a timer would be the plane manufacturing its own green. The same
  round settled two more: the idempotency key is read inside the lock, so an
  honest retry racing its own first attempt gets its result back rather than a
  fence refusal; and a human gate whose verifier is the item's assignee is
  refused at the write boundary, since only the clock could ever answer it.
  A judged gate's `verifier` stays an offer, not a binding verdict — binding who
  may verify at all is `ASOP_VERIFIERS` (legacy `AGENTCO_VERIFIERS`), which fails
  closed: a judged or human verdict lands only from a declared verifier or a
  declared human (`ASOP_HUMANS`), and an unset registry authenticates nobody.

---

## Phase 4 — Self-revision

The third ASOP property, and the one with a real behavioural claim behind it.
The order below is deliberate: the policy comes first, because the write path
it governs already exists over HTTP, and the first real consumer of this phase —
a harness running defect, feature and data-fix procedures against production
systems — needs the rails before it needs the loop.

- **Revision policy** — built. The rules `revise` and `activate` enforce when
  the reviser is an agent ([`agentco/policy.py`](../agentco/policy.py)). Generic
  to every registry, and each one computable because versions are immutable and
  each records its author and whether the operator had declared them human:
  1. **Protected tags freeze a step against agents.** A version carrying a
     protected tag — `money` and `irreversible` ship as the defaults; a registry
     adds its own through `AGENTCO_PROTECTED_TAGS` and can never remove those
     two — cannot be revised or activated by an agent at all, and no agent
     revision adds or removes a protected tag on any step. Tags are
     case-folded, so `Money` is not a way past a rule written for `money`.
  2. **A step's class ratchets toward human only.** `executor: human | agent`
     is the class. An agent may make an agent step human; it may never make a
     human step an agent step, or an unclassified one, which is the same
     demotion with the label removed.
  3. **No undoing a human.** An agent revision may not move any field into a
     state a human moved it away from — bring back what a human removed, remove
     what a human added, or restore what a human replaced — until a human moves
     it back. Versions written before authorship was recorded impose nothing.
  **Who is human is declared, never inferred**: the operator names human actors
  (`AGENTCO_HUMANS`), everyone else is an agent, and an undeclared registry
  polices every reviser. The kind comes from the authenticated actor and the
  declaration, never from the body. A human reviser is bound by none of the
  rules; what they protect — which steps exist, which are human, which carry
  `money` — is registry content that never lives in the plane. `activate` is
  policed against the active version, or the rule an agent cannot break by
  revising it breaks by re-activating the version from before the human's
  change. A refusal is HTTP 403 `revision_policy:<rule>`, and it writes
  nothing. The class and the tags are load-bearing, not labels: `instantiate`
  refuses an instance of a human or protected step that does not carry a
  `human` gate, on every transport.
- **Adjudication tagging** — built. `metadata.adjudication` on a work item:
  `good` / `bad`, the adjudicator's identity, pointed evidence, the executors
  it was checked against, and the pinned `sop_ref` so P4.3 can route it to the
  procedure. **Adjudicator ≠ executor, enforced, not documented**: the
  adjudicator is the authenticated actor on every transport, compared against
  every identity the plane recorded as having executed the item — the lease
  holder, the holder who reported it, and on a deterministic gate the
  attester — none of which a caller can set. An unexecuted item has no
  divergence to judge and is refused; a second adjudication is a dispute and is
  refused rather than overwritten (ASOP v2 routes disputes to escalation). The
  key is reserved at create, so it cannot be forged into an item. Transports:
  `POST /work/{id}/adjudicate`; an `adjudication` rider on `attest` over HTTP,
  MCP and the outbox — which is how it reaches the primary surface without a
  thirteenth tool (when written; `adjudicate` has since become its own tool, ADR 0004); and the `adjudicate` outbox verb. Refusals write nothing;
  a rider the executor offers refuses the whole `attest` call, a rider on a
  deterministic gate is refused up front (attesting one makes you an executor),
  and a rider that names its adjudicator is refused rather than ignored. Every
  holder the item ever had counts as an executor, reaped leases included; and
  `annotate` — the plane's own metadata merge — refuses plane-owned keys unless
  the caller is the plane, so the in-process boundary matches the transports'.
- **Plan-vs-actual review** — built. `instantiate` copies the procedure's own
  words (`title`, `definition_of_done`, `validation`, `entry_check`) under the
  pin as `metadata.sop_plan`, so the review reads what the executor was handed
  even after the procedure moves on. `report_result` on an item that pins a
  procedure writes `metadata.plan_vs_actual` at the moment of completion, while
  the lease still names the executor: plan beside actual — reported status,
  landed status, result, attempt, attestation, filed and reported times — plus
  computed flags (`gate_disagreed`, `retried`, `failed`, `awaiting_verdict`)
  that say where to look first. A verifier's later verdict lands beside the
  executor's claim, never over it. Nothing is judged: the plane records, the
  adjudicator concludes, and this is what they read. Both keys are reserved at
  create; `instantiate` holds the caller's own metadata to that rule before it
  files. An item that pins no procedure gets no review.
- **Revision proposals** — built. `SopLibrary.proposals` is the accumulated
  view over the adjudicated instances pinned to a procedure: `good` ones are
  revision proposals, `bad` ones are root-cause pointers, each marked with the
  draft that consumed it. `SopLibrary.propose` is the deliberate step — `agentco
  lessons --propose`, `POST /sops/{id}/propose` — that turns the pending ones
  into a DRAFT through `revise`: good adjudications land as entries in the
  procedure's `proposals` list (the evidence the next author reads; the plane
  never writes the prose), bad ones as `common_mistakes` — the lesson channel
  the eval harness measures. The draft is an agent revision unless the operator
  declared the caller human, so the policy holds in full: a protected step is
  refused, a lesson a human removed does not come back, a proposal a human
  dismissed stays dismissed — and is consumed as dismissed, so one human "no"
  never jams the pass for every adjudication after it. The lesson cap holds
  the lesson channel, not the loop: good proposals still draft, and the lessons
  the cap has no room for stay pending — neither dropped nor blocking — until a
  human prunes; only when nothing at all can move is the cap a refusal, and a
  loud one. Nothing here activates, and the existing versions are untouched: an
  instance pinned to v1 reads the same v1 after the pass. Proposals carry
  forward across versions until a reviser addresses or clears them.
- **`sop_revise` and `sop_activate` on MCP** — built, tools eleven and twelve
  of the twelve then registered (fourteen now), inside the byte budget. The write path for shared learning on the
  primary surface, behind the policy: the tool takes `changes` (SOP fields;
  `null` clears one) and the author is the process identity with the kind the
  operator declared in `AGENTCO_HUMANS`. In remote mode the proxy forwards
  neither — the registry takes the author from the signature and the kind from
  its own declaration, so a caller cannot become human by configuring a proxy.
  The same two verbs graduated from the outbox's reserved list into the push
  set, drained under the machine credential as drafts; `PENDING_VERBS` is
  empty and stays as the mechanism for the next name.

*Proven by:* the eval harness in [`../evals/`](../evals/README.md). Phase 4 is
the first point at which its `asop_lesson` arm has something real to measure —
until the loop closed, the lesson channel was hand-fed, and the arm could not
tell. Now it can: `SopLibrary.lesson_provenance` attributes each
`common_mistakes` entry to the loop (the `bad` adjudication `propose()` turned
into it, matched on the record, not the wording) or to a hand; the ledger
records that on every lesson-arm trial (`python3 -m evals run --work-store`);
and the report says which the arm measured, or that it does not know — never
either answer by default ([`tests/test_lesson_loop.py`](../tests/test_lesson_loop.py)). The policy was proven by mutation, the Phase 1 way: each rule, the
lift, the activate path, the instantiate gate and the fail-closed default were
removed in turn and a test failed each time ([`tests/test_revision_policy.py`](../tests/test_revision_policy.py)).

**Beside this phase, not inside it: decomposition bounds enforced at create —
built.** `metadata.parent` makes an item a child; `metadata.repairs` makes it a
repair. A parent holds at most seven children — six work units and the verify
unit that closes them (`AGENTCO_MAX_CHILDREN` raises it; the contract's escape
hatch, explicit) — and a tree goes at most three deep (`AGENTCO_MAX_DEPTH`),
which is 343 leaves. A child is written into its parent's `blocked_by` in the
same lock that files it, so the parent cannot close early. A child of a
missing or closed parent is refused. A repair goes beside the unit it repairs
— under the same parent or none, never beneath it — consumes no review budget
and blocks nobody, because the red original it repairs already does. The
contract states the bound ([`asop.md`](asop.md) § Decomposition bounds) and
readers keep taking it for a cap on total work rather than the human review
bound it is — recursion is how the bound is honoured. Refusals are HTTP 422
`decomposition_bound` and write nothing (`work.enforce_decomposition`,
[`tests/test_decomposition.py`](../tests/test_decomposition.py)).

---

## Phase 5 — Conformance

The suite is what makes "two write paths" a maintenance cost rather than a
divergence risk.

- **One semantic core, three transports** — built ([`agentco/conformance.py`](../agentco/conformance.py)).
  A scenario is a script of steps with no transport in it. It runs once with
  every step through the in-process core, then once per transport with every
  step the transport carries performed through it; the world is photographed
  after each run — items, procedure versions, the event feed, identifiers
  replaced by labels — and the photographs and every step's outcome (success,
  or a refusal with the same code) must match. Four transports: HTTP, MCP in
  local mode, MCP in remote mode (the proxy has its own field mapping), and the
  outbox. Ten scenarios cover scope, work, both gate kinds, adjudication,
  procedures under the policy, the lessons pass, decomposition and verifier
  binding — with the wrong inputs sent on purpose: unknown ids, a non-terminal
  status, a version below one. Every push verb and every MCP tool is exercised
  by at least one. Any difference is named by scenario, step and transport.
  Every variable the plane reads to find a store or a registry is unset for the
  run, so the suite can only ever touch its own temporary stores. It found six
  drifts on its first two runs and all are fixed: MCP rendered
  `revision_policy:protected` as `revision_policy`; an outbox receipt for
  `sop_revise` did not say which version it drafted; MCP in remote mode
  collapsed every registry refusal into `invalid_request`; an unknown item id,
  a non-terminal status and a version below one each drew a different answer
  from each surface. The rules now live once — `agentco/refusals.py` for the
  mapping, `work.parse_terminal_status`, `work.unknown_item`, and
  `SopLibrary.activate` for the inputs — and every surface calls them.
- **Per-level conformance tests** a harness owner can run themselves — built:
  `agentco conform --level L1|L2|L3` runs the scenarios for the transports that
  level relies on against fresh temporary stores and exits non-zero listing
  what is missing. The test of the test is in
  [`tests/test_conformance.py`](../tests/test_conformance.py): break a transport
  and the suite names it.
- **Published byte budget** alongside the fourteen-tool count — held by `conform
  --level L2` as well as by the test suite: fourteen tools, 14,000 schema bytes
  (ADR 0004 option C),
  measured the same way in both places.

---

## Risks

**The two-path divergence.** Outbox and MCP will drift, because they always do.
Phase 5 is the mitigation and it is deliberately not last-if-there-is-time.

**Status explosion in the queue.** `awaiting_verify` and `verify_failed`
interact with derived blockedness, leases, fencing and the reaper — four
mechanisms the twelve-process proof already covers less of than it did when
written. Phase 1 should extend that proof, not just add tests beside it.

**L1 may not convert.** The ladder assumes the config line is the obstacle. If
publishers arrive at L1 and never reach L2, the outbox is a terminus and the
premise was wrong. That is the ADR's first revisit condition and it needs the
metric published from the day L1 ships, not retrofitted once the question comes
up.

**Attestation is a trust floor, not a proof.** A sloppy executor can report exit
0 on a check it never ran. Every document that describes attestation must say
so; the moment one of them implies otherwise, the contract is overselling.

---

## Not in scope

Rollback and compensation (ASOP v2 excludes it explicitly), and dispute
arbitration beyond escalation. Writing to a system of record has exactly one
opt-in, notice-only exception — [`docs/writeback.md`](writeback.md) — off
until configured, and even configured it can only tell a record its gate is
waiting, never change a state or close a ticket. Outside that one path,
writing to a system of record stays off the table, because the whole value
proposition is that adopting AgentCo cannot damage the system you already
trust.
