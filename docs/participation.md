# Connecting a harness

This is the practical version of [the participation ladder](decisions/0002-participation-ladder.md):
what to actually run, at whichever level you're willing to pay for. Nobody has to
adopt all four at once, and the levels compose — an org can have some harnesses
reading a spliced block, some publishing through a file, and some fully wired to
MCP, all against the same registry.

## Decide your level

| Level | What it gets you | What it costs |
|---|---|---|
| **L0 observer** | Reads live scope claims and the how-to-publish instructions, spliced into a file the harness already reads. | Zero — someone else runs the splice. You do nothing. |
| **L1 publisher** | Can claim a scope, release one, record a snapshot, and attest a gate (as the named verifier or a declaring `verify` node) — write, not just read. Reporting work through this path succeeds only when the same signed identity already holds the lease — see the L1 section below. | Zero on the agent side. Append a line to a file; someone schedules a drainer. |
| **L2 worker** | The full ten-tool surface: pull queued work, report outcomes, read the change feed, read SOPs. | One line in `.mcp.json`, or a signed HTTP client. |
| **L3 verifier** | Intended to answer judged/human gates that an executor cannot grade itself. | Deliberate setup — and read the caveat in that section before you build anything around it. |

Whichever level you pick, `agentco conform --level L1|L2|L3` proves the transports it
relies on behave as the core does, against fresh temporary stores, and exits non-zero
naming anything that differs — run it after an upgrade, before you trust the new build.

L0 is read-only by design: a harness at that level can see what other agents
claimed, but has no way to say anything back. If that's a problem the moment
you read it, that's the ladder doing its job — it's telling you which level you
actually need. Most harnesses that "just want to see conflicts before they
happen" are looking for L1, not L0.

## L0 — zero effort

Nothing to configure. Somebody who already runs AgentCo against your repo
points `agentco inject` at your `CLAUDE.md` or `AGENTS.md`:

```bash
python3 -m agentco inject CLAUDE.md AGENTS.md --repo acme/web-platform --write
```

That splices a marker-delimited block into the file — live scope claims for
the repo, plus the outbox format so an agent can start publishing without
reading anything else. Every session your harness starts, it reads that file
as it always has, and the block is just there.

The splice is careful about what "just there" means, because it's editing a
file it does not own:

- It reads and writes **bytes**, not decoded text, and detects the file's own
  line-ending convention before rendering — a CRLF-authored file stays CRLF.
  Decoding it first and writing it back would silently re-encode the entire
  file the first time anyone ran the splice, not just the managed block.
- It never touches a byte outside the `<!-- agentco:context:begin -->` /
  `<!-- agentco:context:end -->` markers.
- It never creates a file that doesn't already exist.
- It's dry-run by default — `agentco inject` without `--write` prints the diff
  and changes nothing. The scheduled job that keeps the block current passes
  `--write`; a human checking what it would do doesn't.

There's no per-agent action here at all. If your harness is pointed at a repo
where someone runs this on a schedule, you're already at L0.

## L1 — still zero config for the agent

L1 is a file: append one JSON object per line to `.agentco/outbox.jsonl` in
the repo you're working in. Nothing to install, no credential to hold on the
agent side — a local drainer, run by someone with the registry credential,
picks the line up, signs it, and delivers it.

The line has five fields — `line_id`, `at`, `verb`, `payload`, and an optional
`agent_label` — and only twelve verbs are accepted: `claim_scope`,
`release_scope`, `snapshot`, `work_report`, `attest`, `adjudicate`, `sop_revise`,
`sop_activate`, `memory_create`, `memory_revise` (the memory verbs are experimental, off unless the hub has memory on), `work_answer`, `work_revise`. `work_create` is
deliberately not in that set: pushing a scope claim or a report is a statement
about work you're already doing, and filing work into somebody else's queue is
a different act — it has a consequence for a person who didn't ask for it, and
the cheapest write path on the plane only ever carries the cheap acts.

