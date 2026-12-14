# 0018 — The ritual view: what a person needs for a standup, and how an umbrella concatenates it

**Date:** 2026-12-14 · **Status:** PROPOSED; steps 1 and 2 BUILT (§5) · **Supersedes:** nothing;
extends [`0010`](0010-views-one-lens-per-hub.md) (views) and [`0017`](0017-umbrella-hubs.md) (umbrella hubs)

> A decision with no revisit condition is doctrine. Every record here carries one.

## Context

A person who works for several organizations runs a recurring review of their day: what finished since
the last one, what is still open, and what is waiting on a choice only they can make. They run it from
their own (personal) hub, which is an umbrella over one member hub per organization (0017). `GET /views/me`
(0010) cannot serve that review, on purpose: it is open-only and takes no parameters, so it cannot say what
was *done since* a time, and it carries no notion of an item that needs a decision.

The constraint is isolation. A member hub must never learn what another member holds, and the person must
not receive raw bodies (briefs, chat text, tickets), only enough to decide.

## Decision

### 1. A sibling view, `GET /views/ritual?since=<ISO 8601>`

A new route; `/views/me` is **not** widened and still refuses every parameter (0010 §1). Like `/views/me`
the viewer is the signature, never a query value. The only accepted query key is `since`, it is required,
and it must be ISO 8601 (a naive value is read as UTC). Anything else is a 400
(`ritual_since_invalid`, `view_takes_no_parameter`).

The body, for the signer only:

| Field | Content |
|---|---|
| `open` | `{askedOfMe, mine}` exactly as `/views/me` returns them |
| `needsDecision` | open items marked as decisions: the row, plus `summary` and `options` |
| `done` | items that reached a terminal state at or after `since`: `{id, ref, title, status, closedAt}`; `status` is `done` or `failed` (counted as declined) |
| `counts` | `open`, `askedOfMe`, `mine`, `needsDecision`, `done`, `declined` (true totals, even when a list is capped) |

**The decision convention.** An item is a decision when `metadata.kind == "decision"` or `metadata.tags`
contains `decision` or `needs-decision`. The fields the view reads from its metadata, and nothing else:

```
metadata.summary = "one short paragraph"
metadata.options = [{"label": "...", "pros": ["..."], "cons": ["..."]}]
```

`pros` and `cons` may be a list or a single string. Absent or malformed fields yield an empty summary or
no options, never an error. An item with no `summary`/`options` still appears under `needsDecision`, so
the person knows a choice is owed even before anyone has written it up.

**No bodies.** Every string is flattened to one line and capped: title 200, summary 500, option label 80,
each pro or con 200; at most 5 options, 5 points per list, 200 `done` rows (newest first). The result, the
attestation, every other metadata key and the item body are never read into the response.

**`closedAt` is `updated_at`.** A terminal item is not written again, so its last update is its close.
There is no dedicated close timestamp; if one is added, this view should switch to it. Revisit then.

### 2. The umbrella read: `GET /views/umbrella/ritual?since=` and `agentco umbrella ritual`

The same fan-out as `/views/umbrella` (0017 §2), pointed at each member's `/views/ritual`: parallel, one
credential per member, the viewer label passed through, per-member `ok` / `unreachable` / `refused`, a
member failure never failing the read, nothing stored. The same fail-closed rules apply (declared members,
declared viewers only).

**Isolation, concretely.**

- Each member request is built from that member's own entry and the window alone. No member's material
  is an input to another member's request, so member hubs cannot see each other through the umbrella.
- Every member answer is **rebuilt from a whitelist** (`views.scrub_ritual`) before it is kept. A member
  that is older, newer or hostile cannot push a body, a result or an extra key through the umbrella.
- The umbrella sees more than members see of each other, by design: it holds each member's credential
  and returns the union to a declared viewer. That is 0017's trust model, unchanged.

`agentco umbrella ritual [--since ISO | --since-hours N] [--json | --markdown]` renders ONE markdown
summary grouped by member: *Needs your decision* (summary, options, pros and cons), *Done since*, *Open*,
*Counts*. Unreachable or refusing members appear as such. The default window is 24 hours; the hub keeps no
"last ritual" marker (that would be state at rest), so the caller passes the window. Member text cannot
open a heading or a list item: the renderer prints only whitelisted fields, flattened to one line.

### 3. What this does not do

- It does not send a choice back to a member. Carrying a decision down to a member hub as work is a
  separate, write-side channel and gets its own record.
- It does not read calendars, briefs or chat. A member that wants them in the ritual turns them into
  decision items or titles on its own hub; the umbrella never reaches past the hub's own queue.
- It does not store a ritual. Like 0017 §2, the umbrella renders and drops.

## Revisit when

- A close timestamp exists on work items (replace `updated_at` as `closedAt`).
- A member needs to publish richer ritual material than titles and decision fields; that is a push
  channel (0007), not a wider pull.
- A hub nests umbrellas more than one hop deep (0017 reads one hop).

## Consequences

Two routes, two verbs (`view_ritual`, `view_umbrella_ritual`), one CLI action and one metadata convention;
no new store, no change to `/views/me`. The cost is one more projection to keep bounded, which
`tests/test_ritual_view.py` and `tests/test_umbrella_ritual.py` pin (caps, whitelist, isolation).

## Status

Steps built: the member view and the umbrella read with its CLI. Not built: a UI, the decisions-down
channel, and a stored "last ritual" marker (deliberately).
