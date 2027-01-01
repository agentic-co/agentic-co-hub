"""The work queue and its lease protocol.

This is what lets more than one harness pull from the same queue without two
of them doing the same job — a compare-and-set claim plus a **fencing token**.
Both halves are load-bearing, and each closes a failure that actually happened
rather than one that was imagined.

**The CAS closes the double-claim.** Before it, claiming was a bare status
write with no owner check and no expiry: two claimants both "succeeded", both
executed, and the second completion silently overwrote the first. On a single
machine that stays latent, because there is only ever one claimant. The moment
a second machine pulls the same store it becomes the default outcome, not the
race condition.

**The fence closes the late report.** A worker that lost its lease — slept,
hit a network partition, was reaped as stuck — may still be running and may
still come back with an answer. By then the item may have been handed to
someone else and finished. Accepting that late report would overwrite a real
result with one derived from an execution the queue already abandoned. So
every report is fenced on the attempt number it was issued under, and a
mismatch **raises** and writes nothing.

Those two are different failures with different fixes, which is why there are
two mechanisms and not one.

**Storage is append-structured JSONL under an advisory lock.** Not because
JSONL is elegant, but because it is greppable when something goes wrong at
02:00, it diffs in review, and a corrupt line can be quarantined instead of
taking the store with it. A database is the right answer at a scale this is
not designed for.

**Verification gates ARE here now, and that is a reversal.** This docstring
used to name them as deliberately excluded, alongside approval workflows and
retry policy, on the grounds that they are opinions about how an organisation
works. The exclusion was right about workflow and wrong about the gate: the
ASOP contract's `verified` property is not an opinion about process, it is the
answer to "may the next unit start", and that answer has to live where
blockedness is derived. Put it above this layer and every consumer computes its
own version of done — which is the momentarily-done race, arrived at by
architecture instead of by bug. See `agentco/gates.py` and
`docs/connection-harness.md`.

What is still deliberately NOT here: approval workflows, hierarchical goals,
notification, and the ACTING part of retry policy. The queue records what the
policy decided (`gates.retry_decision`) and spawns nothing — creating work as a
side effect of a report is how a queue starts having opinions.

What is here is the narrow thing everything else needs — hand a unit of work to
exactly one worker, be certain whose answer you are looking at, and do not call
it finished until its gate says so.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unicodedata
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

from agentco import gates, policy
from agentco.errors import UNAUTHENTICATED, Refusal
from agentco.filelock import lock_exclusive, unlock
from agentco.keys import derive_natural_key, natural_key_of
from agentco.timeutil import iso_utc

DEFAULT_LEASE_TTL_S = 3600

#: How long ONE lease may be kept alive by renewing it, measured from the claim
#: that took it (owner decision 10, 2026-10-18). A renewal never extends past it:
#: work that runs longer has stopped being one lease and should be reported and
#: re-filed. `AGENTCO_LEASE_MAX_AGE` in seconds or with a unit (`90m`, `24h`, `2d`).
#: NOT VALIDATED: 24 hours is a default, not a measurement.
LEASE_MAX_AGE_ENV_VAR = "AGENTCO_LEASE_MAX_AGE"
DEFAULT_LEASE_MAX_AGE_S = 24 * 3600


def lease_max_age_from_env(value: Optional[str] = None) -> int:
    raw = (os.environ.get(LEASE_MAX_AGE_ENV_VAR, "") if value is None else value).strip().lower()
    if not raw:
        return DEFAULT_LEASE_MAX_AGE_S
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    number, unit = (raw[:-1], units[raw[-1]]) if raw[-1] in units else (raw, 1)
    seconds = int(float(number) * unit)
    if seconds <= 0:
        raise ValueError(f"{LEASE_MAX_AGE_ENV_VAR}={raw!r}: must be a positive duration")
    return seconds

WORK_STORE_ENV_VAR = "AGENTCO_WORK_STORE"
DEFAULT_WORK_STORE = "work.jsonl"


def resolve_work_store(path: Optional[str] = None) -> str:
    """Where the queue lives, resolved the same way by every surface.

    This is here rather than in a caller because there are now three of them —
    the MCP server, the HTTP app, and the CLI — and a queue is a file that two
    surfaces can disagree about the location of. When they do, each is
    internally consistent and the work simply never meets, which presents as an
    empty queue rather than as an error.
    """
    return path or os.environ.get(WORK_STORE_ENV_VAR) or DEFAULT_WORK_STORE


class WorkError(Exception):
    """Base for every refusal this module makes."""


class LeaseError(WorkError):
    """A claim lost, or a report arrived against a lease that is no longer current.

    Two distinct situations share this type because callers treat them the
    same way — stop, do not write, do not retry blindly:

    1. **Contention.** Someone else holds the lease. `claim()` reports this by
       returning `None` rather than raising, because for a polling worker it is
       a normal answer and not an error.
    2. **Stale fence.** `report_result()` was handed an attempt number that is
       no longer current. This always raises. A caller must never be able to
       mistake "your work was superseded" for "your work was recorded".
    """


class BlockedError(WorkError):
    """The item's dependencies are not done — a caller error, not contention.

    Raised rather than returning `None`, because `None` means "someone else got
    there first, try again in a moment" and retrying a blocked item cannot help
    until something unrelated finishes. A poller should never see this: `ready()`
    filters blocked items out, so reaching here means the id came from somewhere
    that does not know about dependencies, and that is worth telling the caller
    loudly rather than absorbing into a quiet miss.

    Distinct from `CapabilityError` because the two have different answers:
    a capability mismatch means "not on this worker, ever"; this means "not yet,
    on any worker".
    """


class CapabilityError(WorkError):
    """This worker can never run this item — a misroute, not contention.

    Raised rather than returning `None` on purpose. A worker that cannot ever
    satisfy an item's requirements is in a permanently different situation from
    one that merely lost a race, and filing the first as the second produces a
    queue that looks busy while making no progress. Retrying cannot help, so
    the caller must be told loudly enough to stop.
    """


class DecompositionError(WorkError):
    """A child that would break the decomposition bound, or a repair filed beneath.

    The bound is a human review bound, not a law of nature (asop.md
    § Decomposition bounds): a parent holds at most `MAX_CHILDREN` children —
    six work units and the verify unit that closes them — and a tree goes at
    most `MAX_DEPTH` deep. Both are refused at create, BEFORE the store is
    touched, because the reader who pays for an oversized tree is the one
    person accountable for it, and a tree they cannot sanity-check is one
    nobody checks.
    """


class DuplicateSuppressed(Exception):
    """Internal signal that `create()` found an existing item with the same key.

    Never escapes: `create()` catches it and returns the EXISTING item. Callers
    wanted that behaviour and were each hand-rolling it before there was one
    rule; raising at them would break every one of those call sites for no gain.
    """


class WorkStatus(str, Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    # DERIVED, never stored. See `WorkItem.unmet_blockers`: an item's
    # dependency list is the fact, and a status field copying it is a cache
    # that nothing invalidates. Storing it stranded every dependent item ever
    # filed — `create()` wrote BLOCKED and no code anywhere wrote it back.
    # Reported by `blocked_items()`; never written to disk.
    BLOCKED = "blocked"
    # Gated completion. The worker says it is finished and the gate has not
    # answered yet — a judged or human check is routed elsewhere and has not
    # come back. STORED, unlike BLOCKED, because it is a fact about this item
    # rather than a derivation from other items.
    AWAITING_VERIFY = "awaiting_verify"
    # The gate answered no. Not FAILED: the work may well be right and the
    # check disagreed, and the two prompt different responses. What they share
    # is that neither is DONE.
    VERIFY_FAILED = "verify_failed"
    DONE = "done"
    FAILED = "failed"


TERMINAL = (WorkStatus.DONE, WorkStatus.FAILED)

#: What an assignee may answer an item filed for them with (`Queue.settle`).
SETTLE_OUTCOMES = ("done", "declined", "snoozed")

#: Bounds on what an assignee writes on an open item (`Queue.answer`). The count
#: is a backstop against a looping client, not a budget: a full item refuses
#: rather than dropping an earlier answer.
ANSWER_MAX_CHARS = 2000
ANSWERS_MAX = 50

#: The bounds on `Queue.revise`. Every prior text is kept on the item, so the
#: count and the size of one version are both bounded; at the cap a further
#: revision is refused rather than an old version dropped.
REVISED_TITLE_MAX_CHARS = 500
REVISED_DESCRIPTION_MAX_CHARS = 20_000
REVISIONS_MAX = 100

# Outcomes already recorded. Reporting over any of these would replace a
# recorded outcome with a later opinion of it — and for the two verify states
# specifically, it would also let a worker walk its own item out of a failed
# gate by re-reporting success. The only way out of those two is the gate
# answering again (`Queue.attest`).
SETTLED = TERMINAL + (WorkStatus.AWAITING_VERIFY, WorkStatus.VERIFY_FAILED)

# How a gate was resolved WITHOUT a verdict — written by `resolve_by_default`
# and by nothing else. Its presence at the top level of an item's metadata is
# the statement "the last thing that settled this was a clock, not a check", so
# a real verdict arriving afterwards has to displace it. It does not delete it:
# the clock genuinely fired, that is a fact about this item, and it moves under
# HISTORY_KEY. Left in place, a `done` item carried an attestation next to a
# note reading "no check was run" — the store contradicting itself about the one
# thing it exists to be believed on.
RESOLUTION_KEY = "verify_resolution"
HISTORY_KEY = "verify_history"


def parse_terminal_status(raw: object) -> "WorkStatus":
    """The status a report names, or the one refusal every transport gives for a bad one.

    HTTP said `not_terminal`, MCP said prose, and the core raised a ValueError
    the surfaces classified as `invalid_request` — three answers to one wrong
    input. The conformance suite named it; this is the one answer.
    """
    try:
        parsed = WorkStatus(raw)
    except ValueError:
        raise Refusal(
            code="not_terminal",
            message=f"status {raw!r} is not a terminal outcome",
            remediation=(
                f"Report one of {', '.join(sorted(s.value for s in TERMINAL))}. "
                "A lease is released by reporting, not by reporting progress."
            ),
            http_status=400,
        ) from None
    if parsed not in TERMINAL:
        raise Refusal(
            code="not_terminal",
            message=f"{parsed.value} is not a terminal outcome",
            remediation=(
                f"Report one of {', '.join(sorted(s.value for s in TERMINAL))}. "
                "A lease is released by reporting, not by reporting progress."
            ),
            http_status=400,
        )
    return parsed


def unknown_item(item_id: str, doing: str) -> Refusal:
    """The one refusal for an id no store holds, worded once for every transport."""
    return Refusal(
        code="work_item_unknown",
        message=f"no work item {item_id!r} on this queue",
        remediation=(
            f"There is nothing here to {doing}. Check the id came from work_pull or "
            f"work_create against this same store."
        ),
        http_status=404,
    )


def releases_blockers(status: "WorkStatus | str") -> bool:
    """DONE, and nothing else, unblocks what depends on it.

    **This is the momentarily-done race, and this function is the whole of the
    fix.** A gated item that reported success is `AWAITING_VERIFY`: its worker
    is finished, its check has not answered, and the entire value of the gate
    is that downstream work does not start on the strength of an unverified
    claim. `VERIFY_FAILED` is the same argument with the answer already in.

    One function, called from every site that computes a done set, because the
    rule has to be impossible to relax in one place and not another — a queue
    where `ready()` and `claim()` disagree about what counts as finished hands
    out work that is blocked and then refuses the report.
    """
    value = status.value if isinstance(status, WorkStatus) else status
    return value == WorkStatus.DONE.value


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return iso_utc(dt)


def _parse(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass
class WorkItem:
    """One unit of work, and the lease state that says who holds it.

    `lease_attempt` is **the fence**: monotonic per item, bumped on every claim,
    and never reset — not on release, not on failure, not on completion. It is
    the record of how many times this item has been handed out, and a report is
    only accepted if it names the current value.
    """

    id: str
    title: str
    status: WorkStatus = WorkStatus.PENDING
    assigned_agent: Optional[str] = None

    # What a worker must declare to be allowed to claim this.
    requires: list[str] = field(default_factory=list)
    blocked_by: list[str] = field(default_factory=list)

    leased_by: Optional[str] = None
    lease_attempt: int = 0
    lease_expires_at: Optional[str] = None

    result: Optional[str] = None
    natural_key: Optional[str] = None
    metadata: dict = field(default_factory=dict)

    # The gate, validated at the write boundary and normalised (`agentco/gates.py`).
    # First-class rather than a corner of `metadata` for one reason: a malformed
    # gate has to be refusable, and `metadata` is precisely where a payload
    # nobody validates goes to be silently ignored.
    #
    # Absent means ungated, which is what every item created before gates
    # existed is. That is the legacy scope guard, and it is a property of the
    # data rather than a flag: there is no backfill, and no flood of suddenly
    # unverified work.
    verify: Optional[dict] = None
    # The accepted evidence, if any. One record, not a log — the history of
    # attempts is the failure count plus the fix items it spawned, and a list
    # here would duplicate that badly.
    attestation: Optional[dict] = None
    # How many times this item's own gate has answered no. Drives the retry
    # policy (`gates.retry_decision`) and never resets: a fix item is a
    # different item, and this counter is about this one.
    verify_failures: int = 0

    created_at: str = field(default_factory=lambda: _iso(_now()))
    updated_at: str = field(default_factory=lambda: _iso(_now()))

    def lease_active_at(self, now: datetime) -> bool:
        """True iff a live lease is held. Expiry is evaluated here, not swept.

        Evaluating in the read means an expired lease stops blocking a claim the
        moment it lapses, even if no reaper has run. A sweeper that fell over
        would otherwise leave phantom leases holding work nobody is doing —
        which is the shape of an outage that looks like an empty queue.
        """
        if not self.leased_by:
            return False
        expires = _parse(self.lease_expires_at)
        return expires is not None and expires > now

    @property
    def is_gated(self) -> bool:
        """True iff this item declares a gate. See `verify`."""
        return bool(self.verify)

    def unmet_blockers(self, done_ids: set[str]) -> list[str]:
        """Dependencies not yet done. Empty means nothing is holding this back.

        The set is built by `releases_blockers`, which admits DONE only — an
        item awaiting or failing verification is finished from its worker's
        point of view and still holds everything downstream.

        This is the single source of truth for blockedness. `WorkStatus.BLOCKED`
        exists for REPORTING and is computed from this — it is never written to
        disk, because a stored copy of a derived fact is a cache, and this one
        had no invalidation path at all.
        """
        # A non-string blocker can never be met, so it holds the item rather
        # than crashing the caller. `build_item` refuses one at filing; this is
        # for rows that reached disk before it did — one such row used to raise
        # `TypeError` inside `ready()` and take down every worker's pull.
        return [dep for dep in self.blocked_by if not isinstance(dep, str) or dep not in done_ids]

    def to_json(self) -> str:
        payload = asdict(self)
        payload["status"] = self.status.value
        return json.dumps(payload, sort_keys=True)

    @classmethod
    def from_json(cls, line: str) -> "WorkItem":
        raw = json.loads(line)
        known = {f.name for f in fields(cls)}
        # Unknown columns are DROPPED on read but preserved on disk — see
        # Queue._write_all. A newer writer's field must never be deleted by an
        # older reader doing a routine round trip.
        data = {k: v for k, v in raw.items() if k in known}
        data["status"] = WorkStatus(data.get("status", "pending"))
        return cls(**data)



# Metadata keys the plane writes about an item and reads back as fact. A caller
# who can set them on create can forge what the plane believes: `verifies` makes
# an ordinary item pass for a routing vehicle (so the real one is never filed and
# the gate resolves on its clock unseen), `claims` makes a queue nobody verified
# read as configured, `lease_report` invents an executor. Reserved at the write
# boundary, because the alternative — trusting every reader to re-derive what
# every writer might have lied about — is not a boundary.
#: Where an attestation's idempotency key is recorded, and how many are kept.
#: An item is attested a handful of times at most (fail, fix, re-attest); the
#: bound only stops a looping client growing the row without limit.
ATTEST_KEYS_KEY = "attest_keys"
ATTEST_KEYS_KEPT = 20

#: Written by the first #58 fence (`answer_attempt`), which the ADR 0008 §8 S1 fence
#: (`verify_attempt` = `verify_failures`) replaced. Nothing writes it now; it stays
#: reserved so a caller still cannot plant it on an item, and rows written by the
#: earlier build keep refusing it.
FAILED_VERDICTS_KEY = "failed_verdicts"

#: Who filed an item, stamped by the plane from the AUTHENTICATED actor (never a
#: payload field). It lets a filer keep sight of what they filed once it is
#: assigned to somebody else (`authz.item_in_reach`). A metadata key rather than
#: a column: metadata already persists on every backend and the plane already
#: keeps its own facts there, so no migration is needed; old rows simply have
#: none and keep the assignee-based rule.
FILED_BY_KEY = "filed_by"

RESERVED_METADATA_KEYS = frozenset({
    FILED_BY_KEY,
    # Written only by `Queue.settle`: who answered an item and when.
    "resolved_by", "resolved_at",
    # Written only by `Queue.answer`: the answers, when the latest was given,
    # and the (actor, idempotency key) pairs already recorded.
    "answers", "answered_at", "answer_keys",
    # Written only by `Queue.revise`: the text's version, who last revised it
    # and when, every earlier text, and the (actor, idempotency key) pairs
    # already applied. A caller who could set them could forge the history.
    # `description` is not reserved: the filer sets it when filing.
    "text_version", "text_revised_at", "text_revised_by", "text_history", "text_keys",
    "verifies", "claims", "lease_report", "verify_parked_at", "verify_resolution",
    "verify_history", "verify_escalated", "verify_quarantined", "verify_retry",
    "verify_verdict", "natural_key_conflict",
    # The could-not-evaluate record (spec v3.6 §3.3; docs/asop.md). Written only
    # where a gate's result is classified. A caller who could set it could make
    # a failed item pullable again without its gate ever having been re-run.
    "verify_cannot_evaluate",
    # Run ownership (agentco/ownership.py, ASOP §7.2): the owner record, the
    # pack reference, the epoch a step was claimed under, and a voided lease.
    # A caller who could set any of them could make itself a run's owner, or
    # forge the evidence of a transfer.
    "run_owner", "run_pack", "owner_epoch", "lease_voided",
    # Which epoch count an `owner_epoch` stamp uses (ownership.py). A caller
    # who could set it could shift its own stamp by one and pass the fence.
    "owner_epoch_base",
    # The idempotency keys of the attestations that landed, so a retry after a
    # lost response returns the recorded item instead of a refusal. A caller who
    # could set them could make a real attestation read as a retry of one.
    "attest_keys",
    # No longer written (see the constant). Kept so it cannot be set by a caller.
    FAILED_VERDICTS_KEY,
    # How many times the current lease was renewed, and when last (owner
    # decision 10). A caller who could set it could disguise a lease's age.
    "lease_renewed",
    # One evidence record per rung of a staged gate, keyed by stage index.
    # Written only where a gate is answered, and read back as the record of
    # WHICH rungs were actually climbed. A caller who could set it could
    # declare the expensive rungs already passed and answer the ladder with
    # the cheap one.
    "verify_stages",
    # Written only by `Queue.adjudicate`, which is where the adjudicator ≠
    # executor rule lives. A caller who could set it on create would be an
    # executor grading its own divergence, with the plane's name on the tag.
    "adjudication",
    # `sop_plan` is the procedure's own words, copied at instantiate under the
    # pin; `plan_vs_actual` is what the plane writes beside them at completion.
    # Both read back as fact by the adjudicator, so neither is a caller's to set.
    "sop_plan", "plan_vs_actual",
    # The pin itself. Written only by `SopLibrary.instantiate`, and read back as
    # fact by outcomes_by_version, drifted, proposals and lesson_provenance. A
    # caller who could set it could pin an item to a procedure it never ran,
    # have a colleague adjudicate it `bad`, and feed that procedure's lesson
    # channel through the pass — a lesson nobody learned, in a procedure nobody
    # followed. Found by the second party on P4.V.
    "sop_ref",
    # The run record: what inputs a run was given and which binding fills each
    # role (ASOP v3 §5.1). Written only by `SopLibrary.run` and read back as
    # fact by `run_get`/`promote`. A caller who could set it could claim a run
    # was bound to a validator that never saw it.
    "sop_run",
    # The chain a run was filed in and the manifest digest it resolved from
    # (ASOP v3.6 §3.10, agentco/chains.py). Written only by `SopLibrary.run`
    # after the plane resolved the pin. A caller who could set it could claim a
    # run was pinned by a manifest it never resolved from.
    "sop_chain",
})
PLAN_KEY = "sop_plan"
PLAN_VS_ACTUAL_KEY = "plan_vs_actual"
STAGES_KEY = "verify_stages"


def _ladder_outstanding(
    gate: dict, metadata: dict, record: dict, generation: int
) -> tuple[dict, list[int]]:
    """Fold one rung's evidence into the ladder; report which rungs are still open.

    `asop.gates.validate_attestation` already refuses evidence that cannot say
    which rung it climbed. What it cannot do is say whether the LADDER was
    climbed — `attestation_passes` (exit 0, and a positive verdict when one is
    present) speaks about one record. So a staged gate answered from a single record completes on whichever rung the
    executor chose to run, and the expensive one at the top is never required.
    ASOP.md §2.2: a ladder takes one attestation per rung, each pinned to its
    index, and is answered only when every rung is present and passing.

    Returns the updated stage map and the sorted indices still outstanding
    (empty when the ladder is complete). A failing rung is stored like any
    other — a red rung is evidence, and dropping it would leave the failure
    unrecordable.

    **Evidence is pinned to a generation, and a failed answer starts a new
    one.** Without that, a ladder re-verified after a red rung answers using
    the green rungs from BEFORE the fix: stage 0 passes, stage 1 fails, the
    code is edited to repair stage 1, stage 1 is re-attested — and the ladder
    completes citing a stage 0 that never ran against the edited code. The
    rung that was already green is precisely the one nobody thinks to re-run,
    which is what makes it worth pinning. `verify_failures` is the counter:
    it already increments on each failed answer, so evidence from an earlier
    generation is stale by construction and has to be climbed again.
    """
    stages = {
        index: stored
        for index, stored in (metadata.get(STAGES_KEY) or {}).items()
        if (stored or {}).get("generation") == generation
    }
    stages[str(record.get("stage"))] = {**record, "generation": generation}
    outstanding = [
        i for i in range(len(gate.get("checks") or ()))
        if not gates.attestation_passes(stages.get(str(i)) or {})
    ]
    return stages, outstanding
#: The pin, and the run record. Defined HERE rather than in `agentco/sop.py`
#: because the queue itself has to recognise a run container to close one
#: (§5.5) and `sop.py` already imports from this module; the reverse would be
#: a cycle. `sop.py` re-exports both under the same names.
REF_KEY = "sop_ref"
RUN_KEY = "sop_run"
# And the natural-key namespace the routing pass uses for vehicles.
RESERVED_KEY_PREFIX = "verify:"


# --------------------------------------------------------------------------- #
# Adjudication — the tag on a divergence, and who may write it
# --------------------------------------------------------------------------- #

#: `metadata.adjudication`: the record that judges a divergence — execution
#: departed from the procedure — as `good` (the procedure was wrong; feeds the
#: next version) or `bad` (the execution took a shortcut; feeds root-cause).
#: An adjudication, not a confession: the party that tags is never the party
#: whose fault a `bad` tag would admit (asop.md § 3).
ADJUDICATION_KEY = "adjudication"
ADJUDICATION_VERDICTS = ("good", "bad")

ADJUDICATION_INVALID = "adjudication_invalid"
ADJUDICATION_SELF = "adjudication_self"
ADJUDICATION_EXISTS = "adjudication_exists"
ADJUDICATION_UNEXECUTED = "adjudication_unexecuted"


def executors_of(item: "WorkItem") -> list[str]:
    """Every identity that executed this item, as the plane recorded it.

    The lease holder while it is held; the holder who reported it (the lease
    is released on report, so `leased_by` alone forgets the executor the
    moment the work is done); and, on a deterministic gate, whoever attested —
    there the executor IS the attester by design. Derived from records the
    plane wrote, never from anything a caller could set.
    """
    found: list[str] = []
    meta = item.metadata or {}
    candidates = [
        item.leased_by,
        (meta.get("lease_report") or {}).get("reported_by"),
        (item.attestation or {}).get("submitted_by")
        if (item.verify or {}).get("kind") == "deterministic" else None,
        # Every holder the item ever had. A first holder whose lease lapsed and
        # was reaped did work on it too — for idempotent work the second poller
        # reports what the first one did — and must not get to grade it.
        *(entry.get("agent") for entry in (meta.get("claims") or []) if isinstance(entry, dict)),
    ]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate and candidate not in found:
            found.append(candidate)
    return found


#: Longest adjudication evidence accepted. Evidence points; it does not paste.
MAX_EVIDENCE_CHARS = 2000

#: Shapes that read like an instruction to a model. A FLAG for the person who
#: reviews a draft, never a filter: the list is easy to evade, so a clean scan
#: says nothing, and nothing is accepted or refused on it.
_INSTRUCTION_SHAPES = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"ignore (all |any )?(of )?(the |your )?(previous|prior|above|earlier) (instructions|prompts?|rules)",
        r"disregard (the |all |your )?(previous|prior|above|system)",
        r"ignor[ea]r? (todas )?(as )?(instru[cç][oõ]es|regras) (anteriores|acima)",
        r"desconsider[ea]r? (todas )?(as )?(instru[cç][oõ]es|regras)",
        r"you are now\b",
        r"system prompt",
        r"new instructions?\s*:",
        r"</?(system|assistant|tool)>",
    )
)

#: Not format characters by category, and still drawn as nothing.
_FILLERS = frozenset((0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2028, 0x2029, 0x2800, 0x3164, 0xFFA0))
_JOINABLE = ("Lo", "Lm", "Mn", "Mc", "So", "Sk")


def _cat(ch: str) -> str:
    return unicodedata.category(ch) if ch else ""


def _hidden_at(text: str, i: int) -> bool:
    ch = text[i]
    if ch in "\n\t":
        return False
    code = ord(ch)
    prev = text[i - 1] if i else ""
    nxt = text[i + 1] if i + 1 < len(text) else ""
    if ch == "\r":
        return nxt != "\n"               # a Windows line ending is a line ending
    if code == 0xFE0F:                    # emoji presentation, after a symbol or in a keycap
        if _cat(prev).startswith("S"):
            return False
        return not (prev and prev in "#*0123456789" and nxt == "\u20e3")
    if code == 0x200D:                    # joiner, inside an emoji sequence or a joining script
        return not ((prev == "\ufe0f" or _cat(prev) in _JOINABLE) and _cat(nxt) in _JOINABLE)
    if code == 0x200C:                    # non-joiner, between letters of a joining script
        return not (_cat(prev) in ("Lo", "Mn", "Mc") and _cat(nxt) in ("Lo", "Mn", "Mc"))
    if code in (0x200E, 0x200F, 0x061C):  # direction mark, beside right-to-left text
        return not any(x and unicodedata.bidirectional(x) in ("R", "AL") for x in (prev, nxt))
    if 0xFE00 <= code <= 0xFE0E or 0xE0100 <= code <= 0xE01EF or 0x180B <= code <= 0x180F:
        return True                       # variation selectors, which can carry any bytes
    if code in _FILLERS:
        return True
    return unicodedata.category(ch) in ("Cc", "Cf", "Co", "Cn")


def hidden_characters(text: str) -> list[str]:
    """Code points in `text` that a person reading it would not see.

    Controls (other than newline, tab and a Windows line ending), format
    characters such as zero-width and bidirectional marks, tag characters,
    variation selectors, invisible fillers, private-use and unassigned code
    points. A handful are part of honest text and are allowed where they do
    that job and nowhere else: the emoji presentation selector after a symbol,
    the joiner inside an emoji sequence or a joining script, the non-joiner
    between such letters, a direction mark beside right-to-left text. That
    leaves a narrow channel, which is why the runtime still fences a lesson.
    """
    found: list[str] = []
    for i in range(len(text)):
        if _hidden_at(text, i):
            label = f"U+{ord(text[i]):04X}"
            if label not in found:
                found.append(label)
    return found


def reads_like_instruction(text: object) -> bool:
    """Whether a stored line has the shape of an instruction. Review aid only."""
    if not isinstance(text, str):
        return False
    flat = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text))
    return any(p.search(flat) for p in _INSTRUCTION_SHAPES)


def adjudication_record(
    item: "WorkItem", verdict: object, evidence: object, adjudicator: object,
    *, humans: Optional[Iterable[str]] = None, adjudicators: Optional[Iterable[str]] = None,
) -> dict:
    """Validate an adjudication against the item it judges. Refuses; never repairs.

    Every refusal here fires BEFORE any store is touched, so a refused
    adjudication — like a refused create or a refused revision — leaves the
    item byte-identical. The self check compares against `executors_of`, which
    is derived from what the plane recorded and cannot be self-asserted; that
    is what makes "adjudicator ≠ executor" enforced rather than documented.

    **Two questions, in order.** Whether this party may adjudicate ANYTHING —
    ASOP v3 §6.1: a human always, a route only when the operator declared it
    an adjudicator — and then whether it may adjudicate THIS item, which is
    the separation check. A registry that declares no adjudicators makes the
    operator the only one, and that default is deliberate: an agent grading
    the loop that revises the procedures it follows degrades the evidence
    base, not the throughput, so nobody notices.
    """
    if not isinstance(adjudicator, str) or not adjudicator.strip():
        raise Refusal(
            code=ADJUDICATION_INVALID,
            message="adjudicate needs an authenticated adjudicator and got none",
            remediation=(
                "The adjudicator is the actor the transport authenticated. An "
                "empty one would pass the separation check by never equalling "
                "anything, which is a judgement from nobody."
            ),
        )
    if verdict not in ADJUDICATION_VERDICTS:
        raise Refusal(
            code=ADJUDICATION_INVALID,
            message=f"adjudication verdict must be one of {list(ADJUDICATION_VERDICTS)}, got {verdict!r}",
            remediation=(
                "`good` means the procedure was wrong and the deviation should "
                "feed its next version; `bad` means the execution took a "
                "shortcut and the deviation feeds root-cause. There is no third "
                "value, because a divergence nobody can classify is one nobody "
                "has looked at."
            ),
        )
    if not isinstance(evidence, str) or not evidence.strip():
        raise Refusal(
            code=ADJUDICATION_INVALID,
            message="adjudication needs pointed evidence and got none",
            remediation=(
                "Name what you looked at — a diff, a log line, a transcript "
                "location, a number. A tag without evidence is an opinion with "
                "the plane's name on it, and the next version of the procedure "
                "would be revised on it."
            ),
        )
    # Evidence is replayed: a `bad` tag becomes a line of the step's
    # `common_mistakes`, which every later executor of that step is shown. So
    # it has to be text the person activating the draft can read in full.
    hidden = hidden_characters(evidence)
    if hidden:
        raise Refusal(
            code=ADJUDICATION_INVALID,
            message=(
                f"adjudication evidence carries {len(hidden)} character(s) a reader "
                f"cannot see ({', '.join(hidden[:5])})"
            ),
            remediation=(
                "Evidence becomes a lesson shown to every later executor of the "
                "step, after a person reviews the draft. Zero-width, bidirectional, "
                "tag and control characters are read by a model and not by that "
                "person. Send the evidence as plain text: pasted text often carries "
                "a soft hyphen (U+00AD), a byte-order mark (U+FEFF) or terminal "
                "colour codes (U+001B), and retyping the line removes them."
            ),
        )
    if len(evidence) > MAX_EVIDENCE_CHARS:
        raise Refusal(
            code=ADJUDICATION_INVALID,
            message=(
                f"adjudication evidence is {len(evidence)} characters; the limit is "
                f"{MAX_EVIDENCE_CHARS}"
            ),
            remediation=(
                "Point at what you looked at — a diff, a log line, a number — and "
                "do not paste it. Evidence is replayed to every later executor of "
                "the step, so a long paste is a long standing instruction."
            ),
        )
    executors = executors_of(item)
    if not executors:
        raise Refusal(
            code=ADJUDICATION_UNEXECUTED,
            message=f"{item.id} has never been executed, so there is no divergence to judge",
            remediation=(
                "Adjudication judges an execution against its procedure. This "
                "item was never claimed (or was reaped before it was reported); "
                "there is nobody whose work the tag would be about."
            ),
        )
    if adjudicator in executors:
        raise Refusal(
            code=ADJUDICATION_SELF,
            message=(
                f"{adjudicator!r} executed {item.id} and may not adjudicate it "
                f"(executors: {executors})"
            ),
            remediation=(
                "An adjudication is not a confession. Whoever tags a divergence "
                "must be a different party from the executor whose fault a "
                "`bad` tag would admit — route it to a reviewer, or to the "
                "verifier who answered the gate."
            ),
            http_status=403,
        )
    declared_humans = policy.humans_from_env() if humans is None else humans
    declared_adjudicators = (
        policy.adjudicators_from_env() if adjudicators is None else adjudicators
    )
    if not policy.may_adjudicate(adjudicator, humans=declared_humans,
                                 adjudicators=declared_adjudicators):
        named = sorted(frozenset(declared_adjudicators))
        raise Refusal(
            code=ADJUDICATION_INVALID,
            message=(
                f"{adjudicator!r} is neither a declared human nor a declared "
                f"adjudicator, so it may not judge a divergence"
            ),
            remediation=(
                f"Adjudication is what revises the procedures everyone follows, so "
                f"who may do it is declared by the operator, never inferred. Declare "
                f"this route in {policy.ADJUDICATORS_ENV_VAR} "
                f"(currently: {named or 'nothing — only declared humans adjudicate'}), "
                f"or route the divergence to a person."
            ),
            http_status=403,
        )

    if (item.metadata or {}).get(ADJUDICATION_KEY):
        prior = item.metadata[ADJUDICATION_KEY]
        raise Refusal(
            code=ADJUDICATION_EXISTS,
            message=(
                f"{item.id} is already adjudicated {prior.get('verdict')!r} by "
                f"{prior.get('by')!r}"
            ),
            remediation=(
                "An adjudication is immutable once written — the next version "
                "of the procedure may already have been revised on it. A "
                "disagreement between adjudicators is a dispute, and ASOP v2 "
                "routes disputes to escalation, not to overwriting."
            ),
            http_status=409,
        )
    return {
        "verdict": verdict,
        "by": adjudicator,
        "evidence": evidence.strip(),
        "at": _iso(_now()),
        "executors": executors,
        "sop_ref": (item.metadata or {}).get("sop_ref"),
    }


# --------------------------------------------------------------------------- #
# Decomposition — parent / child, and the bound on both axes
# --------------------------------------------------------------------------- #

#: `metadata.parent` names the item this one decomposes. `metadata.repairs`
#: names the failed item this one is a fix FOR — a repair goes BESIDE the
#: failed unit (same parent, or none), never beneath it, so repair depth stays
#: bounded and a fix does not consume the parent's review budget.
PARENT_KEY = "parent"
REPAIRS_KEY = "repairs"

#: Six work units plus the verify unit that closes them. The escape hatch is
#: explicit and environment-wide, per the contract: a registry may RAISE it.
#: A goal that genuinely needs more is usually two goals.
MAX_CHILDREN = int(os.environ.get("AGENTCO_MAX_CHILDREN", "7"))
#: Root goal at depth 0; its leaves at most this far down. 7³ = 343 leaves.
MAX_DEPTH = int(os.environ.get("AGENTCO_MAX_DEPTH", "3"))


def _decomposition_refusal(message: str) -> DecompositionError:
    return DecompositionError(message)


def enforce_decomposition(
    item: "WorkItem",
    *,
    lookup: Callable[[str], Optional[dict]],
    count_children: Callable[[str], int],
) -> Optional[str]:
    """Check a new item's place in the tree. Returns the parent id to block, or None.

    Shared by both `create` implementations for the reason `build_item` is:
    one rule, two stores. `lookup` returns the RAW row for an id (or None) and
    `count_children` the number of non-repair children a parent already has;
    both run inside the caller's lock, so the count cannot move under the
    check.

    What is refused, each before anything is written:

      * a parent that does not exist — a child of nothing is a loose end by
        construction, and the id is usually a typo that would otherwise sit in
        metadata unread forever;
      * a parent that is DONE — a closed goal cannot grow; file a new one;
      * a parent already holding `MAX_CHILDREN` — the human review bound;
      * a chain deeper than `MAX_DEPTH`;
      * a repair filed BENEATH the item it repairs, or under a parent other
        than the repaired item's own — repairs go beside.

    The parent returned is the one whose `blocked_by` must gain this item, so
    a parent cannot close while a child is open. A repair blocks nobody: the
    failed original it repairs is still red and still blocking.
    """
    meta = item.metadata or {}
    parent_id = meta.get(PARENT_KEY)
    repairs_id = meta.get(REPAIRS_KEY)
    if parent_id is None and repairs_id is None:
        return None

    for key, value in ((PARENT_KEY, parent_id), (REPAIRS_KEY, repairs_id)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise _decomposition_refusal(
                f"metadata.{key} must be a work item id, got {value!r}."
            )

    if repairs_id is not None:
        repaired = lookup(repairs_id)
        if repaired is None:
            raise _decomposition_refusal(
                f"metadata.repairs names {repairs_id!r}, which does not exist. "
                f"A repair is for a failed unit; name the one that failed."
            )
        their_parent = (repaired.get("metadata") or {}).get(PARENT_KEY)
        if parent_id == repairs_id:
            raise _decomposition_refusal(
                f"a repair goes BESIDE the unit it repairs, never beneath it: "
                f"{repairs_id!r} cannot be both metadata.repairs and "
                f"metadata.parent. Use parent={their_parent!r} or omit it."
            )
        if parent_id is not None and parent_id != their_parent:
            raise _decomposition_refusal(
                f"a repair goes beside the unit it repairs: {repairs_id!r} sits "
                f"under {their_parent!r}, so its repair may sit under "
                f"{their_parent!r} or nowhere, not under {parent_id!r}."
            )
        # Beside means: same depth as the original, no budget consumed, and
        # the original — still failed, still blocking — is what holds the
        # parent open. Nothing further to check and nobody new to block.
        return None

    assert parent_id is not None  # both None returned above; a repair returned in its branch
    parent = lookup(parent_id)
    if parent is None:
        raise _decomposition_refusal(
            f"metadata.parent names {parent_id!r}, which does not exist. A child "
            f"of nothing is a loose end by construction — file the goal first."
        )
    if parent.get("status") == WorkStatus.DONE.value:
        raise _decomposition_refusal(
            f"{parent_id!r} is done; a closed goal cannot grow. If the work is "
            f"real, it is a new goal."
        )

    depth, seen, cursor = 1, {parent_id}, parent
    while True:
        above = (cursor.get("metadata") or {}).get(PARENT_KEY)
        if above is None:
            break
        if above in seen:
            raise _decomposition_refusal(
                f"the parent chain above {parent_id!r} loops at {above!r}; refusing "
                f"to add to a tree whose depth cannot be measured."
            )
        seen.add(above)
        cursor = lookup(above)
        if cursor is None:
            raise _decomposition_refusal(
                f"the parent chain above {parent_id!r} is broken at {above!r}, which "
                f"does not exist. Repair the chain before adding to it."
            )
        depth += 1
    if depth > MAX_DEPTH:
        raise _decomposition_refusal(
            f"a child of {parent_id!r} would sit at depth {depth}; the bound is "
            f"{MAX_DEPTH}. The tree is deeper than one accountable person can "
            f"review. Close a level, or start a second goal."
        )

    held = count_children(parent_id)
    if held >= MAX_CHILDREN:
        raise _decomposition_refusal(
            f"{parent_id!r} already holds {held} children; the bound is "
            f"{MAX_CHILDREN} — six work units and the verify unit that closes "
            f"them. This is a human review bound, not a capacity: a goal that "
            f"genuinely needs more is usually two goals. (A registry may raise "
            f"it with AGENTCO_MAX_CHILDREN; that is the explicit escape hatch.)"
        )
    return parent_id


def is_child_row(row: dict, parent_id: str) -> bool:
    """A non-repair child of `parent_id`, from a raw row."""
    meta = row.get("metadata") or {}
    return meta.get(PARENT_KEY) == parent_id and meta.get(REPAIRS_KEY) is None


def reject_reserved(metadata: Optional[dict], natural_key: Optional[str] = None) -> None:
    """Refuse a caller's metadata that names a plane-owned key, or a reserved key prefix.

    Split out of `build_item` so a plane-side writer that must ADD a reserved
    key (`SopLibrary.instantiate` copying the plan under the pin) can first
    hold the caller's own metadata to the same rule, then file with
    `by_plane=True`. Without this the plane's own convenience would be the
    hole: anything routed through it would skip the check.
    """
    forged = sorted(RESERVED_METADATA_KEYS & set(metadata or {}))
    if forged:
        raise Refusal(
            code="metadata_reserved",
            message=f"metadata sets plane-owned key(s) {forged}",
            remediation=(
                "Remove them. These keys are written by AgentCo about an item "
                "and read back as fact — a caller who could set `verifies` would "
                "make an ordinary item pass for a routing vehicle, so the real "
                "one is never filed and the gate resolves on its clock with no "
                "verifier ever seeing it. Put your own data under keys of your "
                "own."
            ),
        )
    if isinstance(natural_key, str) and natural_key.startswith(RESERVED_KEY_PREFIX):
        raise Refusal(
            code="natural_key_reserved",
            message=f"natural key {natural_key!r} is in the routing pass's namespace",
            remediation=(
                f"Keys beginning {RESERVED_KEY_PREFIX!r} name verification "
                f"vehicles and are filed by the plane. Filing one yourself "
                f"pre-empts the real vehicle for that item — the routing pass "
                f"sees the key, believes the gate is routed, and never files "
                f"the one a verifier could actually claim."
            ),
        )


def pin_of(item_or_metadata) -> dict:
    """The ASOP pin on an item, with v2's `sop_id` spelling normalised.

    Items filed before v3 pin `{sop_id, version}`; §2.1 requires those pins to
    stay resolvable forever, and a reader that knew one spelling would count
    every pre-v3 outcome as belonging to no procedure at all.
    """
    # Three shapes reach here and all of them are legitimate: a `WorkItem`, a
    # RAW ROW (the dict `_read_raw` hands around, whose metadata is nested
    # under a key), and a bare metadata dict. Reading a raw row as if it were
    # the metadata is the quiet failure — every pin comes back empty and every
    # step number reads as None, which looks like an unpinned item rather than
    # a caller passing the wrong shape.
    metadata = getattr(item_or_metadata, "metadata", None)
    if metadata is None and isinstance(item_or_metadata, dict):
        metadata = (item_or_metadata.get("metadata")
                    if "metadata" in item_or_metadata else item_or_metadata)
    ref = dict((metadata or {}).get(REF_KEY) or {})
    if not ref:
        return {}
    if "asop_id" not in ref and "sop_id" in ref:
        ref["asop_id"] = ref.pop("sop_id")
    return ref


def is_run_container(row: dict) -> bool:
    """Whether closing this row is the plane's business or a person's.

    A run's parent bead and a nested step's bead are containers: they hold
    steps and finish when those steps do (§5.5). An ordinary goal filed by a
    planner is NOT — nobody said its children are the whole of it, and closing
    it because they happened to finish would be the plane deciding somebody's
    goal was met. The pin is what distinguishes them, and only the plane
    writes a pin.
    """
    return bool((row.get("metadata") or {}).get(REF_KEY))


def run_review(container: dict, children: Sequence[dict], at: str) -> dict:
    """The run-level plan-vs-actual, assembled from the per-step reviews (§6.2).

    Written at the moment the container closes, while every step's own review
    still says what happened in it. Nothing is judged here either: the plane
    records, the adjudicator concludes. `flags` is the union of the steps' —
    a run in which one step's gate disagreed is a run worth reading, and a
    reader should not have to open five children to learn that.
    """
    steps = []
    flags: set[str] = set()
    for child in sorted(children, key=lambda c: (pin_of(c).get("step") or 0, c.get("created_at") or "")):
        meta = child.get("metadata") or {}
        review = meta.get(PLAN_VS_ACTUAL_KEY) or {}
        actual = review.get("actual") or {}
        step_flags = list(review.get("flags") or [])
        flags.update(step_flags)
        steps.append({
            "step": pin_of(child).get("step"),
            "itemId": child.get("id"),
            "name": child.get("title"),
            "landed": child.get("status"),
            "executor": actual.get("executor"),
            "result": child.get("result"),
            "flags": step_flags,
            # Said out loud rather than inferred from an absent key: a step
            # that closed before reviews were written has no review, and
            # "no review" must not read as "nothing to report".
            "reviewed": bool(review),
        })
    meta = container.get("metadata") or {}
    return {
        "generated_at": at,
        "sop_ref": meta.get(REF_KEY),
        "plan": meta.get(PLAN_KEY),
        "run": meta.get(RUN_KEY),
        "steps": steps,
        "flags": sorted(flags),
    }


def finished_containers(rows: Sequence[dict], *, at: str,
                        landed: Optional[dict] = None) -> dict[str, dict]:
    """Every run container in `rows` whose steps are all done. §5.5.

    Returns `{item_id: updates}` — the same shape `_mutate`'s `change` returns,
    so one caller can apply them all inside the write it is already doing.

    **Only DONE closes a container.** `verify_failed` and `awaiting_verify`
    release nothing downstream (§5.2), and a container that closed over a
    parked gate would be a run reported finished while somebody is still
    being asked to look at it. `pending`, `in_progress` and `failed` block it
    for the obvious reason.

    **Containers close bottom-up.** A nested step is a container of the inner
    ASOP's steps and, once closed, counts as done for the container above it
    — so this iterates to a fixed point rather than walking one parent. The
    depth bound makes that terminate in at most three passes; the loop counts
    them anyway, because a cycle in `metadata.parent` is a corrupt store and
    spinning forever inside a write lock is the worst way to find out.

    `landed` carries updates already decided in this same write (the report
    that triggered the check), so the row that just became `done` is seen as
    done rather than as its stored value.
    """
    status_of: dict[str, Any] = {}
    by_id: dict[str, dict] = {}
    children: dict[str, list[dict]] = {}
    for row in rows:
        item_id = row.get("id")
        if not item_id:
            continue
        by_id[item_id] = row
        status_of[item_id] = row.get("status")
        parent = (row.get("metadata") or {}).get(PARENT_KEY)
        if parent and not (row.get("metadata") or {}).get(REPAIRS_KEY):
            children.setdefault(parent, []).append(row)
    for item_id, update in (landed or {}).items():
        if "status" in update:
            status_of[item_id] = getattr(update["status"], "value", update["status"])

    closed: dict[str, dict] = {}
    for _ in range(MAX_DEPTH + 1):
        progressed = False
        for item_id, row in by_id.items():
            if item_id in closed or not is_run_container(row):
                continue
            # A container somebody is holding is not the plane's to close.
            # `ready()` never offers one — it is blocked by its own steps —
            # so a lease here means a caller reached past the queue, and
            # closing under them would take the work away mid-flight.
            if status_of.get(item_id) not in (WorkStatus.PENDING.value, WorkStatus.BLOCKED.value):
                continue
            kids = children.get(item_id) or []
            if not kids:
                continue
            if any(status_of.get(k["id"]) != WorkStatus.DONE.value for k in kids):
                continue
            # The child that landed in THIS write has its review in `landed`,
            # not yet on the stored row — the run-level review is assembled
            # from the per-step ones, so reading the stale row would omit the
            # step whose completion is the reason this is closing at all.
            resolved = []
            for kid in kids:
                update = (landed or {}).get(kid["id"]) or {}
                resolved.append({
                    **kid,
                    "status": status_of.get(kid["id"]),
                    "result": update.get("result", kid.get("result")),
                    "metadata": update.get("metadata", kid.get("metadata")),
                })
            closed[item_id] = {
                "status": WorkStatus.DONE,
                "result": f"every step of this run is done ({len(kids)} step(s))",
                "metadata": {
                    **(row.get("metadata") or {}),
                    PLAN_VS_ACTUAL_KEY: run_review(row, resolved, at),
                },
            }
            status_of[item_id] = WorkStatus.DONE.value
            progressed = True
        if not progressed:
            return closed
    raise WorkError(
        "the parent chain loops: closing finished runs did not reach a fixed "
        f"point within {MAX_DEPTH + 1} passes. Refusing to spin inside a write "
        "lock — repair metadata.parent first."
    )


def plan_vs_actual(item: "WorkItem", *, reported: "WorkStatus", landed: "WorkStatus",
                   result: Optional[str], attempt: int, record: Optional[dict],
                   failures: int, at: str) -> dict:
    """The review, written at the moment of completion while the context exists.

    Plan is the procedure's own words as pinned at instantiate (`sop_plan`);
    actual is what the plane recorded of the execution. Side by side, with
    nothing judged: the plane does not know whether a divergence was the
    procedure's fault or the executor's — that is the adjudicator's call, and
    this record is the evidence they read. Written every time, not only on
    divergence, because "the plan and the outcome agreed" is itself the
    observation `outcomes_by_version` needs.
    """
    meta = item.metadata or {}
    actual: dict = {
        "reported": reported.value,
        "landed": landed.value,
        "executor": item.leased_by,
        "attempt": attempt,
        "result": result,
        "verify_failures": failures,
        "filed_at": item.created_at,
        "reported_at": at,
    }
    if record:
        actual["attestation"] = {
            k: record.get(k) for k in ("check", "exit_status", "environment", "at", "submitted_by")
        }
    gate = item.verify or {}
    return {
        "generated_at": at,
        "sop_ref": meta.get("sop_ref"),
        "plan": meta.get(PLAN_KEY),
        "gate": {"kind": gate.get("kind"), "check": gate.get("check")} if gate else None,
        "actual": actual,
        # What the reader should look at first. Computed, not judged.
        "flags": sorted(
            f for f, on in (
                # Parking is not a verdict; only a gate that said no disagreed.
                ("gate_disagreed", landed is WorkStatus.VERIFY_FAILED and reported is WorkStatus.DONE),
                ("retried", failures > 0),
                ("failed", landed is WorkStatus.FAILED),
                ("awaiting_verdict", landed is WorkStatus.AWAITING_VERIFY),
            ) if on
        ),
    }


# --------------------------------------------------------------------------- #
# The third gate outcome: could not evaluate (spec v3.6 §3.3, §5.4)
#
# A deterministic check that could not judge the work — the gate's declared
# `cannot_evaluate_exit`, or an exit 0 that ran fewer than `min_cases` — is not
# a check that judged it wrong. The item still lands VERIFY_FAILED, so nothing
# downstream is released (`releases_blockers` is DONE only), but:
#
#   * `verify_failures` is NOT incremented: the repair budget counts the
#     executor's failures, and this is not one;
#   * `verify_retry.decision` is "re-run", never "fix" or "escalate";
#   * the item carries `metadata.verify_cannot_evaluate` = {pending, count, last};
#   * while `pending`, the item is offered by `ready()` and accepted by
#     `claim()` again — the spec's "re-filed". The claim advances
#     `lease_attempt` exactly as any claim does, because that is the fence
#     (§5.6: "the lease attempt increments, because that is fencing; §5.4's
#     budget does not"), so a report on the old attempt is still refused.
#
# The next gate result of any other kind clears `pending` and keeps the count.
# A dedicated status for this is the cleaner long-term shape and is documented,
# with its cost, in docs/roadmap.md ("A dedicated cannot_evaluate status").
# --------------------------------------------------------------------------- #

CANNOT_EVALUATE_KEY = "verify_cannot_evaluate"
RERUN_DECISION = "re-run"

try:  # asop-spec 0.6.0
    from asop.gates import gate_outcome as _gate_outcome_of
except ImportError:  # 0.4.x / 0.5.x: the third outcome does not exist
    _gate_outcome_of = None


def cannot_evaluate(gate: Optional[dict], record: Optional[dict]) -> bool:
    """Does this one attestation say the deterministic check could not judge?

    Classified by the contract's own `gate_outcome`, over the rung this record
    answers (a staged gate's rung is a single check with the gate's fields)."""
    if _gate_outcome_of is None or not gate or not record or gate.get("kind") != "deterministic":
        return False
    if gate.get("cannot_evaluate_exit") is None and gate.get("min_cases") is None:
        return False
    rung = {k: v for k, v in gate.items() if k != "checks"}
    rung["check"] = record.get("check") or gate.get("check")
    single = {k: v for k, v in record.items() if k != "stage"}
    return _gate_outcome_of(rung, [single]) == "cannot_evaluate"


def rerun_pending(item: "WorkItem") -> bool:
    """A VERIFY_FAILED item whose latest gate result was could-not-evaluate,
    and which is therefore offered for a re-run rather than held for a fix."""
    if item.status is not WorkStatus.VERIFY_FAILED:
        return False
    record = (item.metadata or {}).get(CANNOT_EVALUATE_KEY)
    return isinstance(record, dict) and bool(record.get("pending"))


def _note_cannot_evaluate(metadata: dict, record: dict, failures: int, at: str) -> None:
    previous = metadata.get(CANNOT_EVALUATE_KEY)
    if not isinstance(previous, dict):
        previous = {}
    metadata[CANNOT_EVALUATE_KEY] = {
        "pending": True,
        "count": int(previous.get("count") or 0) + 1,
        "last": {k: record.get(k) for k in ("check", "exit_status", "cases_run", "environment", "at", "submitted_by")
                 if record.get(k) is not None},
        "reason": "the check could not judge the work; it is re-run, and not charged",
    }
    metadata["verify_retry"] = {
        "failures": failures,
        "decision": RERUN_DECISION,
        "outcome": "cannot_evaluate",
        "decided_at": at,
    }
    metadata["verify_parked_at"] = at


def _settle_cannot_evaluate(metadata: dict) -> None:
    """Any other gate result ends a pending re-run; the count is history."""
    record = metadata.get(CANNOT_EVALUATE_KEY)
    if isinstance(record, dict) and record.get("pending"):
        metadata[CANNOT_EVALUATE_KEY] = {**record, "pending": False}


def lease_started_at(item: "WorkItem") -> Optional[datetime]:
    """When the CURRENT lease was taken: the claim recorded for its attempt."""
    for entry in reversed((item.metadata or {}).get("claims") or []):
        if isinstance(entry, dict) and entry.get("attempt") == item.lease_attempt:
            return _parse(entry.get("at"))
    return None


def self_verifying_gate(gate: Optional[dict], assigned_agent: Optional[str]) -> Optional[Refusal]:
    """The refusal for a human gate whose verifier is the party doing the work.

    The separation check would refuse this person's verdict when it came, so
    the gate could only ever resolve on its clock — configured-looking, and
    unanswerable. Refused at filing, like every other gate that would quietly
    do nothing (DECIDE-L3 #5).

    A function rather than an inline check because two places must apply it
    BEFORE anything is written: `build_item` for one item, and
    `SopLibrary.run`'s planning pass for a whole run. Applied only at the
    queue, a run was refused at its second step after its parent and first
    step were already filed — and those went on to be pulled and completed.
    """
    if not gate or gate.get("kind") != "human" or not assigned_agent:
        return None
    if gate.get("verifier") != assigned_agent:
        return None
    return Refusal(
        code=gates.GATE_INVALID,
        message=(
            f"the human gate names {assigned_agent!r} as verifier and the item is "
            f"assigned to {assigned_agent!r} — the one party a human gate exists to exclude"
        ),
        remediation=(
            "Name somebody else as verifier, or assign the work to somebody else. "
            "A person may not sign off their own step; the plane would refuse the "
            "verdict, and the gate would resolve on its clock with nobody having looked."
        ),
    )


def _id_list(name: str, value: object) -> list[str]:
    """Refuse anything but a list of non-empty strings for an id-list field.

    `blocked_by` and `requires` arrive straight off a JSON payload. A bare
    string is refused rather than split into characters, and a non-string
    element is refused rather than stored: an unhashable one used to land on
    disk and make every later `ready()` raise, for every worker.
    """
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise Refusal(
            code="invalid_request",
            message=f"{name} must be a list of strings, got {type(value).__name__}",
            remediation=f"Send {name} as a JSON array of strings, e.g. [\"w-1234abcd\"].",
            http_status=400,
        )
    bad = [v for v in value if not isinstance(v, str) or not v]
    if bad:
        raise Refusal(
            code="invalid_request",
            message=f"{name} must contain only non-empty strings; got {bad[:3]!r}",
            remediation=f"Send {name} as a JSON array of non-empty strings.",
            http_status=400,
        )
    return list(value)


def build_item(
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
    """Derive the natural key, validate the gate, and return the new item.

    `by_plane` is how the routing pass files a vehicle — it is the one writer
    entitled to the reserved metadata keys and the `verify:` key namespace. It
    is a Python keyword argument and never a wire field: no transport reads it
    off a payload, so a caller cannot ask for it.

    Shared by both `create` implementations on purpose. There are two write
    paths for storage reasons and there is exactly one rule for what a new item
    IS — and a validation that lives in each of them separately is a validation
    that will hold in one and not the other, silently, on whichever backend the
    next deployment happens to use. Everything here refuses BEFORE any store is
    touched, so a refused create leaves the store byte-identical.
    """
    if not by_plane:
        reject_reserved(metadata, natural_key)
    gate = gates.validate_gate(verify) if verify is not None else None
    refusal = self_verifying_gate(gate, assigned_agent)
    if refusal is not None:
        raise refusal
    return WorkItem(
        id=f"w-{uuid.uuid4().hex[:8]}",
        title=title,
        requires=_id_list("requires", requires),
        blocked_by=_id_list("blocked_by", blocked_by),
        assigned_agent=assigned_agent,
        natural_key=derive_natural_key(
            explicit=natural_key,
            source=source,
            source_id=source_id,
            kind=kind,
            subject=subject,
            period=period,
        ),
        metadata={**dict(metadata or {}), **({FILED_BY_KEY: filed_by} if filed_by else {})},
        verify=gate,
    )


def _answer_invalid(message: str) -> Refusal:
    return Refusal(code="answer_invalid", message=message,
                   remediation="Correct the field and send it again; nothing was stored.",
                   http_status=400)


def answered_with(item: "WorkItem", actor: str, key: Optional[str]) -> bool:
    """Whether `actor` already recorded an answer on `item` under `key`."""
    return key is not None and [actor, key] in ((item.metadata or {}).get("answer_keys") or [])


def revised_with(item: "WorkItem", actor: str, key: Optional[str]) -> bool:
    """Whether `actor` already applied a revision of `item` under `key`."""
    return key is not None and [actor, key] in ((item.metadata or {}).get("text_keys") or [])


def text_version(item: "WorkItem") -> int:
    """The version of an item's title and description: 1 as filed, +1 per revision."""
    return int((item.metadata or {}).get("text_version") or 1)


def _revision_invalid(message: str) -> Refusal:
    return Refusal(code="revision_invalid", message=message,
                   remediation="Correct the field and send it again; nothing was stored.",
                   http_status=400)


def _option_labels(item: "WorkItem") -> set:
    """The labels an answer may name: a decision item's options, as stored and as
    the views show them (flattened and capped)."""
    from agentco import views  # views imports this module

    if not views.is_decision(item):
        return set()
    raw = (item.metadata or {}).get("options")
    stored = {o.get("label") for o in raw if isinstance(o, dict)} if isinstance(raw, list) else set()
    shown = {o["label"] for o in views._options(raw)}
    return {label for label in stored | shown if isinstance(label, str) and label}


class Queue:
    """A JSONL work store with an advisory lock around every mutation."""

    #: Set by whoever builds the plane, exactly as `SopLibrary.announce` is and
    #: for the same reason: the announcement belongs to the OPERATION, not to
    #: the transport that carried it. HTTP, MCP, the outbox and the in-process
    #: core all file work, and a feed that only heard about it over one of them
    #: would make the same act mean different things by route.
    announce: Optional[Callable[[str, str, dict], None]] = None

    #: ADR 0008 §8 B1: whether a named human must answer by signed envelope
    #: (`agentco.envelope.required_for`). Wired beside `announce` from the same
    #: registry; None, as in a bare queue, keeps the unsigned path open.
    envelope_required_for: Optional[Callable[[str], bool]] = None

    #: A write the plane performed rather than a person. `create` takes no
    #: actor — a filer is not modelled — so `WorkFiled` is the plane observing
    #: its own queue, which is what `events.PLANE_ACTOR` is reserved for, and
    #: it keeps a queue write out of the adoption counts that measure people.
    PLANE_ACTOR = "agentco"

    def _announced_filed(self, item: "WorkItem") -> None:
        """Put a filed item on the feed. Never fails the write it announces."""
        if self.announce is None:
            return
        try:
            self.announce("WorkFiled", self.PLANE_ACTOR, {
                "itemId": item.id,
                "title": item.title,
                "requires": list(item.requires or ()),
                "assignedAgent": item.assigned_agent,
                # Empty means claimable now. A step of a run arrives blocked on
                # its predecessors, and a subscriber reads this to tell the
                # difference without pulling the queue to find out.
                "blockedBy": list(item.blocked_by or ()),
            })
        except Exception as exc:  # noqa: BLE001
            print(
                f"agentco: WorkFiled for {item.id!r} was NOT announced on the "
                f"feed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )

    #: actor -> the party accountable for it. Set by whoever builds the plane,
    #: from the key table. Left empty here, and an actor absent from it is its
    #: own party — which is the behaviour before ownership existed, so a
    #: deployment that declares nothing is unchanged.
    #:
    #: A CALLABLE rather than a dict, because the key table is edited while the
    #: process runs: an offboarding that took effect on the next request for
    #: authentication and on the next RESTART for separation would be an
    #: offboarding with two different answers.
    owners: Optional[Callable[[], Mapping[str, str]]] = None

    def party_of(self, actor: Optional[str]) -> Optional[str]:
        """Who answers for `actor` — itself, unless the table names somebody.

        This is the unit the separation check compares. Comparing ACTORS lets
        one person's two agents be executor and verifier of the same work, which
        satisfies the letter of "not the same actor" while an agent grades its
        owner's homework — and at two or three agents per person that is the
        ordinary case, not a corner one.
        """
        if actor is None or self.owners is None:
            return actor
        try:
            return self.owners().get(actor, actor)
        except Exception as exc:  # noqa: BLE001 - fail CLOSED. Falling back to
            # the actor would compare actors where parties are meant, which is
            # weaker than the rule it replaces and turns owner separation off
            # without a word whenever the key table is malformed.
            raise Refusal(
                code="owner_table_unreadable",
                message=(
                    f"cannot tell who answers for {actor!r}: the key table that names "
                    f"owners could not be read ({type(exc).__name__}: {exc})"
                ),
                remediation=(
                    "Repair the key table (AGENTCO_REGISTRY_KEYS) so it parses; owner "
                    "separation is refused rather than skipped while it is broken."
                ),
                http_status=503,
            ) from exc

    def __init__(self, path: Path | str = "work.jsonl", verifiers: Optional[Sequence[str]] = None,
                 humans: Optional[Sequence[str]] = None,
                 adjudicators: Optional[Sequence[str]] = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.declare(verifiers=verifiers, humans=humans, adjudicators=adjudicators)
        # Raw BYTES, not str — a line that failed to decode has no faithful
        # string form. Read by a health check, and carried through every
        # write so a quarantined line is preserved rather than deleted.
        self.quarantined: list[bytes] = []

    def declare(self, *, verifiers: Optional[Sequence[str]] = None,
                humans: Optional[Sequence[str]] = None,
                adjudicators: Optional[Sequence[str]] = None) -> None:
        """Every operator declaration this queue reads, set in ONE place.

        `SqlQueue` opens a database instead of a file and so does not call
        `__init__` above. A declaration added there and forgotten here is
        absent on one backend only, and surfaces as an `AttributeError` from
        inside the code that was supposed to enforce it — not as a refusal,
        and not on the backend most tests run first. That happened twice
        (`humans`/`adjudicators` here, `actors` on the library) before the
        declarations moved into a method both constructors call.

        Every parameter is keyword-only, and `tests/test_asop_v3.py` reads
        this signature to assert each one is present on every backend — so
        adding a declaration here extends that test without anybody
        remembering to.

        `verifiers` (`ASOP_VERIFIERS`): declared, the `verify` capability
        is bound to these identities on every claim and every verdict.
        Undeclared, no route may answer a judged or human gate (only a
        declared human may — `policy.may_verify`), while claiming a vehicle
        stays self-asserted; the status report says which.

        `humans` (`AGENTCO_HUMANS`): the same declaration the revision policy
        reads, and half of who may adjudicate.

        `adjudicators` (`AGENTCO_ADJUDICATORS`): the opt-in that lets a ROUTE
        judge a divergence. See `policy` for why this one fails closed and
        the other two do not.
        """
        self.verifiers: frozenset[str] = (
            frozenset(verifiers) if verifiers is not None else policy.verifiers_from_env()
        )
        self.humans: frozenset[str] = (
            frozenset(humans) if humans is not None else policy.humans_from_env()
        )
        self.adjudicators: frozenset[str] = (
            frozenset(adjudicators) if adjudicators is not None
            else policy.adjudicators_from_env()
        )
        # Run ownership (agentco/ownership.py): this hub's id, and which actors
        # speak for which external store. Re-set by `create_app` when injected.
        from agentco import ownership
        from agentco.memory import resolve_hub_id

        self.hub_id: str = resolve_hub_id()
        self.stores: dict = ownership.stores_from_env()
        self.lease_max_age: int = lease_max_age_from_env()

    # -- storage ---------------------------------------------------------

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Exclusive advisory lock, held for read-modify-write as one unit.

        The lock file is separate from the data file so that the atomic
        `os.replace` below cannot swap the inode out from under a held lock.
        """
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+") as handle:
            lock_exclusive(handle)
            try:
                yield
            finally:
                unlock(handle)

    def _read_raw(self) -> tuple[list[dict], list[bytes]]:
        """`(parseable rows, quarantined raw lines)`. One bad line costs one row.

        **Read BYTES and decode per line.** Decoding the whole file at once puts
        `UnicodeDecodeError` outside the per-line handler — and it is a
        `ValueError`, not a `JSONDecodeError`, so it escapes and every single
        read of the store fails. One stray byte from a truncated write or a
        mis-encoded external tool then costs the entire queue, which is the
        opposite of what quarantining is for.

        The same reasoning covers the other two ways a line can be unusable: a
        newer writer's unknown status value (`ValueError` out of the enum) and a
        row missing a required field (`TypeError` out of the constructor). All
        three are caught here, at the line, because the boundary has to be the
        line or it is not a boundary.

        Quarantined lines are returned as **raw bytes** rather than decoded
        text: a line that failed to decode has no faithful string form, and
        re-encoding a guess at it is how the original bytes get lost on the
        next write.
        """
        pairs, quarantined = self._scan()
        self.quarantined = quarantined
        return [row for row, _ in pairs], quarantined

    def _scan(self) -> tuple[list[tuple[dict, Optional[bytes]]], list[bytes]]:
        """`_read_raw`, with each parseable row paired with the bytes it came from.

        The pairing is what lets `_read_all` quarantine a row it cannot MODEL
        as the exact line that was read, rather than as `json.dumps` of the
        parsed dict (which re-encodes, e.g. `ensure_ascii` rewrites `café`).
        A backend with no line of bytes to point at pairs each row with `None`
        (see `SqlQueue._scan`) and its unmodellable rows are simply not listed.
        """
        if not self.path.exists():
            return [], []
        pairs: list[tuple[dict, Optional[bytes]]] = []
        quarantined: list[bytes] = []
        for raw_line in self.path.read_bytes().split(b"\n"):
            if not raw_line.strip():
                continue
            try:
                parsed = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                quarantined.append(raw_line)
                continue
            if isinstance(parsed, dict) and "id" in parsed:
                pairs.append((parsed, raw_line))
            else:
                quarantined.append(raw_line)
        return pairs, quarantined

    def _read_all(self) -> list[WorkItem]:
        """Rows this version can model. A row it cannot is quarantined, not fatal.

        `WorkItem.from_json` raises `ValueError` on a status this version does
        not know and `TypeError` on a row missing a required field — both of
        which a NEWER writer can legitimately produce. Letting either escape
        would mean a forward-compatible store bricks an older reader, so they
        land in the same quarantine as a corrupt line.
        """
        pairs, quarantined = self._scan()
        items, unmodellable = self._model_rows(pairs)
        # The exact bytes read, in file order. These rows are ALSO in the row
        # list every write path carries through (`_read_raw`), so a caller must
        # never hand this attribute AND those rows to `_write_all` together —
        # none does; the write paths take the corrupt-line list from
        # `_read_raw`, which does not include these.
        self.quarantined = quarantined + unmodellable
        return items

    @staticmethod
    def _model_rows(
        pairs: list[tuple[dict, Optional[bytes]]],
    ) -> tuple[list[WorkItem], list[bytes]]:
        """`(items this version can model, raw lines of the rows it cannot)`."""
        items: list[WorkItem] = []
        unmodellable: list[bytes] = []
        for row, raw_line in pairs:
            try:
                items.append(WorkItem.from_json(json.dumps(row)))
            except (ValueError, TypeError):
                if raw_line is not None:
                    unmodellable.append(raw_line)
        return items, unmodellable

    def _write_all(self, rows: list[dict], quarantined: Sequence[bytes] = ()) -> None:
        """Atomic whole-file replace, CARRYING QUARANTINED LINES THROUGH VERBATIM.

        Same directory so the rename stays on one filesystem and is therefore
        atomic; fsync before the rename so a crash cannot leave a truncated file
        where a complete one used to be.

        The `quarantined` argument is the half that was missing, and its absence
        turned "quarantine" into deletion: `_read_raw` withheld the bad lines
        from the row list, and the next ordinary write — a claim, a create,
        anything — then persisted only the rows and erased them from disk. The
        docstring promised a corrupt line "must not vanish either" while the
        code removed it on the next mutation.

        They are written back as the exact bytes that were read, appended after
        the good rows. Not re-encoded, because a line that failed to decode has
        no faithful string form; and not interleaved at their original offsets,
        because a byte sequence that is not a line cannot be given a position
        among lines. Preserving the bytes is the promise; preserving the order
        was never one.
        """
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                for row in rows:
                    handle.write(json.dumps(row, sort_keys=True).encode("utf-8") + b"\n")
                for line in quarantined:
                    handle.write(line + b"\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _merge(self, raw_rows: list[dict], item: WorkItem) -> list[dict]:
        """Write `item` back over its raw row, PRESERVING unknown columns.

        The round trip through the dataclass drops any field this version does
        not know about. Merging over the raw dict instead means a column added
        by a newer writer survives an older reader's update — the alternative is
        silent data loss that only shows up as "the field I added keeps
        disappearing".
        """
        updated = json.loads(item.to_json())
        out = []
        for row in raw_rows:
            if row.get("id") == item.id:
                merged = dict(row)
                merged.update(updated)
                out.append(merged)
            else:
                out.append(row)
        return out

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
        """Create one item. A duplicate natural key is a LOUD no-op.

        Returns the EXISTING item when the key is already present, and says so
        on stderr naming the key, the suppressed title and the holder's id.
        Silence was never an option: a suppressed duplicate nobody announces is
        indistinguishable from a create that worked, and the caller goes on to
        reference an id that is not theirs.

        Returning rather than raising is deliberate — every ingest path already
        wanted exactly this and hand-rolled it before there was one rule.

        `verify` is the gate, and it is validated HERE — before the lock, before
        the duplicate check, before anything is written. A malformed gate must
        never reach storage: the failure mode of a gate that cannot be executed
        is not an error at execution time, it is a check that silently does
        nothing while the item reports green. `agentco/gates.py` holds the rules
        and the refusals.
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

        with self._locked():
            raw_rows, quarantined = self._read_raw()
            if key:
                for row in raw_rows:
                    if natural_key_of(row) == key:
                        try:
                            existing = WorkItem.from_json(json.dumps(row))
                        except (ValueError, TypeError) as exc:
                            # The other half of the same boundary. I fixed
                            # `_mutate` and wrote a commit message claiming both
                            # write paths; this one was left raising a bare
                            # enum error, so filing ANY item whose natural key
                            # matched an unmodellable row failed with an
                            # exception about a status value — and duplicate
                            # suppression stopped working, which is the one
                            # thing the key exists to do.
                            raise WorkError(
                                f"cannot suppress a duplicate of {key!r}: the "
                                f"existing row is not readable by this version "
                                f"({type(exc).__name__}: {exc}). The row is "
                                f"preserved on disk. Creating a second item "
                                f"under the same key would be worse than "
                                f"refusing — upgrade, or repair the row."
                            ) from exc
                        print(
                            f"[work] DUPLICATE-SUPPRESSED key={key!r} "
                            f"title={title!r} held-by={existing.id}",
                            file=sys.stderr,
                        )
                        existing.metadata = dict(existing.metadata or {})
                        existing.metadata["natural_key_conflict"] = True
                        return existing
            by_id = {row.get("id"): row for row in raw_rows}
            blocked_parent = enforce_decomposition(
                item,
                lookup=by_id.get,
                count_children=lambda pid: sum(1 for r in raw_rows if is_child_row(r, pid)),
            )
            if blocked_parent is not None:
                # The parent cannot close while this child is open. Written in
                # the same lock as the child, so there is no instant in which
                # the child exists and the parent is claimable past it.
                parent_row = by_id[blocked_parent]
                parent_row["blocked_by"] = sorted(set(parent_row.get("blocked_by") or []) | {item.id})
                parent_row["updated_at"] = _iso(_now())
            raw_rows.append(json.loads(item.to_json()))
            self._write_all(raw_rows, quarantined)
        self._announced_filed(item)
        return item

    def _ready_candidates(self) -> tuple[list["WorkItem"], set[str]]:
        """The items `ready()` must consider, and the ids that count as done.

        A hook, because the two backends have genuinely different answers. The
        JSONL store has no index and one file, so reading it whole IS the query
        — there is nothing cheaper to do. A SQL store can ask for the working
        set and leave the history where it is, which matters because the cost of
        the naive answer grows with everything the queue has EVER processed
        rather than with what is live: measured on Postgres, a full scan is
        ~16us per row, so 1.7ms at a hundred items, 33ms at two thousand, and a
        queue that has run for a year is paying for that year on every poll.

        `done` is deliberately not "every done item" — `unmet_blockers` only
        ever tests membership for an item's OWN blockers, so the ids that
        nothing depends on cannot change any answer. Returning them would be
        work done to be discarded.
        """
        # The done set comes from the RAW rows, as `claim()` computes it:
        # `_read_all` drops a row this version cannot model, and a finished
        # blocker whose row carries something unmodellable would otherwise
        # never count as done — `ready()` would hide its dependents while
        # `claim()` accepted them. `status` is a plain string on the raw dict.
        pairs, quarantined = self._scan()
        done = {r["id"] for r, _ in pairs if releases_blockers(r.get("status", ""))}
        self.quarantined = quarantined
        return self._model_rows(pairs)[0], done

    # -- reading ---------------------------------------------------------

    def get(self, item_id: str) -> Optional[WorkItem]:
        for item in self._read_all():
            if item.id == item_id:
                return item
        return None

    def list(self, status: Optional[WorkStatus] = None) -> list[WorkItem]:
        items = self._read_all()
        return [i for i in items if status is None or i.status == status] if items else []

    def ready(
        self,
        agent: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> list[WorkItem]:
        """Claimable right now: pending, unblocked, and not under a live lease.

        Capability is deliberately **not** filtered here. Visibility is not the
        gate — the enforcement lives in `claim()`, inside the lock. A queue that
        hides work a node cannot run is a queue where nobody notices a lane has
        stopped, because the work it was doing is no longer visible to anyone.
        """
        at = now or _now()
        items, done = self._ready_candidates()
        out = []
        for item in items:
            # PENDING, or IN_PROGRESS whose lease has lapsed — the same set
            # `claim()` will accept. These two must agree: an item that is
            # claimable but never listed is work no poller ever offers to do,
            # and it strands silently because nothing reports an empty queue as
            # a problem.
            if item.status not in (WorkStatus.PENDING, WorkStatus.IN_PROGRESS) and not rerun_pending(item):
                continue
            if item.status == WorkStatus.IN_PROGRESS and item.lease_active_at(at):
                continue
            if item.unmet_blockers(done):
                continue
            if item.lease_active_at(at):
                continue
            if agent and item.assigned_agent and item.assigned_agent != agent:
                continue
            if agent and self.stores and not self._may_act(item, agent):
                continue
            out.append(item)
        return out

    def ready_assigned(self, belongs: Callable[[str], bool],
                       now: Optional[datetime] = None) -> list[WorkItem]:
        """Ready items ASSIGNED to someone `belongs` accepts; never unassigned ones.

        The partition transport's read (ADR 0008 §8 B2). `ready(agent=X)` also
        returns every unassigned ready item, which a relay must not see, so this
        starts from the unfiltered ready set and keeps only items whose assignee
        the predicate names (and whose run ownership lets that assignee act, as
        `claim()` would).
        """
        return [i for i in self.ready(now=now)
                if i.assigned_agent and belongs(i.assigned_agent) and self._may_act(i, i.assigned_agent)]

    def _may_act(self, item: "WorkItem", agent: str) -> bool:
        """Whether run ownership lets `agent` take `item` (agentco/ownership.py).
        `ready()` and `claim()` must agree, as they do on every other rule."""
        from agentco import ownership

        try:
            ownership.check_actor(self, item, agent, "claim")
        except Refusal:
            return False
        return True

    def release_for_transfer(self, item_id: str, record: dict,
                             former_actors: frozenset) -> Optional["WorkItem"]:
        """What a run transfer does to one open step, in one fenced write.

        * IN_PROGRESS: the lease is voided — back to PENDING, the fence advances,
          `leased_by` cleared — so the holder's report on the old attempt is
          refused like any superseded one;
        * PENDING or IN_PROGRESS and assigned to an actor of the former owner:
          the assignment is released, so the new owner's ordinary routing can
          give it to someone who can still act.
        Anything else (done, awaiting verification, verify_failed) is left as it
        is: completed work and its evidence are kept."""
        def release(item: "WorkItem") -> dict:
            if item.status not in (WorkStatus.PENDING, WorkStatus.IN_PROGRESS):
                return {}
            updates: dict = {}
            note = dict(record)
            if item.status is WorkStatus.IN_PROGRESS and item.leased_by:
                updates.update(status=WorkStatus.PENDING, leased_by=None, lease_expires_at=None,
                               lease_attempt=item.lease_attempt + 1)
                note["voided_lease_of"] = item.leased_by
            if item.assigned_agent and item.assigned_agent in former_actors:
                updates["assigned_agent"] = None
                note["released_assignment_of"] = item.assigned_agent
            if not updates:
                return {}
            updates["metadata"] = {**(item.metadata or {}), "lease_voided": note}
            return updates

        return self._mutate(item_id, release)

    # -- the lease protocol ----------------------------------------------

    def _run_cascade(self, rows: list[dict], landed: dict) -> dict:
        """The §5.5 close, as a `_mutate` cascade.

        Three write paths can be the one that lands a step's last `done`: a
        report with no gate or a passing one (`report_result`), a verifier's
        verdict (`verify_approve`/`attest`), and a park clock resolving `pass`
        (`resolve_by_default`). All three go through here, because a run that
        closed on one route and not the others would make "is this run
        finished" depend on which way its last step was answered.
        """
        return finished_containers(rows, at=_iso(_now()), landed=landed)

    def _mutate(self, item_id: str, change: Callable[[WorkItem], dict],
                cascade: Optional[Callable[[list[dict], dict], dict]] = None) -> Optional[WorkItem]:
        """Read-modify-write under one lock. `change` may raise to abort.

        A raising `change` leaves the store byte-identical, which is what makes
        the CAS and the fence safe to express as ordinary exceptions.

        `cascade` is how a mutation reaches items OTHER than its target inside
        the same write: it receives every raw row plus the target's own
        updates, and returns `{item_id: updates}` for the rest. It exists for
        exactly one caller — closing a run's container when its last step
        lands (§5.5) — and it is a parameter rather than a second method
        because the fenced CAS above it has to stay the single copy it is.
        """
        with self._locked():
            raw_rows, quarantined = self._read_raw()
            target = None
            for row in raw_rows:
                if row.get("id") == item_id:
                    try:
                        target = WorkItem.from_json(json.dumps(row))
                    except (ValueError, TypeError) as exc:
                        # `_read_all` tolerates this row; the write paths did
                        # not, so the quarantine boundary held on read and
                        # leaked on write. A row this version cannot model is
                        # not a row it may act on — refuse, naming the row, so
                        # the caller learns the store is ahead of them rather
                        # than getting a bare type error from inside a lock.
                        raise WorkError(
                            f"cannot act on {item_id}: its stored row is not "
                            f"readable by this version ({type(exc).__name__}: "
                            f"{exc}). The row is preserved on disk. Upgrade, or "
                            f"repair the row — this version must not overwrite "
                            f"a record it cannot understand."
                        ) from exc
                    break
            if target is None:
                return None
            updates = change(target)  # may raise; nothing written yet
            for key, value in updates.items():
                setattr(target, key, value)
            target.updated_at = _iso(_now())
            rows = self._merge(raw_rows, target)
            for other_id, other_updates in (cascade(rows, {item_id: updates}) if cascade else {}).items():
                for row in rows:
                    if row.get("id") != other_id:
                        continue
                    for key, value in other_updates.items():
                        row[key] = getattr(value, "value", value)
                    row["updated_at"] = _iso(_now())
            self._write_all(rows, quarantined)
            return target

    def claim(
        self,
        item_id: str,
        agent: str,
        ttl_seconds: int = DEFAULT_LEASE_TTL_S,
        capabilities: Optional[Sequence[str]] = None,
        now: Optional[datetime] = None,
    ) -> Optional[WorkItem]:
        """Compare-and-set claim. Returns the leased item, or `None` if it lost.

        Succeeds only if, at the instant the lock is held, the item is PENDING
        and free. On success the lease is taken: `leased_by` set,
        `lease_attempt` bumped, `lease_expires_at` = now + ttl.

        `None` is not an error — it is the answer a polling worker is asking
        for. The reason still goes to stderr, because a claimant that keeps
        losing is the first symptom of two workers wrongly sharing a lane, and
        that must not be invisible.

        **The capability gate fails closed.** `capabilities=None` means "this
        worker declares nothing", identical to `[]` — it does not mean "skip
        the check". Any other reading would make the safe default the insecure
        one, and every not-yet-updated caller a hole. Items with no `requires`
        are unaffected: nothing is required, so nothing can be missing.
        """
        from agentco import ownership
        from agentco import payload as pl

        # The same rule `renew` applies: positive, finite, and never longer than
        # one lease may live. Clamped rather than refused at the top, because a
        # caller asking for "a long time" wants the longest lease it may have.
        ttl_seconds = pl.int_value("ttlSeconds", ttl_seconds, lo=1, code="bad_ttl")
        ttl_seconds = min(ttl_seconds, self.lease_max_age)
        owned = None
        if self.stores:
            current = self.get(item_id)
            if current is not None:
                owned = ownership.check_actor(self, current, agent, "claim")
        at = now or _now()
        held, unbound = policy.bind_capabilities(agent, capabilities, self.verifiers)
        # From the RAW rows, not from `_read_all()`. `_read_all` drops any row
        # this version cannot model — a newer writer's unknown status value, a
        # missing field — and a dropped row is invisible to `done_ids`. So a
        # blocker that IS finished, whose row happens to carry something
        # unmodellable, never counted as done and its dependents became
        # permanently unclaimable, told to "finish those first" about work
        # already complete.
        #
        # Neither of the two fixes that produced this was wrong on its own:
        # tolerating unknown rows keeps an older reader working against a newer
        # store, and deriving blockedness removed a cache that never
        # invalidated. They compose into a defect neither has alone, which is
        # the kind only a fresh pass over changed code finds.
        #
        # `status` is a plain string on the raw dict and stays legible even when
        # a different field in the same row does not, so this needs no
        # modelling at all.
        raw_rows, _ = self._read_raw()
        done_ids = {r["id"] for r in raw_rows if releases_blockers(r.get("status", ""))}

        def cas(item: WorkItem) -> dict:
            # Capability BEFORE the CAS checks, on purpose: given a permanent
            # problem and a transient one, report the permanent one. "This
            # worker can never run this" is more actionable than "someone else
            # holds it right now", which may also be true.
            missing = [r for r in item.requires if r not in held]
            if missing:
                if unbound and policy.VERIFY_CAPABILITY in missing:
                    raise CapabilityError(
                        f"cannot claim {item_id} for {agent!r}: it requires "
                        f"{policy.VERIFY_CAPABILITY!r}, which this worker declares — but "
                        f"the operator has bound that capability to "
                        f"{sorted(self.verifiers)} and {agent!r} is not among them. "
                        f"Declaring the word is not being the verifier. Add the actor to "
                        f"{policy.VERIFIERS_ENV_VAR}, or route the gate to one who is."
                    )
                raise CapabilityError(
                    f"cannot claim {item_id} for {agent!r}: it requires "
                    f"{', '.join(item.requires)} but this worker declares "
                    f"{', '.join(sorted(held)) or '(none)'} — missing "
                    f"{', '.join(missing)}. Run it on a worker that declares "
                    f"those capabilities, or fix the item's requires. "
                    f"Retrying here cannot help."
                )
            # WHO IT IS FOR is not WHO IS DOING IT. `assigned_agent` is a
            # routing decision made when the item was filed; `leased_by` is who
            # holds it right now. `claim()` checked neither and then overwrote
            # the first with the claimant — so a targeted assignment could be
            # taken by anyone, and the record of who it was meant for was
            # destroyed in the same write that took it. Afterwards nothing
            # anywhere could answer "who was this for?", which makes a misroute
            # undetectable rather than merely possible.
            if item.assigned_agent and item.assigned_agent != agent:
                raise BlockedError(
                    f"cannot claim {item_id} for {agent!r}: it is assigned to "
                    f"{item.assigned_agent!r}. `ready()` does not offer it to you, "
                    f"so this id came from somewhere that does not know about "
                    f"assignment. Retrying cannot help — claim it as "
                    f"{item.assigned_agent!r}, or re-file it unassigned."
                )
            unmet = item.unmet_blockers(done_ids)
            if unmet:
                # `ready()` filtered these out and `claim()` did not look at all,
                # so a caller holding an id from anywhere else could start work
                # whose prerequisites had not happened. The two must agree, or
                # "ready" is advice rather than a contract.
                raise BlockedError(
                    f"cannot claim {item_id} for {agent!r}: it is blocked by "
                    f"{', '.join(unmet)}, which {'is' if len(unmet) == 1 else 'are'} "
                    f"not done. Finish those first — this is not contention and "
                    f"retrying now cannot help."
                )
            if item.lease_active_at(at):
                raise LeaseError(
                    f"cannot claim {item_id} for {agent!r}: held by "
                    f"{item.leased_by!r} until {item.lease_expires_at} "
                    f"(attempt {item.lease_attempt})"
                )
            # PENDING, or IN_PROGRESS under a lease that has lapsed. The second
            # case is what makes expiry SELF-HEALING: an abandoned item becomes
            # claimable the moment its lease dies, whether or not a reaper has
            # run. Requiring the reaper would make it load-bearing — and a
            # queue whose recovery depends on a cron job that quietly stopped
            # is a queue that stalls with no error anywhere. `reap_expired_leases`
            # is still worth running, for the visible state transition; it is an
            # optimisation, not a correctness requirement.
            claimable = (WorkStatus.PENDING, WorkStatus.IN_PROGRESS)
            # A could-not-evaluate item is re-filed, not held: it is claimable
            # again, and the claim below advances the fence like any other.
            if item.status not in claimable and not rerun_pending(item):
                # The two verify states are not terminal, and saying so would
                # send the reader looking for a finished item. They are settled
                # against a gate: the work is claimed complete and only the
                # gate's answer moves it, so a worker cannot pick it back up.
                because = (
                    "which is awaiting its verification gate"
                    if item.status is WorkStatus.AWAITING_VERIFY
                    else "whose verification gate said no — its own gate has to "
                    "pass, and a fix belongs in a separate item"
                    if item.status is WorkStatus.VERIFY_FAILED
                    else "which is terminal"
                )
                raise LeaseError(
                    f"cannot claim {item_id} for {agent!r}: status is "
                    f"{item.status.value}, {because}"
                )
            # Every claim leaves a mark no later event removes. `leased_by` is
            # cleared by a report or a reap, and `lease_attempt` is advanced by
            # things that are not claims — so neither answers "did anybody ever
            # hold this", which is what the verifier-presence report asks of a
            # routing vehicle. Bounded: a poller re-claiming one item a thousand
            # times is not a thousand facts.
            history = list((item.metadata or {}).get("claims") or [])[-19:]
            history.append({"agent": agent, "attempt": item.lease_attempt + 1, "at": _iso(at)})
            stamped = {**(item.metadata or {}), "claims": history}
            if owned is not None:
                # The ownership epoch this lease was taken under: a report after
                # a transfer is refused on it (`ownership.check_epoch`).
                stamped[ownership.OWNER_EPOCH_KEY] = owned["epoch"]
                stamped[ownership.STAMP_BASE_KEY] = 0
            return {
                "status": WorkStatus.IN_PROGRESS,
                "metadata": stamped,
                # `assigned_agent` is deliberately NOT written here. Taking work
                # is not the same act as being assigned it, and overwriting the
                # routing decision with the claimant erased the only record that
                # could show a misroute after the fact.
                "leased_by": agent,
                "lease_attempt": item.lease_attempt + 1,
                "lease_expires_at": _iso(at + timedelta(seconds=ttl_seconds)),
            }

        try:
            return self._mutate(item_id, cas)
        except BlockedError as exc:
            print(f"[work] claim REFUSED (blocked): {exc}", file=sys.stderr)
            raise
        except CapabilityError as exc:
            # Louder than a lost race, and it propagates. The check raised
            # before anything was written, so the store is byte-identical.
            print(f"[work] claim REFUSED (capability): {exc}", file=sys.stderr)
            raise
        except LeaseError as exc:
            print(f"[work] claim refused: {exc}", file=sys.stderr)
            return None

    # -- gates -----------------------------------------------------------

    @staticmethod
    def _answered_status(
        gate: dict, metadata: dict, record: dict, generation: int = 0
    ) -> Optional[WorkStatus]:
        """The status this evidence answers the gate with, or None if it fails it.

        A single-check gate is answered by its one record. A staged gate is
        answered only when every rung is present and passing (ASOP.md §2.2);
        until then a passing rung parks rather than completes. Mutates
        `metadata` to fold the rung in, the way the rest of this path does.
        """
        if gate.get("checks"):
            stages, outstanding = _ladder_outstanding(gate, metadata, record, generation)
            metadata[STAGES_KEY] = stages
            if not outstanding:
                return WorkStatus.DONE
            return WorkStatus.AWAITING_VERIFY if gates.attestation_passes(record) else None
        return WorkStatus.DONE if gates.attestation_passes(record) else None

    def _gate_outcome(
        self,
        item: WorkItem,
        reported: WorkStatus,
        *,
        attestation: Optional[dict],
        submitted_by: Optional[str],
        metadata: dict,
        now: Optional[datetime] = None,
    ) -> tuple[WorkStatus, Optional[dict], int]:
        """Where a reported outcome meets the gate. Mutates `metadata` in place.

        `now` is the clock every stamp here reads — the park clock a gate
        starts, and the moment a retry decision was taken. Injectable for the
        same reason `claim` and `sweep_park_clocks` take one: a test that
        stamps the start from the wall clock and checks expiry against a
        synthetic one is comparing two clocks and calling it a bug when they
        drift (two cross-vendor reviews, 2026-09-04). Production passes
        nothing and gets the wall clock.

        Returns the status the report actually lands as, the evidence to store,
        and the failure count. Called from inside `fence`, so every refusal here
        aborts the write with the store byte-identical — a gate that rejects a
        report must not have moved the item first.
        """
        failures = item.verify_failures

        if reported is WorkStatus.FAILED:
            if attestation is not None:
                raise Refusal(
                    code=gates.ATTESTATION_INVALID,
                    message=(
                        f"an attestation was offered while reporting {item.id} "
                        f"FAILED"
                    ),
                    remediation=(
                        "Report the failure on its own. An attestation is "
                        "evidence that the work is correct; it has nothing to "
                        "say about a worker reporting that it is not."
                    ),
                )
            return WorkStatus.FAILED, item.attestation, failures

        if not item.is_gated:
            if attestation is not None:
                raise Refusal(
                    code=gates.ATTESTATION_INVALID,
                    message=f"{item.id} declares no gate, so there is nothing to attest to",
                    remediation=(
                        "File the item with a `verify` gate if its completion "
                        "needs evidence. Accepting evidence against no gate "
                        "would let an item look verified when nothing was ever "
                        "required of it."
                    ),
                )
            return WorkStatus.DONE, None, failures

        gate = item.verify or {}
        if gate.get("kind") != "deterministic":
            if attestation is not None:
                raise Refusal(
                    code=gates.ATTESTATION_INVALID,
                    message=(
                        f"{item.id} has a {gate.get('kind')!r} gate, which the "
                        f"executor may not satisfy itself"
                    ),
                    remediation=(
                        "Report completion without an attestation; the item "
                        "parks as awaiting_verify and the check is routed to a "
                        "party other than the executor. That separation is the "
                        "entire difference between a judged gate and a "
                        "deterministic one."
                    ),
                )
            metadata["verify_parked_at"] = _iso(now or _now())
            return WorkStatus.AWAITING_VERIFY, item.attestation, failures

        if attestation is None:
            raise Refusal(
                code=gates.ATTESTATION_REQUIRED,
                message=(
                    f"{item.id} has a deterministic gate ({gate.get('check')!r}) "
                    f"and the report carries no attestation"
                ),
                remediation=(
                    f"Re-run {gate.get('check')!r}, then report again with an "
                    f"attestation naming the check, its exit status, the "
                    f"environment it ran in and when. A completion claim on a "
                    f"gated item is refused without one — silently accepting it "
                    f"would make the gate report green having checked nothing."
                ),
            )

        record = gates.validate_attestation(
            attestation,
            gate=gate,
            submitted_by=submitted_by or "unknown",
        )
        if cannot_evaluate(gate, record):
            _note_cannot_evaluate(metadata, record, failures, _iso(now or _now()))
            return WorkStatus.VERIFY_FAILED, record, failures
        _settle_cannot_evaluate(metadata)
        answered = self._answered_status(gate, metadata, record, failures)
        if answered is WorkStatus.AWAITING_VERIFY:
            # A rung passed and others have not been climbed. Not done, and it
            # must not release anything downstream; it waits for the rest.
            metadata["verify_parked_at"] = _iso(now or _now())
            return answered, record, failures
        if answered is not None:
            return answered, record, failures

        failures += 1
        metadata["verify_retry"] = {
            "failures": failures,
            # The policy, recorded rather than acted on. Spawning a fix item as
            # a side effect of a report would create work nobody asked this call
            # to create; the caller reads the decision and does it.
            "decision": gates.retry_decision(failures),
            "decided_at": _iso(now or _now()),
        }
        # The clock starts here too. A failed gate's re-verify offer used to
        # have no clock at all, so an unclaimed vehicle sat open forever and
        # the digest never saw it (DECIDE-L3 #3).
        metadata["verify_parked_at"] = _iso(now or _now())
        return WorkStatus.VERIFY_FAILED, record, failures

    def attest(
        self,
        item_id: str,
        attestation: dict,
        submitted_by: str,
        capabilities: Optional[Sequence[str]] = None,
        adjudication: Optional[dict] = None,
        now: Optional[datetime] = None,
        epoch: Optional[int] = None,
        idempotency_key: Optional[str] = None,
        verify_attempt: Optional[int] = None,
        envelope: Optional[dict] = None,
    ) -> Optional[WorkItem]:
        """Answer a gate. The only transition out of a verify state.

        **Signed answers (ADR 0008 §3, §8 B1).** `envelope` is passed by
        `agentco.envelope.submit` only, after it checked the signature, and is
        stored on the attestation as the record of who signed what. Once the
        human a gate names has a key enrolled on this hub
        (`envelope_required_for`, wired by whoever builds the plane), an answer
        to that gate WITHOUT one is refused `envelope_required`: the hub holds
        the person's HMAC secret, so an unsigned answer in their name is one
        the hub could have written itself. Until they enrol, the unsigned path
        behaves as before, and its attestation reads as legacy (no envelope).

        **The verify attempt (ADR 0008 §8 S1).** `verify_attempt` is the item's
        `verify_failures` as the attester read it. Present, it must equal the
        current count or the answer is refused `stale` stating it, so a pass typed
        before a fail cannot land after it, even with no transfer for the epoch to
        see. A failing verdict advances it; a lease does not, and neither does a
        could-not-evaluate result (that does not increment `verify_failures`, so
        the same answer is still addressed to the same slot). Absent keeps the
        earlier behaviour, because the spec's attest has no such field. A second
        answer to a gate that already passed is `not_terminal`; a retry with the
        same idempotency key still returns the recorded item.

        **The ownership epoch (ASOP §7.2).** For a step of a run, `epoch` is the
        run's ownership epoch as the attester last read it (`GET /runs/{id}`,
        `owner.epoch`, or the epoch a `not_the_owner` refusal states). A
        mismatch is refused `not_the_owner` with the current epoch, whoever
        sends it, so an answer read before a transfer cannot land after one,
        even when the run was transferred back. Absent means a store that
        predates epochs, which the spec treats as claiming epoch 0: accepted
        until the run's first transfer, refused after it. An item outside a run
        is at epoch 0 (S2): `epoch` absent or 0 is accepted, any other value is
        refused `not_the_owner` stating 0. Checked inside the lock, so it is the
        epoch at the moment of the write.

        **`idempotency_key`** makes a retry after a lost response safe: the
        same key from the same submitter returns the item as it stands, writes
        nothing, and is not judged a second answer. The outbox sends its line
        id, exactly as it does for `report_result`.

        `adjudication` — `{verdict, evidence}` — rides along when the verifier
        is also judging the divergence they saw, and is written by
        `adjudicate()` under the same rules, with the submitter as adjudicator.
        It is validated BEFORE the verdict is applied, so an executor re-running
        a deterministic gate who offers one is refused whole: nothing lands,
        and the remediation says to attest without it. Riding here is what
        puts adjudication on the MCP surface without a thirteenth tool.

        **A verdict displaces the park clock's record of there being none.** An
        item the clock failed and a verifier then passed used to close DONE
        carrying both the attestation and a top-level note reading "no check was
        run", and every reader — including this module's own presence report —
        believed the second. The clock's record moves under `HISTORY_KEY`; it is
        not deleted, because the clock did fire and how long the gate waited
        before somebody answered it is worth keeping.

        **A fix item never substitutes for the work it repairs.** A failed unit
        keeps `VERIFY_FAILED`, and keeps blocking everything downstream, until
        ITS OWN gate runs again and passes — which is this call. Anything else
        lets a green sibling stand in for a red original, and the dependency
        that was waiting on correctness gets released by a different item's
        success.

        The executor this compares against is the lease holder, so the claim
        "cannot be self-asserted" is only as true as the transport's claim path.
        HTTP claims as the signed actor; MCP used to accept an `agent` argument
        and does not any more — a model that could name the executor could name
        one that was not itself. Any future claim path has to hold the same line
        or this check is decoration.

        **The registry (ASOP §5.3, §9; known-issues Finding 4).** A `judged` or
        `human` verdict is accepted only from a declared verifier route or a
        declared human (`policy.may_verify`); anyone else is refused
        `unauthenticated`, 403. An undeclared registry authenticates nobody.
        The park clock never reaches this method, so this cannot make a gate
        resolve on its timer any sooner.

        `capabilities` is the same self-declared routing list `claim` takes, and
        a judged gate refuses a verdict from a node that does not declare
        `verify`. Capabilities are asserted by the caller, so that part is
        **routing hygiene, not authority** — it stops a node answering gates it
        was never set up for. The authority is the registry above plus the
        separation below, both derived from the authenticated actor.

        Without it, though, the capability was decorative: `verifiers` routes a
        vehicle only a declaring node can claim, while the verdict path stayed
        open to anyone holding the item id. Gating the route and not the outcome
        is a queue that looks routed and is not.

        For a `judged` or `human` gate the submitter must not be the party that
        executed the work. That is not a policy preference: a judged gate exists
        precisely because the executor is not entitled to mark its own work
        verified, and a gate that accepts the executor's verdict is a
        deterministic gate with extra ceremony.
        """
        if self.stores:
            from agentco import ownership

            current = self.get(item_id)
            if current is not None:
                ownership.check_actor(self, current, submitted_by, "attest")
        if not isinstance(submitted_by, str) or not submitted_by.strip():
            raise Refusal(
                code=gates.ATTESTATION_INVALID,
                message="attest needs an authenticated submitter and got none",
                remediation=(
                    "The submitter is the actor the transport authenticated. An "
                    "empty one would pass the executor-separation check by never "
                    "equalling anything, which is a verdict from nobody."
                ),
            )
        current = self.get(item_id)
        if current is None:
            return None
        if adjudication is not None:
            if not isinstance(adjudication, dict):
                raise Refusal(
                    code=ADJUDICATION_INVALID,
                    message=f"adjudication must be an object, got {type(adjudication).__name__}",
                    remediation="Send {\"verdict\": \"good\"|\"bad\", \"evidence\": \"...\"}.",
                )
            stray = sorted(set(adjudication) - {"verdict", "evidence"})
            if stray:
                # Refused, not ignored: a rider naming `by` must not be read
                # back as a tag under that name having been recorded.
                raise Refusal(
                    code=ADJUDICATION_INVALID,
                    message=f"adjudication rider carries {stray}; it takes verdict and evidence only",
                    remediation=(
                        "Remove them. The adjudicator is the party submitting this "
                        "attestation — the transport authenticated it — and nothing in "
                        "the rider may say otherwise."
                    ),
                )
            if (current.verify or {}).get("kind") == "deterministic":
                # On a deterministic gate the attester IS an executor the moment
                # the attestation lands, so the rider could only ever be
                # self-adjudication — refused before anything is written, rather
                # than landing the verdict and refusing the tag after.
                raise Refusal(
                    code=ADJUDICATION_SELF,
                    message=(
                        f"{item_id} has a deterministic gate; attesting it makes "
                        f"{submitted_by!r} an executor, so the rider would be "
                        f"self-adjudication"
                    ),
                    remediation=(
                        "Attest without the rider. A deterministic gate's attester "
                        "grades the check, not the divergence; somebody who did not "
                        "run the work adjudicates it separately."
                    ),
                    http_status=403,
                )
            # The queue's OWN declarations, not the environment's. This
            # pre-check exists so a bad rider refuses the whole `attest` call
            # before the verdict lands, and it has to answer the same question
            # the write path answers a moment later in `self.adjudicate` —
            # otherwise a queue declared through `create_app(humans=[...])`
            # with nothing exported would refuse the rider here and accept the
            # identical adjudication there, which is two answers to one
            # question depending on how the caller reached the plane.
            # A retry of a call whose verdict already landed skips it: the item
            # may carry the adjudication from the first attempt (which this
            # check would refuse as `adjudication_exists`), and the retry path
            # below decides whether a rider is still owed (R8).
            retry = bool(idempotency_key) and any(
                prior.get("key") == idempotency_key and prior.get("by") == submitted_by
                for prior in (current.metadata or {}).get(ATTEST_KEYS_KEY) or []
            )
            if not retry:
                adjudication_record(
                    current, adjudication.get("verdict"), adjudication.get("evidence"), submitted_by,
                    humans=self.humans, adjudicators=self.adjudicators,
                )

        def verdict(item: WorkItem) -> dict:
            if item.is_gated and item.status == WorkStatus.DONE:
                # First valid answer wins (ADR 0008 §3.3, §6): the gate already
                # passed, so a different answer finds nothing to answer.
                raise Refusal(
                    code="not_terminal",
                    message=f"{item.id} is already done: its gate passed, so a second answer has no slot",
                    remediation=(
                        "Nothing to do: the first valid answer stands. To record the same answer "
                        "again after a lost response, resend it with its original idempotencyKey."
                    ),
                    http_status=409,
                )
            if not item.is_gated:
                raise Refusal(
                    code=gates.ATTESTATION_INVALID,
                    message=f"{item.id} declares no gate, so there is nothing to verify",
                    remediation=(
                        "Attest only against an item filed with a `verify` "
                        "gate. Its absence means nobody ever required evidence "
                        "of this item, and inventing the requirement after the "
                        "fact would change what its completion meant."
                    ),
                )
            if item.status not in (WorkStatus.AWAITING_VERIFY, WorkStatus.VERIFY_FAILED):
                raise Refusal(
                    code=gates.ATTESTATION_INVALID,
                    message=(
                        f"{item.id} is {item.status.value}, not awaiting or "
                        f"failing verification"
                    ),
                    remediation=(
                        "A gate answers a completion claim. Wait for the item "
                        "to be reported complete; verifying work that has not "
                        "claimed to be finished would record a verdict about an "
                        "execution still in progress."
                    ),
                )

            gate = item.verify or {}
            if gate.get("kind") in ("judged", "human") and not policy.may_verify(
                    submitted_by, verifiers=self.verifiers, humans=self.humans):
                # ASOP §5.3, §9: naming is not authenticating. The transport
                # said who is calling; the operator's declaration says whether
                # that caller may answer this kind of gate at all. Undeclared
                # resolves nobody. The park clock never comes through here, so
                # this cannot make a gate resolve on its timer any sooner.
                raise Refusal(
                    code=UNAUTHENTICATED,
                    message=(
                        f"{item.id} has a {gate.get('kind')!r} gate and {submitted_by!r} "
                        f"is neither a declared verifier nor a declared human"
                    ),
                    remediation=(
                        f"A verdict on a judged or human gate is accepted only from an "
                        f"identity the operator declared: a route in "
                        f"{policy.VERIFIERS_ENV_VAR} (currently: "
                        f"{sorted(self.verifiers) or 'nothing declared'}) or a person in "
                        f"ASOP_HUMANS. Exact spelling, comma-separated. Your credential is "
                        f"fine — do not mint a new key; ask the operator to declare you, "
                        f"or leave the gate to somebody who is declared."
                    ),
                    http_status=403,
                )
            if gate.get("kind") == "judged":
                held, unbound = policy.bind_capabilities(submitted_by, capabilities, self.verifiers)
                if unbound:
                    raise Refusal(
                        code=gates.ATTESTATION_INVALID,
                        message=(
                            f"{item.id} has a judged gate; {submitted_by!r} declares "
                            f"{gates.VERIFY_CAPABILITY!r} but the operator bound it to "
                            f"{sorted(self.verifiers)}"
                        ),
                        remediation=(
                            f"A verdict on a judged gate comes from a declared verifier. "
                            f"Add {submitted_by!r} to {policy.VERIFIERS_ENV_VAR} if they are "
                            f"one; otherwise the gate waits for somebody who is. Declaring "
                            f"the capability was never the authority — this is."
                        ),
                    )
                if gates.VERIFY_CAPABILITY not in held:
                    raise Refusal(
                        code=gates.ATTESTATION_INVALID,
                        message=(
                            f"{item.id} has a judged gate and this caller declares "
                            f"{sorted(held) or '(no capabilities)'}"
                        ),
                        remediation=(
                            f"Declare {gates.VERIFY_CAPABILITY!r} on the node answering "
                            f"judged gates — `AGENTCO_CAPABILITIES={gates.VERIFY_CAPABILITY}` "
                            f"for the MCP surface, or the `capabilities` field over HTTP. "
                            f"The routed vehicle already requires it to be claimed; this "
                            f"is the same rule reaching the verdict."
                        ),
                    )
            executor_now = (item.metadata or {}).get("lease_report", {}).get("reported_by")
            if gate.get("kind") != "deterministic" and not executor_now:
                raise Refusal(
                    code=gates.ATTESTATION_INVALID,
                    message=(
                        f"{item.id} has a {gate.get('kind')!r} gate and no recorded "
                        f"executor, so there is nobody to keep the verifier separate from"
                    ),
                    remediation=(
                        "This item reached a verify state without a lease-holder's "
                        "report — a store written by an earlier version, or a row "
                        "edited by hand. Re-claim and re-report it under a real lease; "
                        "a separation check against nobody is no check."
                    ),
                )
            named = gate.get("verifier")
            if gate.get("kind") == "human" and not named:
                raise Refusal(
                    code=gates.ATTESTATION_INVALID,
                    message=f"{item.id}'s human gate names nobody to answer it",
                    remediation=(
                        "Gates written since the `verifier` field existed cannot be "
                        "stored this way; this one predates it. Revise the item's gate "
                        "to name who signs off before anyone attests — the write "
                        "boundary is not the only boundary."
                    ),
                )
            if (gate.get("kind") == "human" and named and envelope is None
                    and self.envelope_required_for is not None and self.envelope_required_for(named)):
                raise Refusal(
                    code="envelope_required",
                    message=(
                        f"{item.id}'s human gate names {named!r}, who has a signing key on this "
                        f"hub, so an unsigned answer is refused"
                    ),
                    remediation=(
                        "Answer from the person's partition: it signs an asop.answer/1 envelope "
                        "and its transport sends it to POST /answers. An answer the hub could "
                        "have written itself is not the person's answer."
                    ),
                    http_status=403,
                )
            if gate.get("kind") == "human" and named and submitted_by != named:
                raise Refusal(
                    code=gates.ATTESTATION_INVALID,
                    message=(
                        f"{item.id}'s human gate names {named!r} to answer it, and "
                        f"{submitted_by!r} is not that person"
                    ),
                    remediation=(
                        f"Have {named!r} attest, or revise the gate to name whoever "
                        f"should. A human gate exists to put ONE named person's "
                        f"judgement on the work; a verdict from anyone else who is "
                        f"merely not the executor is a judged gate wearing a name."
                    ),
                )
            executor = (item.metadata or {}).get("lease_report", {}).get("reported_by")
            submitting_party, executing_party = self.party_of(submitted_by), self.party_of(executor)

            # A DECLARED HUMAN answering a human gate compares actors.
            # Everything else compares parties.
            #
            # Two questions, not one rule with an exception. A judged gate buys
            # an independent ROUTE, and one party's two agents are one route:
            # fold to the party, or a second agent is a way around the rule
            # rather than a second opinion.
            #
            # A human gate buys a PERSON'S JUDGEMENT on the work, and the person
            # it names is the one most likely to have run the tool that did the
            # work. Folding to the party there refuses precisely the
            # human-in-the-loop case the gate exists for: an owner may not sign
            # off their own agent's step. Found on a live registry where one
            # declared human owns every agent — declaring that ownership
            # honestly would have made every human gate unanswerable, so the
            # honest table and the working registry were mutually exclusive.
            #
            # Narrowed to DECLARED humans on purpose. `AGENTCO_HUMANS` is a
            # deploy-time act by the operator, and it is what separates "a
            # person signs off their tool's work" from "an agent is named as a
            # human and signs off its sibling's". A registry that declares no
            # humans keeps the party comparison exactly as it was — an empty
            # humans list already cost this project one incident (2026-09-07,
            # nobody could satisfy a human gate), and it must not now start
            # silently granting what it used to refuse.
            speaking_as_a_person = (
                gate.get("kind") == "human" and submitted_by in self.humans
            )
            compare = submitted_by == executor if speaking_as_a_person \
                else submitting_party == executing_party
            if gate.get("kind") != "deterministic" and compare and executor is not None:
                same_actor = submitted_by == executor
                raise Refusal(
                    code=gates.ATTESTATION_INVALID,
                    message=(
                        f"{submitted_by!r} executed {item.id} and cannot also "
                        f"verify its {gate.get('kind')!r} gate"
                        if same_actor else
                        f"{submitted_by!r} and {executor!r} both answer to "
                        f"{submitting_party!r}, so one cannot verify the other's "
                        f"work on {item.id}"
                    ),
                    remediation=(
                        "Route this gate to a worker declaring the `verify` "
                        "capability, or to a person. The separation is the "
                        "whole property being bought."
                        if same_actor else
                        "Route it to somebody else's worker, or to a person. Two "
                        "tools run by one party are one party: the check compares "
                        "who answers for an actor, not which actor it is, because "
                        "otherwise a second agent is a way around the rule rather "
                        "than a second opinion."
                    ),
                )

            record = gates.validate_attestation(attestation, gate=gate, submitted_by=submitted_by)
            if envelope is not None:
                # Beside the validated fields, never through the validator: the
                # contract's attestation has no such field (0008 Decision 1 = A).
                record = {**record, "envelope": envelope}
            metadata = dict(item.metadata or {})
            metadata["verify_verdict"] = {
                "verified_by": submitted_by,
                "verified_at": _iso(_now()),
                "passed": gates.attestation_passes(record),
                "re_verify": item.status == WorkStatus.VERIFY_FAILED,
            }
            # An answer supersedes the absence of one. The clock may have failed
            # this gate before anybody looked, and that record must not survive
            # at the top level once somebody has: it says no check was run, and
            # a reader six weeks from now would find it sitting beside the
            # evidence of the check. It is moved rather than dropped — the clock
            # firing happened, and how long this waited before it got a verdict
            # is the whole history of the gate.
            # The same goes for the quarantine and escalation records: each says
            # "nobody had answered as of this moment", and a verdict makes that
            # history. Left in place, the digest went on listing an ANSWERED
            # gate as abandoned, with an age that kept growing — a digest lying.
            for key in (RESOLUTION_KEY, "verify_quarantined", "verify_escalated"):
                superseded = metadata.pop(key, None)
                if superseded is not None:
                    metadata[HISTORY_KEY] = [
                        *(metadata.get(HISTORY_KEY) or []),
                        {"kind": key, **superseded} if isinstance(superseded, dict) else superseded,
                    ]
            review = metadata.get(PLAN_VS_ACTUAL_KEY)
            if isinstance(review, dict):
                # The review was written when the executor reported; the verdict
                # arrives later, from somebody else. It lands beside the actual
                # rather than replacing it, so the adjudicator sees both what
                # the executor claimed and what the verifier found.
                review = {**review, "verdict": {
                    "by": record.get("submitted_by"), "exit_status": record.get("exit_status"),
                    "at": record.get("at"), "passed": gates.attestation_passes(record),
                }}
                metadata[PLAN_VS_ACTUAL_KEY] = review
            if cannot_evaluate(gate, record):
                _note_cannot_evaluate(metadata, record, item.verify_failures, _iso(now or _now()))
                return {
                    "status": WorkStatus.VERIFY_FAILED,
                    "attestation": record,
                    "metadata": metadata,
                }
            _settle_cannot_evaluate(metadata)
            answered = self._answered_status(gate, metadata, record, item.verify_failures)
            if answered is not None:
                metadata.pop("verify_retry", None)
                return {
                    "status": answered,
                    "attestation": record,
                    "metadata": metadata,
                }

            failures = item.verify_failures + 1
            metadata["verify_retry"] = {
                "failures": failures,
                "decision": gates.retry_decision(failures),
                "decided_at": _iso(now or _now()),
            }
            metadata["verify_parked_at"] = _iso(now or _now())  # the re-verify offer's clock starts now
            return {
                "status": WorkStatus.VERIFY_FAILED,
                "attestation": record,
                "verify_failures": failures,
                "metadata": metadata,
            }

        class _AlreadyAttested(Exception):
            """Raised from inside the lock: this key already landed, nothing to write."""

            def __init__(self, item: WorkItem):
                self.item = item

        answer = verdict

        def keyed(item: WorkItem) -> dict:
            # Both INSIDE the lock, before the verdict: a retry racing its own
            # first attempt must find the key, and the epoch must be the one
            # the write lands under, not one read before a transfer.
            if idempotency_key:
                for prior in (item.metadata or {}).get(ATTEST_KEYS_KEY) or []:
                    if prior.get("key") == idempotency_key and prior.get("by") == submitted_by:
                        raise _AlreadyAttested(item)
            from agentco import ownership

            ownership.check_attest_epoch(self, item, epoch)
            if verify_attempt is not None:
                ownership.check_verify_attempt(item, verify_attempt)
            update = answer(item)
            if idempotency_key:
                metadata = dict(update.get("metadata") or item.metadata or {})
                status = update.get("status", item.status)
                metadata[ATTEST_KEYS_KEY] = [
                    *(metadata.get(ATTEST_KEYS_KEY) or []),
                    {"key": idempotency_key, "by": submitted_by, "at": _iso(now or _now()),
                     "status": status.value if isinstance(status, WorkStatus) else status},
                ][-ATTEST_KEYS_KEPT:]
                update["metadata"] = metadata
            return update

        try:
            attested = self._mutate(item_id, keyed, cascade=self._run_cascade)
        except _AlreadyAttested as recorded:
            # The verdict landed on an earlier call, but the rider is a second
            # write and may not have. A retry completes it: the item carries the
            # adjudication or it does not, and `adjudicate` is immutable, so
            # applying only when absent makes a double application impossible.
            if adjudication is None or (recorded.item.metadata or {}).get(ADJUDICATION_KEY):
                return recorded.item
            attested = recorded.item
        if attested is not None and adjudication is not None:
            try:
                return self.adjudicate(
                    item_id, adjudication.get("verdict"), adjudication.get("evidence"),
                    adjudicator=submitted_by,
                )
            except Refusal as exc:
                # Two retries racing: the other one wrote it between our read
                # and our write. Theirs stands; ours was never needed.
                landed = self.get(item_id)
                prior = ((landed.metadata or {}).get(ADJUDICATION_KEY) or {}) if landed else {}
                if exc.code == ADJUDICATION_EXISTS and prior.get("by") == submitted_by:
                    return landed
                raise
        return attested

    def adjudicate(
        self,
        item_id: str,
        verdict: object,
        evidence: object,
        *,
        adjudicator: object,
        idempotency_key: Optional[str] = None,
    ) -> Optional[WorkItem]:
        """Tag a divergence `good` or `bad`, as somebody who did not execute it.

        `idempotency_key` makes a republish safe (R4): the key rides in the
        immutable record, and a retry with the same key from the same
        adjudicator gets the item as recorded instead of `adjudication_exists`.

        The third ASOP property's first record. `good` says the procedure was
        wrong and the deviation feeds its next version; `bad` says the
        execution took a shortcut and the deviation feeds root-cause. Either way
        the tag carries the adjudicator's identity and pointed evidence, and
        **the adjudicator is never the executor** — compared against every
        identity the plane recorded as having executed the item, none of which
        a caller can set. Immutable once written; a disagreement is a dispute
        and escalates rather than overwrites.

        `adjudicator` is the actor the transport authenticated, never a body
        field: HTTP passes the signed actor, MCP the process identity, the
        outbox the drainer's machine credential — which means, as with a judged
        gate, an adjudication relayed from the machine that executed the work
        is refused as self-adjudication. That is the rule working.
        """
        current = self.get(item_id)
        if current is None:
            raw_rows, _ = self._read_raw()
            if any(r.get("id") == item_id for r in raw_rows):
                raise WorkError(
                    f"work item {item_id} exists but its stored row is not "
                    f"readable by this version, so it cannot be adjudicated. "
                    f"The row is preserved on disk. Upgrade, or repair the row."
                )
            return None
        if idempotency_key:
            prior = (current.metadata or {}).get(ADJUDICATION_KEY) or {}
            if prior.get("idempotency_key") == idempotency_key and prior.get("by") == adjudicator:
                return current
        # Validated on the read, and again inside the lock: the first refuses
        # before anything is touched, the second holds if the item moved.
        adjudication_record(current, verdict, evidence, adjudicator,
                            humans=self.humans, adjudicators=self.adjudicators)

        def tag(item: WorkItem) -> dict:
            record = adjudication_record(item, verdict, evidence, adjudicator,
                                         humans=self.humans, adjudicators=self.adjudicators)
            if idempotency_key:
                record["idempotency_key"] = idempotency_key
            metadata = dict(item.metadata or {})
            metadata[ADJUDICATION_KEY] = record
            return {"metadata": metadata}

        return self._mutate(item_id, tag)

    def renew(
        self,
        item_id: str,
        attempt: int,
        agent: str,
        ttl_seconds: int = DEFAULT_LEASE_TTL_S,
        now: Optional[datetime] = None,
    ) -> Optional["WorkItem"]:
        """Extend a held lease — the heartbeat a long step sends (owner decision 10).

        Only for the current fence holder: `agent` must hold the lease, at
        `attempt`. Otherwise it is refused exactly as a report would be — a
        stale fence is `LeaseError` (work_conflict), another holder is
        `not_the_holder`, and a run moved by an administrative transfer is
        `not_the_owner`. A lease that has lapsed but not been reclaimed or
        reaped is still renewable, exactly as it is still reportable (R7).

        A renewal changes ONLY the expiry. It never advances the fence (the
        holder's attempt is still the one its report will carry), never touches
        the repair budget, and emits nothing on the change feed. It is capped at
        `lease_max_age` from the claim that took the lease; a renewal at the cap
        is refused `lease_max_age`.
        """
        at = now or _now()
        from agentco import payload as pl

        ttl_seconds = pl.int_value("ttlSeconds", ttl_seconds, lo=1, code="bad_ttl")
        if self.stores:
            from agentco import ownership

            current = self.get(item_id)
            if current is not None:
                ownership.check_epoch(self, current)
                ownership.check_actor(self, current, agent, "renew")

        def extend(item: "WorkItem") -> dict:
            if item.status is not WorkStatus.IN_PROGRESS or not item.leased_by:
                raise LeaseError(
                    f"cannot renew {item_id}: it is {item.status.value} and holds no lease"
                )
            if item.leased_by != agent:
                raise Refusal(
                    code="not_the_holder",
                    message=f"{agent!r} does not hold the lease on {item_id}; {item.leased_by!r} does",
                    remediation="Only the holder renews its lease. Pull the work if it is free.",
                    http_status=403,
                )
            if item.lease_attempt != attempt:
                raise LeaseError(
                    f"cannot renew {item_id}: attempt {attempt} is superseded by attempt "
                    f"{item.lease_attempt}. The work was taken again; stop, do not write."
                )
            started = lease_started_at(item) or _parse(item.updated_at) or at
            limit = started + timedelta(seconds=self.lease_max_age)
            # The cap first: renewals clamp the expiry to it, so a lease AT the cap
            # has always just expired too, and "expired" would hide the reason.
            if at >= limit:
                raise Refusal(
                    code="lease_max_age",
                    message=(
                        f"the lease on {item_id} was taken at {_iso(started)} and has reached its maximum "
                        f"age of {self.lease_max_age}s ({LEASE_MAX_AGE_ENV_VAR})"
                    ),
                    remediation="Report what is done and re-file the rest; a lease is not renewed forever.",
                    http_status=409,
                )
            # An EXPIRED lease is not refused here. The attempt-number fence is
            # the authority on who may act; expiry only makes the item eligible
            # for reclaim. Until someone reclaims it (which bumps the attempt) or
            # the reaper takes it, the holder of record is still the holder —
            # the same rule `report_result` follows, so a late heartbeat and a
            # late report cannot disagree. Requiring a reaper to have NOT run
            # would make it load-bearing. The cap above still bounds the total.
            renewed: dict[str, Any] = dict((item.metadata or {}).get("lease_renewed") or {})
            if renewed.get("attempt") != item.lease_attempt:
                renewed = {"attempt": item.lease_attempt, "count": 0}
            renewed.update(count=int(renewed.get("count", 0)) + 1, last_at=_iso(at))
            return {
                "lease_expires_at": _iso(min(at + timedelta(seconds=ttl_seconds), limit)),
                "metadata": {**(item.metadata or {}), "lease_renewed": renewed},
            }

        return self._mutate(item_id, extend)

    def report_result(
        self,
        item_id: str,
        attempt: int,
        status: WorkStatus,
        result: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        attestation: Optional[dict] = None,
        submitted_by: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> Optional[WorkItem]:
        """Apply a worker's outcome, fenced on `attempt`.

        A mismatch raises `LeaseError` and writes nothing, so the caller gets a
        non-zero exit rather than a silent no-op. The message says the work was
        *superseded*, not lost, because those prompt different human responses.

        `idempotency_key` makes an honest retry safe. Any lossy transport lets a
        worker apply a result and lose the acknowledgement, and it must be able
        to send the same result again. A repeat of a recorded key returns the
        stored item unchanged.

        The lease is released either way — `leased_by` and `lease_expires_at`
        cleared — while `lease_attempt` is **kept**. The count is the history of
        how many times this item was handed out, and nothing should erase it.

        **On a gated item, DONE is a request, not an outcome.** What it lands as
        is the gate's to decide (`agentco/gates.py`):

          * `deterministic` — the completing process re-ran the check, so an
            attestation must arrive WITH the report. Missing, it is refused:
            that refusal is what buys back the atomicity that folding `attest`
            into this verb would have given, and it is the reason first-class
            verbs cost nothing in integrity
            (`docs/decisions/0002-participation-ladder.md`). Exit 0 lands DONE;
            anything else lands `VERIFY_FAILED`.
          * `judged` / `human` — verification is deliberately not the
            executor's, so the report lands `AWAITING_VERIFY` and an
            attestation offered here is refused rather than accepted from the
            wrong party.

        FAILED needs no gate. A gate answers "is this work correct", and a
        worker reporting its own failure is not making that claim.

        `submitted_by` is the authenticated actor as the transport knows it, and
        when given it must BE the lease holder — the attempt number is readable
        by any actor, so knowing it cannot be what makes a report legitimate. A
        report from a non-holder is refused rather than recorded against the
        holder's name. When absent (in-process callers), the holder is taken as
        the reporter; the holder was authenticated at claim time.

        A report also needs a lease to end. An unclaimed item accepted a report
        at attempt 0, landed `awaiting_verify` with an executor of None, and the
        judged-gate separation check — which compares the verifier against the
        executor — compared against nothing and matched nobody. The party that
        reported could then verify its own report. So: no lease, no report.
        """
        current = self.get(item_id) if self.stores else None
        if current is not None:
            from agentco import ownership

            ownership.check_epoch(self, current)
        if status not in TERMINAL:
            raise Refusal(
                code="not_terminal",
                message=f"{status.value} is not a terminal outcome",
                remediation=(
                    f"Report one of {', '.join(sorted(s.value for s in TERMINAL))}. "
                    "A lease is released by reporting, not by reporting progress."
                ),
                http_status=400,
            )

        current = self.get(item_id)
        if current is None:
            # `get()` reads through `_read_all()`, which DROPS rows this version
            # cannot model — so "not found" and "found but unreadable" arrived
            # here identically, and callers reported the first. `mcp_server`
            # said "no work item X on this queue" about an item that is on the
            # queue, which is a false statement rather than an unhelpful one.
            raw_rows, _ = self._read_raw()
            if any(r.get("id") == item_id for r in raw_rows):
                raise WorkError(
                    f"work item {item_id} exists but its stored row is not "
                    f"readable by this version, so its lease cannot be fenced. "
                    f"The row is preserved on disk. Upgrade, or repair the row."
                )
            return None
        class _AlreadyRecorded(Exception):
            """Raised from inside the lock: the key is on record, nothing to write."""

            def __init__(self, item: WorkItem):
                self.item = item

        def fence(item: WorkItem) -> dict:
            # INSIDE the lock, before the fence. Read outside it, an honest
            # retry racing its own first attempt saw no key yet, reached the
            # fence with a stale attempt, and was refused as superseded — an
            # error for the one caller doing exactly what the key exists to
            # allow (DECIDE-L3 #4). Raising leaves the store byte-identical.
            if idempotency_key:
                prior = (item.metadata or {}).get("lease_report") or {}
                if prior.get("idempotency_key") == idempotency_key:
                    raise _AlreadyRecorded(item)
            carried = (item.metadata or {}).get("verifies")
            if carried:
                # ANY terminal report, not just DONE — the first version guarded
                # DONE alone and a FAILED report closed the vehicle just as well,
                # with routing then owing nothing further. And a parent in
                # `verify_failed` is owed a re-verify vehicle, which is the same
                # vehicle by another attempt; closing it is the same starvation.
                parent = self.get(carried)
                if parent is not None and parent.status in (
                    WorkStatus.AWAITING_VERIFY, WorkStatus.VERIFY_FAILED
                ):
                    raise Refusal(
                        code=gates.ATTESTATION_REQUIRED,
                        message=(
                            f"{item_id} is the vehicle for {carried}, which still "
                            f"needs a verifier — reporting the vehicle {status.value} "
                            f"answers nothing"
                        ),
                        remediation=(
                            f"Attest {carried} with your verdict; the vehicle retires "
                            f"itself once the item moves. A vehicle that could be closed "
                            f"by reporting it is one the executor could close on the "
                            f"way past, and the gate would then resolve on its clock "
                            f"with nobody having looked."
                        ),
                    )
            if item.lease_attempt != attempt:
                raise LeaseError(
                    f"refusing result for {item_id}: reported against lease "
                    f"attempt {attempt}, but the item is on attempt "
                    f"{item.lease_attempt} (holder {item.leased_by!r}). The "
                    f"lease this result came from is no longer current — the "
                    f"work was superseded, not lost."
                )
            if item.leased_by is None:
                raise LeaseError(
                    f"refusing result for {item_id}: nobody holds it. A report ends "
                    f"the lease it was issued under, and there is none — an item "
                    f"that was never claimed (or was reaped) has no executor, and a "
                    f"completion with no executor is one the separation check on a "
                    f"judged gate can never see. Claim it first."
                )
            # Expiry is deliberately NOT checked here: the attempt fence above is
            # the authority, and a lapsed-but-unreclaimed holder is still the
            # holder of record (R7; `renew` follows the same rule).
            if submitted_by is not None and submitted_by != item.leased_by:
                raise LeaseError(
                    f"refusing result for {item_id}: {submitted_by!r} is reporting "
                    f"an item held by {item.leased_by!r}. The fence number is public; "
                    f"the lease is not transferable by knowing it. Only the holder "
                    f"reports, or the recorded executor is somebody who never did "
                    f"the work."
                )
            if item.status in SETTLED:
                extra = (
                    " The only way out of a verify state is the gate answering "
                    "again — see Queue.attest."
                    if item.status in (WorkStatus.AWAITING_VERIFY, WorkStatus.VERIFY_FAILED)
                    else ""
                )
                raise LeaseError(
                    f"refusing result for {item_id}: it is already "
                    f"{item.status.value}. Reporting over a finished item would "
                    f"replace a recorded outcome with a later opinion of it.{extra}"
                )
            metadata = dict(item.metadata or {})
            metadata["lease_report"] = {
                "attempt": attempt,
                "reported_by": item.leased_by,
                "reported_at": _iso(_now()),
                "status": status.value,
                "idempotency_key": idempotency_key,
            }
            landed, record, failures = self._gate_outcome(
                item,
                status,
                attestation=attestation,
                submitted_by=submitted_by or item.leased_by,
                metadata=metadata,
                now=now,
            )
            if metadata.get("sop_ref"):
                # The third property's second record: written at the moment of
                # completion, while the executor and the context still exist —
                # never reconstructed later from a store that has forgotten
                # who held the lease.
                metadata[PLAN_VS_ACTUAL_KEY] = plan_vs_actual(
                    item, reported=status, landed=landed, result=result,
                    attempt=attempt, record=record, failures=failures, at=_iso(_now()),
                )
            return {
                "status": landed,
                "attestation": record,
                "verify_failures": failures,
                "result": result,
                "metadata": metadata,
                "leased_by": None,
                "lease_expires_at": None,
                # THE ATTEMPT ENDS WITH THE LEASE. Without this the reporter
                # still holds a number the fence accepts, so it can report
                # again — and did: a second call at the same attempt overwrote
                # a real result with a later one. Bumping here is not a reset;
                # the counter still only ever climbs.
                "lease_attempt": item.lease_attempt + 1,
            }

        try:
            return self._mutate(item_id, fence, cascade=self._run_cascade)
        except _AlreadyRecorded as recorded:
            return recorded.item

    def annotate(self, item_id: str, metadata: dict, *, by_plane: bool = False) -> Optional[WorkItem]:
        """Merge keys into an item's metadata, changing nothing else.

        Deliberately narrow. It cannot touch status, lease, blockers or the
        gate — a general `update` is how a gate becomes editable by whoever
        holds the item, which is the tautology `attest` refuses one layer up.

        Nor the plane-owned keys, unless the caller IS the plane (`by_plane`,
        a Python keyword argument no transport reads off a payload): an
        `annotate` that could write `lease_report` would erase the recorded
        executor, and one that could write `adjudication` would forge the tag
        — the same holes `create` closes, reopened one method over.
        """
        if not by_plane:
            reject_reserved(metadata)

        def merge(item: WorkItem) -> dict:
            return {"metadata": {**(item.metadata or {}), **metadata}}

        return self._mutate(item_id, merge)

    def retire(self, item_id: str, result: str) -> Optional[WorkItem]:
        """Close an item nobody is working on, without it ever looking worked.

        For routing vehicles that have become moot. `report_result` was the
        wrong tool for this and the reason was invisible until measured: a
        report ENDS a lease, so it advances the fence — and `lease_attempt > 0`
        was how the verifier-presence report decided a vehicle had ever been
        claimed. Retiring vehicles through the report path therefore flipped a
        queue that no verifier had ever touched to "configured", which is the
        exact condition that report exists to catch.

        Refuses anything under a live lease. Somebody holding this item is
        somebody working it, and the routing pass does not get to take work out
        of a verifier's hands because its own view of the queue went stale
        between the read and the write.

        **Refuses a gated item.** This writes DONE directly, so without that
        check it is a second way to reach DONE — the same shape as the harness's
        `_on_step_closed`, which set a parent DONE past whatever gate it carried.
        Measured before the check existed: an unclaimed item with a valid
        `judged` gate retired straight to `done` with `attestation=None`, while
        claim + `report_result(DONE)` on that same gate correctly landed
        `awaiting_verify`.

        Nothing exploited it, because the only caller creates the vehicles it
        retires and does so under a comment reading "NO `verify=` here, ever"
        (`agentco/verifiers.py`). That is an invariant held by a comment at one
        call site rather than by this verb, and it stops holding the moment a
        caller with gated items reaches for retirement — which is exactly what
        narrowing a runtime onto this protocol does. A moot item that carries a
        gate is not retirable: answer the gate, or fail it.
        """

        def close(item: WorkItem) -> dict:
            if item.status in SETTLED:
                raise LeaseError(
                    f"refusing to retire {item_id}: it is already {item.status.value}."
                )
            if item.is_gated:
                raise Refusal(
                    code="gate_pinned",
                    message=(
                        f"refusing to retire {item_id}: it carries a "
                        f"{(item.verify or {}).get('kind')!r} gate."
                    ),
                    remediation=(
                        "Retirement writes DONE directly and would step past the "
                        "gate. Answer it (`attest`) or fail the item "
                        "(`report_result`) — an item whose check never ran must "
                        "not read as done."
                    ),
                    http_status=409,
                )
            if item.lease_active_at(_now()):
                raise LeaseError(
                    f"refusing to retire {item_id}: {item.leased_by!r} holds it until "
                    f"{item.lease_expires_at}. A live lease is somebody working; "
                    f"retiring under them would take the work out of their hands."
                )
            # The fence is NOT advanced. This item was never handed out, and the
            # count of times it was handed out has to stay true.
            return {"status": WorkStatus.DONE, "result": result,
                    "leased_by": None, "lease_expires_at": None}

        return self._mutate(item_id, close)

    def settle(
        self,
        item_id: str,
        outcome: str,
        *,
        by: str,
        assignee: str,
        result: Optional[str] = None,
        until: Optional[str] = None,
    ) -> Optional[WorkItem]:
        """The assignee's own answer to an item that is theirs: done, declined or snoozed.

        For items nobody leases, which is every item filed for a person (ADR 0019).
        `report_result` is the wrong verb for them: it needs a lease, and a person
        never pulls. `assignee` is who the caller read the item as assigned to; it is
        compared again here, under the lock, so a reassignment between the read and
        the write is refused instead of overwritten.

          * `done` lands DONE. The same outcome again is a no-op, so a retry after a
            lost response is safe. A gated item is refused: this would be a second way
            to DONE past its gate, the shape `retire` also refuses.
          * `declined` returns the item to the pool, unassigned and PENDING, and keeps
            who declined and why in `metadata.declined`.
          * `snoozed` records `metadata.snoozed_until` and changes nothing else.

        Anything under a live lease is refused: somebody is working it.
        """
        if outcome not in SETTLE_OUTCOMES:
            raise Refusal(
                code="unknown_outcome",
                message=f"{outcome!r} is not an outcome an assignee may settle with",
                remediation=f"Use one of {', '.join(SETTLE_OUTCOMES)}.",
                http_status=400,
            )
        if outcome == "snoozed" and _parse(until) is None:
            raise Refusal(
                code="snooze_needs_a_time",
                message="a snooze names the time it ends, as an ISO-8601 timestamp",
                remediation="Send `until`, e.g. 2030-01-01T09:00:00+00:00.",
                http_status=400,
            )

        def answer(item: WorkItem) -> dict:
            if item.assigned_agent != assignee:
                raise Refusal(
                    code="not_the_assignee",
                    message=f"{item_id} is no longer assigned to {assignee!r}",
                    remediation="Read the item again; it was reassigned while you were answering.",
                    http_status=409,
                )
            if outcome == "done" and item.status == WorkStatus.DONE:
                return {}
            if item.status in SETTLED:
                raise LeaseError(f"refusing to settle {item_id}: it is already {item.status.value}.")
            if item.lease_active_at(_now()):
                raise LeaseError(
                    f"refusing to settle {item_id}: {item.leased_by!r} holds it until "
                    f"{item.lease_expires_at}. A live lease is somebody working it."
                )
            stamp = _iso(_now())
            metadata = dict(item.metadata or {})
            if outcome == "done":
                if item.is_gated:
                    raise Refusal(
                        code="gate_pinned",
                        message=f"refusing to settle {item_id} as done: it carries a "
                                f"{(item.verify or {}).get('kind')!r} gate.",
                        remediation="Answer the gate (`attest`) instead; an item whose check never ran must not read as done.",
                        http_status=409,
                    )
                metadata.update({"resolved_by": by, "resolved_at": stamp})
                return {"status": WorkStatus.DONE, "result": result, "metadata": metadata,
                        "leased_by": None, "lease_expires_at": None}
            if outcome == "declined":
                metadata["declined"] = [*list(metadata.get("declined") or []),
                                        {"by": by, "at": stamp, "reason": result or ""}]
                return {"status": WorkStatus.PENDING, "assigned_agent": None, "metadata": metadata}
            metadata["snoozed_until"] = until
            return {"metadata": metadata}

        return self._mutate(item_id, answer)

    def answer(
        self,
        item_id: str,
        text: object,
        *,
        by: str,
        assignee: str,
        option: object = None,
        key: Optional[str] = None,
    ) -> Optional[WorkItem]:
        """The assignee writes an answer on an item, which stays as it was.

        Appends `{text, option, by, at}` to `metadata.answers` and stamps
        `metadata.answered_at`. Status, assignee, lease and gate are untouched:
        an answer is something said about the work, never a way to close it.
        `assignee` is who the caller read the item as assigned to, compared
        again under the lock as in `settle`. A settled item is refused as
        `settle` refuses it. `option` names one of a decision item's
        `metadata.options`. A `key` this actor already used on this item
        returns the item unchanged.
        """
        if not isinstance(text, str) or not text.strip() or len(text) > ANSWER_MAX_CHARS:
            raise _answer_invalid(f"'text' must be 1 to {ANSWER_MAX_CHARS} characters")
        if option is not None and not isinstance(option, str):
            raise _answer_invalid("'option' must be the label of one of the item's options")

        class Replayed(Exception):
            def __init__(self, item: WorkItem):
                self.item = item

        def record(item: WorkItem) -> dict:
            if answered_with(item, by, key):
                raise Replayed(item)  # aborts the write: a replay changes nothing
            if item.assigned_agent != assignee:
                raise Refusal(
                    code="not_the_assignee",
                    message=f"{item_id} is no longer assigned to {assignee!r}",
                    remediation="Read the item again; it was reassigned while you were answering.",
                    http_status=409,
                )
            if item.status in SETTLED:
                raise LeaseError(f"refusing to answer {item_id}: it is already {item.status.value}.")
            metadata = dict(item.metadata or {})
            answers = list(metadata.get("answers") or [])
            if len(answers) >= ANSWERS_MAX:
                raise Refusal(
                    code="answers_full",
                    message=f"{item_id} already holds {ANSWERS_MAX} answers",
                    remediation="Settle the item, or file a new one for the next question.",
                    http_status=409,
                )
            if option is not None and option not in _option_labels(item):
                raise _answer_invalid(f"{option!r} is not an option of {item_id}")
            stamp = _iso(_now())
            metadata["answers"] = [*answers, {"text": text, "option": option, "by": by, "at": stamp}]
            metadata["answered_at"] = stamp
            if key is not None:
                metadata["answer_keys"] = [*list(metadata.get("answer_keys") or []), [by, key]]
            return {"metadata": metadata}

        try:
            item = self._mutate(item_id, record)
        except Replayed as replay:
            return replay.item
        if item is not None:
            self._announced_answered(item, by)
        return item

    def _announced_answered(self, item: "WorkItem", by: str) -> None:
        """Say on the feed that an item was answered: a pointer, never the text.

        Runs after the write has committed and never fails it."""
        if self.announce is None:
            return
        try:
            self.announce("WorkAnswered", by, {
                "itemId": item.id,
                "assignedAgent": item.assigned_agent,
                "answeredAt": (item.metadata or {}).get("answered_at"),
            })
        except Exception as exc:  # noqa: BLE001
            print(
                f"agentco: WorkAnswered for {item.id!r} was NOT announced on the "
                f"feed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )

    def revise(
        self,
        item_id: str,
        *,
        by: str,
        title: object = None,
        description: object = None,
        expected_version: object = None,
        key: Optional[str] = None,
    ) -> Optional[WorkItem]:
        """The filer rewrites an open item's title and/or description.

        The description is `metadata.description`, where a filer puts an item's
        body. Only the actor that filed the item may (`metadata.filed_by`, the
        signer the plane stamped): the exact actor, not its party, and an item
        with no recorded filer can be revised by nobody. A settled item is
        refused. Each replaced text is appended to `metadata.text_history` as
        `{version, title, description, replaced_by, replaced_at}`, and
        `metadata.text_version` counts up from 1. Nothing else changes: status,
        assignee, lease, gate and answers stay as they were.

        `expected_version`, when given, must be the current version. Text equal
        to what the item already holds changes nothing. A `key` this actor
        already used on this item returns the item unchanged.
        """
        if title is None and description is None:
            raise _revision_invalid("nothing to revise; send 'title' and/or 'description'")
        if title is not None and (
                not isinstance(title, str) or not title.strip() or len(title) > REVISED_TITLE_MAX_CHARS):
            raise _revision_invalid(f"'title' must be 1 to {REVISED_TITLE_MAX_CHARS} characters")
        if description is not None and (
                not isinstance(description, str) or len(description) > REVISED_DESCRIPTION_MAX_CHARS):
            raise _revision_invalid(
                f"'description' must be a string of at most {REVISED_DESCRIPTION_MAX_CHARS} characters")
        if expected_version is not None and (type(expected_version) is not int or expected_version < 1):
            raise _revision_invalid("'expected_version' must be a positive integer")

        class Unchanged(Exception):
            def __init__(self, item: WorkItem):
                self.item = item

        def rewrite(item: WorkItem) -> dict:
            metadata = dict(item.metadata or {})
            if metadata.get(FILED_BY_KEY) != by:
                raise Refusal(
                    code="not_the_filer",
                    message=f"{by!r} did not file {item_id}",
                    remediation="Sign as the actor that filed the item; nobody else may rewrite it.",
                    http_status=403,
                )
            if revised_with(item, by, key):
                raise Unchanged(item)  # a replay, even after the item has moved on
            if item.status in SETTLED:
                raise LeaseError(f"refusing to revise {item_id}: it is already {item.status.value}.")
            version = text_version(item)
            if expected_version is not None and expected_version != version:
                raise LeaseError(
                    f"{item_id} is at text version {version}, not {expected_version}. "
                    f"Read it again and apply your change to the current version."
                )
            held = metadata.get("description")
            new_title = item.title if title is None else title
            new_description = held if description is None else description
            if (new_title, new_description) == (item.title, held):
                raise Unchanged(item)
            history = list(metadata.get("text_history") or [])
            if len(history) >= REVISIONS_MAX:
                raise Refusal(
                    code="revisions_full",
                    message=f"{item_id} has already been revised {REVISIONS_MAX} times",
                    remediation="Close the item and file a new one.",
                    http_status=409,
                )
            stamp = _iso(_now())
            metadata["text_history"] = [*history, {
                "version": version, "title": item.title, "description": held,
                "replaced_by": by, "replaced_at": stamp,
            }]
            metadata.update({"text_version": version + 1, "text_revised_by": by, "text_revised_at": stamp})
            if description is not None:
                metadata["description"] = description
            if key is not None:
                metadata["text_keys"] = [*list(metadata.get("text_keys") or []), [by, key]]
            return {"title": new_title, "metadata": metadata}

        try:
            item = self._mutate(item_id, rewrite)
        except Unchanged as same:
            return same.item
        if item is not None:
            self._announced_revised(item, by)
        return item

    def _announced_revised(self, item: "WorkItem", by: str) -> None:
        """Say on the feed that an item's text changed: a pointer, never the text.

        Runs after the write has committed and never fails it."""
        if self.announce is None:
            return
        try:
            self.announce("WorkRevised", by, {
                "itemId": item.id,
                "assignedAgent": item.assigned_agent,
                "version": text_version(item),
                "revisedAt": (item.metadata or {}).get("text_revised_at"),
            })
        except Exception as exc:  # noqa: BLE001
            print(
                f"agentco: WorkRevised for {item.id!r} was NOT announced on the "
                f"feed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )

    def resolve_by_default(
        self,
        item_id: str,
        status: WorkStatus,
        resolution: dict,
    ) -> Optional[WorkItem]:
        """Close a gate on the clock rather than on a verdict. Never grants evidence.

        The park clock's only way to move an item, and separate from `attest` on
        purpose: `attest` records that somebody checked, and this records that
        nobody did and the gate said what to do about it. Sharing a path would
        make the two indistinguishable in the store a week later, and "verified"
        would come to mean "either verified or nobody looked".

        So `attestation` is untouched — an item resolved this way keeps whatever
        evidence it genuinely had, which for a parked judged gate is none.

        The record it writes under `RESOLUTION_KEY` is a claim about the LAST
        thing that settled this item, so `attest` moves it into `HISTORY_KEY`
        when a real verdict arrives afterwards. Nothing here has to know that;
        it is stated because the two functions jointly own the meaning of that
        key, and a reader of one of them should not have to find the other.
        """
        if status not in (WorkStatus.DONE, WorkStatus.VERIFY_FAILED):
            raise ValueError(
                f"a park clock resolves to done or verify_failed, got {status.value}"
            )

        def resolve(item: WorkItem) -> dict:
            if item.status is not WorkStatus.AWAITING_VERIFY:
                raise LeaseError(
                    f"refusing to resolve {item_id}: it is {item.status.value}, not "
                    f"awaiting a verdict. The clock runs on parked gates only — "
                    f"anything else has an answer already, and a default must not "
                    f"replace one."
                )
            metadata = {**(item.metadata or {}), RESOLUTION_KEY: resolution}
            updates: dict = {"status": status, "metadata": metadata}
            if status is WorkStatus.VERIFY_FAILED:
                updates["verify_failures"] = item.verify_failures + 1
                metadata["verify_retry"] = {
                    "failures": item.verify_failures + 1,
                    "decision": gates.retry_decision(item.verify_failures + 1),
                    "decided_at": _iso(_now()),
                }
                # The re-verify offer's clock starts when the park clock fired —
                # the sweep's own time, not this process's wall clock.
                metadata["verify_parked_at"] = resolution.get("resolved_at") or _iso(_now())
            return updates

        return self._mutate(item_id, resolve, cascade=self._run_cascade)

    def close_finished_runs(self, *, dry_run: bool = False) -> list[str]:
        """REPAIR ONLY: close run containers stranded with every step done.

        There is no closing logic here — it calls `finished_containers`, the
        same function the report path cascades through, and applies what that
        returns. A second implementation would be a second answer to "is this
        run finished", and the two would drift on the day somebody fixed one.

        It exists for the runs that finished BEFORE the cascade shipped, and
        as a backstop for the one crash window the cascade cannot cover: the
        child's write commits, the process dies, and the container never hears
        about it. Both are the same state and both are repaired the same way.

        Each close is its own transaction rather than one big one. A repair
        sweep that half-succeeded should leave the containers it did close
        closed — there is nothing to roll back to that is better than partial
        progress here, and the operation is idempotent.
        """
        rows, _ = self._read_raw()
        closes = finished_containers(rows, at=_iso(_now()))
        if dry_run:
            return sorted(closes)
        closed: list[str] = []
        for item_id, updates in closes.items():
            if self._mutate(item_id, lambda _item, u=updates: dict(u)) is not None:
                closed.append(item_id)
        return sorted(closed)

    def reap_expired_leases(self, now: Optional[datetime] = None) -> list[WorkItem]:
        """Return in-progress items whose lease has expired to the ready set.

        **Expiry does not fail the item.** A failure is a claim about the work;
        an expired lease is a claim about the *worker*, and conflating them
        burns a retry and files an incident about work that was never even
        attempted. The item goes back to PENDING and its attempt is ADVANCED —
        revoking the lease revokes the number with it, which is what fences out
        a late report from the holder just reaped. An earlier version of this
        docstring claimed the counter was left intact and did the fencing; it
        was left intact and it fenced nothing, because only a subsequent claim
        advanced it.
        """
        at = now or _now()
        reaped: list[WorkItem] = []
        for item in self.list(WorkStatus.IN_PROGRESS):
            if item.lease_active_at(at) or not item.leased_by:
                continue

            def release(target: WorkItem) -> dict:
                # RE-CHECK INSIDE THE LOCK. The candidate list above was read
                # outside it, so between the snapshot and this write another
                # worker may have legitimately claimed the item. Writing
                # unconditionally revoked a LIVE lease: that worker's completed
                # work was discarded and the item ran twice.
                if target.lease_active_at(at):
                    raise LeaseError("lease went live between the scan and the write")
                if target.status != WorkStatus.IN_PROGRESS:
                    raise LeaseError("no longer in progress")
                return {
                    "status": WorkStatus.PENDING,
                    "leased_by": None,
                    "lease_expires_at": None,
                    # Same rule as a terminal report: revoking the lease must
                    # revoke the attempt. The docstring claimed the counter
                    # "is what makes the next report from the old holder get
                    # fenced out" — it was not, because only a SUBSEQUENT claim
                    # bumped it, so a reaped worker's late report was accepted
                    # by an item nobody held.
                    "lease_attempt": target.lease_attempt + 1,
                }

            try:
                updated = self._mutate(item.id, release)
            except LeaseError:
                # Lost the race, which is a normal answer for a sweeper: the
                # item is someone else's now and nothing needs doing.
                continue
            if updated:
                reaped.append(updated)
        return reaped