`work_report` is narrower than the other four, and it matters enough to say
plainly here: the drainer signs every pushed line with one machine identity
(`AGENTCO_ACTOR`), and a report is refused unless that identity is the lease
holder — "no lease, no report" ([`agentco/work.py`](../agentco/work.py)). The
outbox carries no `work_pull` verb, so a harness that never leaves L1 has no
way to acquire that lease through this path. In practice: L1 alone can claim
scope, snapshot, and attest a gate it was routed to answer; it cannot
successfully report work done, because reporting is downstream of taking the
work, and taking work is an L2 act. The combination works fine when a harness
pulls the item over L2 (MCP or HTTP) under the same machine identity the
drainer signs with, then reports through the outbox — the lease and the
report line up because it's the same signed actor either way.

The full spec — receipts, quarantine, idempotency, deployment as a launchd job
or a systemd timer — is [`docs/outbox.md`](outbox.md). Two worked examples
below, in both shapes: the format is the contract, the helper is a
convenience.

**Python**, via the stdlib-only helper:

```python
from agentco.outbox import Outbox

Outbox(".agentco").push(
    "claim_scope",
    {"repo": "acme/web-platform", "prefixes": ["src/payments/"], "intent": "refactor"},
    agent_label="cursor",
)
```

**A harness with no Python at all** appends the same shape itself:

```bash
cat >> .agentco/outbox.jsonl <<'EOF'
{"line_id":"ob_9f1c2a7e4b3d5601","at":"2026-09-01T18:04:11Z","verb":"claim_scope","payload":{"repo":"acme/web-platform","prefixes":["src/payments/"],"intent":"refactor"},"agent_label":"my-harness"}
EOF
```

Never set `actor` in the payload — the outbox is local IPC, not a trust
boundary, and a line that tries to name its own author is refused. What you
claimed about your identity travels as `agent_label` instead, and is rendered
wherever it surfaces as explicitly unverified. A malformed line is quarantined
with a reason, not dropped — it won't be retried, because it's broken in a way
another attempt at the same bytes can't fix.

## L2 — one config line

MCP, if your harness speaks it. Add one entry to `.mcp.json`:

```json
{
  "mcpServers": {
    "agentco": {
      "command": "python3",
      "args": ["-m", "agentco", "serve-mcp"],
      "env": {
        "AGENTCO_ACTOR": "your-name",
        "AGENTCO_REGISTRY_DB": "/path/to/registry.sqlite3",
        "AGENTCO_WORK_STORE": "/path/to/work.jsonl",
        "AGENTCO_SOP_STORE": "/path/to/sops.jsonl"
      }
    }
  }
}
```

That's local-files mode — right when your harness and the registry share a
disk. Point it at a shared registry over HTTP instead by setting
`AGENTCO_REGISTRY_URL` and `AGENTCO_SECRET` in the same `env` block; when
`AGENTCO_REGISTRY_URL` is set, the local store paths are never opened at all,
so `AGENTCO_WORK_STORE` / `AGENTCO_SOP_STORE` stop mattering. `AGENTCO_ACTOR`
still names who you are — over HTTP it's what gets authenticated.

Fourteen tools are registered — the full budget (a count and a 14,000-byte schema budget, both pinned by `tests/test_mcp_server.py`):

| Tool | When you'd call it |
|---|---|
| `whoami` | First call, always — confirms your identity and store config actually landed. |
| `claim_scope` | Before touching a directory: "I'm working here, with this intent." Advisory, never blocking. |
| `release_scope` | When you're done with a lease you hold. |
| `snapshot` | "I built against this version of that" — records a pointer and a cheap version token, never the document body. |
| `events` | Catch up on the change feed since your last cursor. |
| `work_pull` | Claim the next ready item you're capable of running, with a fenced lease. |
| `work_report` | Report a terminal outcome (`done`/`failed`), fenced against the lease attempt you were issued. |
| `work_create` | File a new item onto the queue. |
| `sop_get` | Read one version of a procedure, or the active one. |
| `sop_revise` | Write the next version as a draft — `changes` holds the fields; unset ones carry forward. This is how a lesson travels. The revision policy applies to you as an agent (`docs/asop.md` § 3). |
| `sop_activate` | Make one version the one every reader gets. Policed like a revision. |
| `adjudicate` | Tag an executed item's divergence `good` or `bad` with evidence; you may not be its executor. Immutable once written. |
| `sop_run` | File a run of a procedure's active (or named) version: one bead per step, every input supplied and every role bound to an agent. |
| `attest` | Answer a gate on an item parked `awaiting_verify`, or re-run a failed one — see L3 below. Takes an optional `adjudication` (`{verdict: good\|bad, evidence}`) so the verifier can tag the divergence they saw in the same call; the adjudicator is never the executor, enforced. Over HTTP the tag also has its own endpoint, `POST /work/{id}/adjudicate`. |

