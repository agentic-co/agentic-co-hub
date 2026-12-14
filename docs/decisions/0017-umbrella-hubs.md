# 0017 — Umbrella hubs: any hub may centralize other hubs, and shows them as a live lens

**Date:** 2026-12-14 · **Status:** PROPOSED; step 1 BUILT (the one-hop live read, §6) · **Supersedes:** nothing;
generalizes the topology tables of [`0008`](0008-control-loop-personal-and-company-hubs.md) and
[`0010`](0010-views-one-lens-per-hub.md), and builds on
[`0005`](0005-federated-hub-topology.md) and [`0007`](0007-hub-network-graph-and-channels.md)

> A decision with no revisit condition is doctrine. Every record here carries one.

> **Extended by [`0018`](0018-ritual-view.md):** the umbrella also reads each member's `GET /views/ritual` (`GET /views/umbrella/ritual`, `agentco umbrella ritual`).

## Context

The earlier records describe three kinds of hub: a person's, a team's and a company's. 0008 says the
personal hub "holds no company content"; 0010 §4 has one table row per level. Real deployments do not
stop at those three, and the roles are not intrinsic to the hub:

- a **person's hub** that centralizes their own items plus each client hub they work for;
- a **product or business-unit hub** that centralizes several team hubs;
- an **organization or department hub** that centralizes several business-unit hubs.

Nothing in the hub differs between these. What differs is a *relationship*: one hub centralizes others.
Modelling that as three hub kinds would mean three readers, three rule sets and a fourth when someone
adds a "region" level. So this record names the relationship once.

**Terms.** A hub that centralizes other hubs takes the **umbrella** role. A hub it centralizes is a
**member hub**. The link between them is a **membership**. In plain language, the umbrella is the
parent and the member is the child. The role is a property of the link, not of the hub: one hub is an
umbrella toward its members and may also be a member of a higher umbrella.

## Decision

### 1. One generic, recursive role

Any hub may be an umbrella. An umbrella may itself be a member of another umbrella, to any depth the
operators choose. The personal/company split of 0008 and the person/team/company table of 0010 §4 become
**deployments of this role**:

| Deployment | Umbrella | Members |
|---|---|---|
| A person with clients | the person's hub | each client hub they work for |
| A business unit | the business-unit hub | its team hubs |
| An organization | the organization hub | its business-unit hubs |

**What this changes.** 0010 §4's rows are examples of the role rather than the closed list of levels. The
"level above" in 0010 §2 and the "company" in 0008 §1 are read as "an umbrella this hub is a member of".

**What it leaves untouched.**

- 0005: the push-only digest, one upstream per child, a child being one named actor at the parent,
  free disconnect. A membership is a different link from the digest upstream and does not replace it.
- 0007: any number of connections, the four channels (work, answers, memory, notices), per-owner
  clearance that only narrows. Membership adds no channel and widens no clearance.
- 0008: partitions, the switchboard, the personal hub holding no company content *at rest*. This
  record keeps that sentence true (§2).
- 0010: `GET /views/me` is unchanged and is exactly what an umbrella reads from a member.

### 2. The content rule: an umbrella shows member content as a live lens, and stores none

An umbrella reads each member's `GET /views/me`, **signed with a credential the member issued to the
umbrella**, renders it with its source label and its age, and drops it. This is 0010 §3's drill-in, applied
to any umbrella instead of only to the personal hub.

- **No content at rest on the umbrella.** Nothing from a member is written to a file, a table, a cache or
  a log. Keeping 0008 §1 and 0010 §2-3 intact depends on this, so the implementation has a test that
  searches everything it could have written.
- **The member decides what the umbrella sees.** The credential is the member's, scoped to the viewer
  actor it names, and `GET /views/me` is the signer's own lens. The umbrella gets what that actor could see
  at the member, which is the narrowest honest answer, and no parameter widens it (0010 §1).
- **Every row carries its source and age.** Each member entry names the member's label and hub id, when it
  was fetched, and its age. A member that cannot be read is shown as `unreachable` or `refused`, never as an
  empty list and never from a cached body.
- **Pushed notices are the stored path.** Where an umbrella needs member content to persist (a digest, a
  promoted item, an answer), it comes through the declared channel of 0005/0007, already filtered by the
  member's clearance. That is publication, a different act from this read, and it is a later step (§6).
- **One member credential serves every viewer, and each read names who asked.** A member issues one
  credential to the umbrella, not one per viewer, so every listed viewer sees the same picture from that
  member. Each forwarded read carries `X-AgentCo-Agent-Label: umbrella/<viewer>`, which the member records
  beside the signing actor in its call log, so the member can see which viewer a read was for. The label is
  self-reported, like every agent label: the member trusts it exactly as far as it trusts the umbrella that
  holds its credential. Per-viewer credentials, or a signed on-behalf-of claim, are the stricter forms, and
  they wait until a deployment has viewers with different rights at the same member.

### 3. Membership is declared on both ends, and fails closed

- **The member** declares it by issuing a credential to the umbrella. Issuing it is the consent.
  Revoking it ends the membership on that side at the next request, with no coordination.