Identity is where the two encodings diverge, and it matters for how much you
trust what you're reading back. Over **stdio** there's no request to sign, so
the actor is whatever `AGENTCO_ACTOR` says at process start — exactly as
trustworthy as the process that launched it, no more. Over **HTTP** the actor
comes from an HMAC signature computed from a shared secret, never from
anything in the request body; a payload that tries to claim an identity is
ignored in favor of the signature.

For a harness that speaks no MCP at all, the same primitives are on the HTTP
surface, reachable through `agentco/publish.py` — standard-library only, and
meant to be copied next to whatever you already run rather than installed.
Writing the client in another language? [`connector-guide.md`](connector-guide.md)
is the wire contract as observed live: signing, casing, every response shape and
refusal a work-queue seam meets, and the fence in action.

Your `AGENTCO_SECRET` comes from the registry's operator, through the
procedure below. Do not mint one yourself: `keygen` on your machine produces a
key the registry has never seen. If `whoami` reports `auth.status` other than
`ok`, its `auth.access` field lists the steps to get access.

### Adding a person, and the tools they run

The whole procedure, once. It is four steps and the fourth is the one people
skip.

**1. Mint a key for the person.** They are an identity in their own right even
if they never call the registry directly, because they are who the tools answer
to and who gets offboarded.

```bash
python3 -m agentco keygen alice --label laptop
```

**2. Mint one for each tool they run — one per tool, never a shared key, and
name the owner as you mint it.**

```bash
python3 -m agentco keygen alice-codex-01  --owner alice --label codex
python3 -m agentco keygen alice-claude-01 --owner alice --label claude-code
```

`--owner` is the whole of step 3 done at mint time. State it here rather than
remembering to add it later: a registry checked on 2026-09-23 held five
identities and not one declared an owner, because until that day `keygen` could
not write one and every operator followed the path the tool offered.

One key per tool is what makes "which of my agents did this" answerable at all.
A shared key answers "somebody on Alice's machine", which is not a thing you can
go and look at. Name them so a human reading a refusal knows what to open:
`<person>-<tool>-<instance>`.

**3. Merge them into the key table.** Each command above prints its own entry
in this shape, so merging is a paste rather than an edit:

```json
{
  "alice":           { "secret": "…", "label": "laptop" },
  "alice-codex-01":  { "secret": "…", "owner": "alice", "label": "codex" },
  "alice-claude-01": { "secret": "…", "owner": "alice", "label": "claude-code" }
}
```

**Check the file before you install it.**

```bash
python3 -m agentco keycheck /path/to/keys.json     # exits non-zero if anything drops
```

An entry the parser does not recognise — a typo in `secret`, a value that is
not a string or an object — is **skipped, not refused**. That is the right
trade for a file re-read on every request, since raising would turn one typo
made live into a whole-registry outage instead of one actor. But it means a
table can load as fewer identities than it contains, with nothing anywhere
saying so, and the symptom is somebody's agent getting 401s. `keycheck` prints
what will actually load, and what will not. It never prints a secret.

`keygen` prints and deliberately writes nothing — a tool that writes secrets to a
path it guessed is how a secret reaches a git repository. Merging is the
operator's act, into the file `$AGENTCO_REGISTRY_KEYS` names, mode `600`.

Send each secret to its holder over a channel you would send a password down.
The person's own secret goes to the person; a tool's secret goes into that
tool's configuration and nowhere else.

**4. Tell each tool who it is.** Three variables, and the harness is connected:

```bash
AGENTCO_REGISTRY_URL=https://registry.example.com
AGENTCO_ACTOR=alice-codex-01
AGENTCO_SECRET=<that tool's secret>
```

Then `agentco sync` pulls the active procedures, and the tool is an L2 worker.

For an MCP harness, those three go in the `env` block of its `.mcp.json` entry,
with the secret referenced as `"${AGENTCO_SECRET}"` rather than pasted, so the
value lives in the environment and never in a file a repository can pick up.
The MCP server reads its environment once, at start, so after setting or
changing the secret **restart the harness**: reconnecting the MCP server from
inside a running session does not pick up a new value.

**Check it took, rather than assuming.** A new actor that cannot authenticate
looks identical to one nobody added:

```bash
AGENTCO_ACTOR=alice-codex-01 AGENTCO_SECRET=… agentco sync
```

Anything other than a clean exit means the table and the tool disagree, and the
refusal says which. From an MCP harness, `whoami` makes the same check: it signs
one read and reports `auth.status`.

When it fails, compare fingerprints before anyone generates anything.
`agentco keycheck` on the key file prints a `fingerprint` per actor; the
harness's `whoami` reports `auth.secretFingerprint`. Different means the tool was
given, or minted, the wrong secret. Equal means the table has not loaded it yet:
the file is re-read on every request, but a Kubernetes Secret mounted as a file
takes a minute or two to reach the pod.

#### Removing them again

One command, because the unit is the person:

```bash
agentco revoke alice --owner            # dry run: lists what would go
agentco revoke alice --owner --apply
```

That removes Alice and every tool answering to her. It takes effect on the NEXT
REQUEST — no restart, no cache to wait out. Revoking a single tool (they
replaced a laptop, an instance is retired) is the same command without `--owner`.

#### What goes wrong, and how it reads

**A tool's key is shared between two tools.** Both work, and every question that
starts "which one" is unanswerable forever afterwards. This is the mistake worth
preventing rather than detecting.

**The tool is added without an `owner`.** Everything functions — it signs, it
pulls, it reports — and two things quietly do not: offboarding Alice leaves it
running, and it can verify work another of Alice's tools executed, because the
gate compares parties and an unowned actor is its own party.

**The person is never given a key of their own.** Also works, also fine, until
someone needs to answer a human gate: a gate names a person, and a person with no
identity cannot answer one.

### Saying who runs what

The key table takes two shapes, and both are valid forever. A bare string is
what it always was:

```json
{ "alice": "a-secret" }
```

An object says the things a string cannot — who answers for this actor, and
which tool it is:

```json
{
  "alice":           { "secret": "…", "label": "laptop" },
  "alice-codex-01":  { "secret": "…", "owner": "alice", "label": "codex" },
  "alice-claude-01": { "secret": "…", "owner": "alice", "label": "claude-code" }
}
```

Worth stating because it costs one field and buys two properties that are hard
to add later:

**Offboarding is one act.** `agentco revoke alice --owner` removes Alice and
every tool answering to her. Without `owner`, one leaver is a hunt for however
many keys they happened to run, and the one you miss still works.

**A judged gate compares parties; a declared human answering a human gate
compares actors.** A judged gate rests on the verifier not being the executor.
Compare ACTORS and one person's two agents can be both — the letter satisfied
while an agent grades its owner's homework. At two or three agents per person
that is the ordinary case rather than a corner one, so the check asks who
answers for an actor instead.

A human gate asks a different question. It buys one named person's judgement on
the work, and the person it names is usually the one who runs the tool that did
the work — so folding to the party there refuses the human-in-the-loop case the
gate exists for. A person may sign off their own agent's step; nobody, person or
not, signs off their own. The relaxation is for actors named in `AGENTCO_HUMANS`
only, because a registry that declares nobody human must keep the party
comparison it already had rather than start granting what it used to refuse.