- **The umbrella** declares it by listing the member (label, URL, the actor to sign as, and the secret by
  reference to a file with mode 0600, holding the bare secret or the credential JSON `hubctl add-actor` prints) in a members file named by `AGENTCO_UMBRELLA_MEMBERS`. The same file
  lists the **viewers**: the only actors who may read the umbrella's picture. The operator is not implicitly
  one, because an umbrella view fans out with credentials the operator may not be meant to use.
- **Neither end alone creates a flow.** No declaration at the umbrella: the route answers 404 and nothing
  is read. A member that never issued the credential: it answers 401 and the row says `refused`. An unsafe
  file (readable by others, inline secret, duplicate label) refuses the whole read with a named reason,
  because serving half a declaration is worse than serving none.
- **Disconnect is free** (0005): delete the entry, or revoke the credential. Neither side holds state about the
  other.

### 4. One hop, no recursion in step 1

The fan-out calls each member's `GET /views/me`, which is a lens over that hub's own queue and fans out to
nobody. So the read is **one hop** by construction, and an umbrella of umbrellas shows the middle umbrella's
own items, not its members'.

Why not recurse: (a) a cycle (two hubs listing each other) would loop without a visited set and a depth
bound, and a visited set needs hub ids to travel in requests, which is a wire change; (b) latency and failure
multiply with depth, and a parallel read that is bounded at one timeout becomes bounded at the depth times the
timeout; (c) each hop would sign with a credential issued to the previous hop, so the top viewer would
transitively see what the middle viewer sees, and nobody consented to that composition.

What would change this: a real deployment where a viewer needs the whole tree in one call, a decided hop
limit, a visited set carried as a signed header, and consent expressed per hop (the middle umbrella opting
in to be read recursively). Until then, a person who wants the second level reads the middle umbrella
directly.

## 5. Alternatives

- **Mirror or replicate member content into the umbrella.** Rejected: it stores member content at rest, which
  0008 §1 forbids for personal hubs and 0010 rejects as "the personal hub mirrors the team". It also needs
  conflict handling and a delete story. Revisit only if a read-heavy umbrella cannot afford live reads, in
  which case it becomes a labelled, expiring replica per 0010 §2.
- **Members push their full views to the umbrella.** Rejected: it turns the member's view into a feed the
  umbrella did not ask for and the signer did not review, and a person's own memory would become a
  monitoring stream (0010 context). Pushing stays for explicit digests and notices.
- **A single org-wide hub that holds everyone's items.** Rejected: it removes the member's authority over its
  own content, has one blast radius, and forces one clearance model on parties that have their own (0001).
  It is the shape the federation (0005) exists to avoid.
- **Three hub kinds (person, team, company).** Rejected: the kinds are a naming of one relationship, and every
  new level would need new code.

## 6. Order of build

1. **The one-hop live read** *(built)*: `agentco/umbrella.py`, `GET /views/umbrella`, `agentco umbrella view`.
   Members file with per-member secret files, parallel signed reads with a per-member timeout, a status per
   member (`ok`, `unreachable`, `refused`), the umbrella's own lens under `self`, nothing persisted.
2. **Notices through the umbrella:** member digests received on the umbrella, filtered by clearance per 0007.
3. **Calendar and meetings in views**, as a panel of 0010's projection.
4. **Recursion** beyond one hop, under the conditions in §4.
5. **A UI** over `(hub, viewer)`, per 0010 §6 step 5.
6. **The runtime side:** an execution node reading its umbrella (separate repository, separate record).

Steps 2 to 6 are out of scope here and are not built.

## What is NOT claimed

- That an umbrella can act on a member's items. This is a read. Writes go to the member through the ordinary
  routes, by a credential the member issued.
- That a membership is a trust relationship in either direction. The umbrella trusts the member's answer as
  much as it trusts any signed response, and the member trusts the umbrella only with what its viewer actor
  may already see.
- That the read is cheap or always available. It is a fan-out of network calls, and a down member is a row.
- That the transport class (0008 §3.3) reaches this route. It does not: `view_umbrella` is not in the
  transport verb set.

## Costs and consequences

- **Every read is N network calls.** The cost is bounded: parallel, at most 50 members, 30 seconds at most
  per member, a default of 5, and a per-member overall deadline.
- **The umbrella holds N credentials**, one per member, each in its own 0600 file. They are the most sensitive
  thing it keeps. Each is scoped to a viewer actor at the member, so the member's own audit shows the reads.
- **A read blocks a worker for up to the timeout** while waiting on slow members. The handler runs off the
  event loop for that reason.
- **Two readers of one lens.** A person can read a member directly and through the umbrella. They cannot
  disagree, because both are `GET /views/me`.

## Revisit condition

Revisit if an umbrella routinely has more members than one read can serve inside a human wait (the mirror
alternative gets reopened, as labelled replicas), if members ask to restrict what an umbrella sees below what
the viewer actor sees (a per-membership clearance, which 0007 already allows to narrow), or if a deployment
needs the tree in one call (§4).