`owner` is a name, not necessarily another entry: the person accountable for an
agent may hold no key themselves, and requiring one would be this file inventing
an access grant to keep its own bookkeeping tidy. Ownership is one level — a
person owns the tools they run, and a tool owns nothing — because a chain makes
"who do I revoke" a graph walk and "is this the same party" a transitive question
the gate would have to answer on every request.

An entry that states nothing is read as unknown rather than guessed, so a
deployment that adopts none of this behaves exactly as it did before.


```python
from agentco.publish import Registry

reg = Registry("your-name", SECRET, "http://registry.example.com:8787")

lease = reg.claim_scope("acme/web-platform", ["src/payments/"], "refactor")
for c in lease["conflicts"]:
    print(f"{c['withHolder']} is already in there, intent={c['theirIntent']}")

pulled = reg.work_pull()
if pulled["state"] == "leased":
    item = pulled["item"]
    reg.work_report(item["id"], pulled["attempt"], "done", result="…")
```

## L3 — deliberate setup, and where it stops

Read this before building on it. What is shipped is smaller than the ladder
implies, and the boundary moved while this guide was being written.

**Declaring the capability.** `AGENTCO_CAPABILITIES=verify` in a node's
`.mcp.json` `env`, or a `capabilities` argument to `work_pull` and `attest` over
HTTP. Two things then hold, both enforced under the same lock as the lease CAS:
a work item carrying `requires: ["verify"]` can only be claimed by a node that
declares it, and a **judged** gate refuses a verdict from a node that does not.

Be precise about what the second buys, because it depends on one more line of
configuration. Capabilities are asserted by the caller, so on its own `verify`
is routing hygiene rather than authority — it stops a node answering gates it
was never configured for, and a node determined to answer one need only declare
the string. **Declaring the verifiers turns it into a rail**: with
`AGENTCO_VERIFIERS=dana,reviewer-box` set on the registry (or on the node, in
local MCP mode), `verify` counts only for those actors — on every claim of a
routed vehicle and on every verdict, on every transport, because the binding
lives in the queue. An undeclared node that declares the word is refused
`unauthenticated` (403) on the verdict, and told by name on a claim that the
operator bound the capability to somebody else. **The verdict side fails
closed** (ASOP §5.3, §9): with nothing declared, no route may answer a judged
or human gate — only a declared human (`ASOP_HUMANS`) may — and the gate waits
for a person or its park clock. Claiming a routed vehicle stays self-asserted
while undeclared, and `agentco verifiers` reports which posture you are running. The authority rule for a judged gate that
holds either way is the separation: the submitter may not be the actor that
reported the work done, and that is derived from the signature, so it cannot be
self-asserted. That claim rests on a report
being derived the same way: `work_report` (MCP) and its HTTP equivalent refuse a
report from anyone but the lease holder, so "the actor that reported the work
done" names one real party rather than whoever's body claimed to be it.

**Reaching a verifier at all.** A judged or human gate parks its item as
`awaiting_verify`, and `work_pull` deliberately never returns items in that
status — so nothing about the parked item is claimable. `agentco.verifiers`
closes that with a **vehicle**: a routing pass gives every parked judged gate an
ordinary work item carrying `requires: ["verify"]`, which a declaring node then
finds through the queue it already polls, and gives a parked human gate one
assigned to whoever the gate names in its `verifier` field. A gate must name
someone there to be `human` at all — `validate_gate` refuses a `human` gate
declared without one, and refuses a `deterministic` gate that names one, since
its executor is its own attester. The verdict still travels through `attest`
against the original item; the vehicle is how the work is found, never where
the outcome lives.

Routing is a pass rather than a consequence of reporting, so **something has to
run it** — the same way the outbox needs a drainer. A vehicle nobody routed is a
gate nobody can see.

**The park clock is enforced.** Every gate carries `max_park_seconds` and an
`on_timeout` default, and `agentco verifiers --sweep` resolves every gate whose
clock has run out, by that default — `pass`/`fail` close the item and record
that the answer was a default, never a verdict; `escalate` hands it to the
named party and keeps it parked. Nothing runs the sweep on its own, the same
way the outbox needs a scheduled drainer — an org that never schedules
`agentco verifiers --sweep` gets the old behaviour, a gate that waits forever.
`agentco pulse --apply` runs that sweep — and the lease reaper and quarantine —
on whatever schedule you give it, so "nobody ran the sweep" stops being a way
for a gate to wait forever ([`pulse.md`](pulse.md)).

**The change feed carries `WorkParked` and `GateEscalated`.** A routing pass
(`agentco verifiers --route`) emits one the first time it notices a parked
gate, so a tier reading `events()` can see one without polling the queue for
it — that is the substrate a human-gate notification needed, and it exists now.

**What is still absent, and matters most for a human gate.** A human gate gets
a vehicle assigned to the named person, and by default nothing *pushes* it to
them — reading the feed, or polling for `requires: verify`, still means going
looking. [`docs/writeback.md`](writeback.md) closes one instance of that: when
the parked item was mirrored from an external record, a configured write-back
pass posts a notice back to that record, which is where its owner is actually
looking. It is opt-in, off by default, and only for work with a known origin —
an item filed locally has nowhere to be pushed to and stays a queue entry
somebody has to go and look for. `agentco digest` surfaces a gate stuck past
quarantine on a periodic cadence, as the honest floor under both.

None of that makes gates useless when nothing above is configured. A
`deterministic` gate — the completing process re-runs its own check and
reports an `attestation` in the same `work_report` call — works exactly as
documented, on all three transports, with none of this running.

## Verify it worked

In order, cheapest check first:

1. **`whoami`** — call it before anything else. Read the `mode` field first: a
   harness that believes it's on a shared registry while actually writing to a
   local file just sees a queue that's always empty, and nothing about that
   looks like an error. `whoami` is the one call that tells you which of the
   two you're actually in. In remote mode, read `auth.status` next: `ok`
   means the registry accepted a signed request; `rejected` means it did not
   know this actor and secret pair, and `auth.access` says how to get access;
   `unreachable` means nothing answered at `AGENTCO_REGISTRY_URL`.
2. **`events()`** — with no `since`, this starts from the beginning of the
   feed. If your actor's own scope claims and snapshots show up, you're
   writing to the store you think you are.
3. **`agentco drain --dry-run`** — for L1, this lists what's pending in
   `.agentco/outbox.jsonl` without sending anything or touching a file. Point
   it at the right `.agentco` directory before running it for real.
4. **`.agentco/receipts.jsonl`** — after a real drain, every settled line gets
   a receipt here: `published`, `refused` (with the registry's own
   remediation), `retryable` (the transport didn't answer; the line is still
   queued), or `quarantined`. A line that never gets a receipt is the "I
   pushed and nothing happened" failure the receipts exist to prevent — if
   you see that, the drainer isn't running, not that the push failed.

## What it will not do to you

**Advisory, never blocking.** Scope claims are information for two people, not
a lock. AgentCo never stops you from editing a file, running a command, or
completing work — a conflict is something you learn about, in the same round
trip as the claim that created it.

**It never becomes your system of record.** It holds scope claims, pointers,
a work queue, and versioned procedures — nothing that competes with a fact
Jira, Azure DevOps, or Linear already owns. There is exactly one path that
reaches back the other way, and it is named rather than buried: an **opt-in
write-back** ([`docs/writeback.md`](writeback.md)) that can tell the record a
piece of work came from that its human gate is waiting. It is off until
configured, it carries a notice and nothing that could change a state or close
a ticket, and the built-in path POSTs to a URL you control — so the code that
actually touches Jira or Azure DevOps is yours, holding your credential.
Absent that configuration the sentence above holds without qualification,
which is the only way a promise like it is worth making.

**If it disappears, every tool falls back to exactly what it does today.**
Nothing here is in the critical path of getting work done — a harness that
never configures any of this works exactly as it did before this existed, and
a harness that does configure it loses nothing but visibility if the registry
goes down.
