"""Conformance — one semantic core, three transports, identical results.

The plane has one meaning and three ways to reach it: the HTTP surface, the MCP
tool surface, and the outbox a drainer relays. Two write paths were accepted in
`docs/decisions/0002-participation-ladder.md` with one condition: they must stay
semantically identical, and a suite — not a habit — is what makes that
checkable. This module is that suite.

The method is deliberately dumb. A **scenario** is a script of steps — an actor,
a verb, arguments — with no transport in it. It is run once with every step
performed by the in-process core (the queue, the library, the registry
functions), and once per transport with every step that transport *carries*
performed through it and the rest through the core. After each run the world is
photographed: every work item, every procedure version, every event on the
feed, with generated identifiers replaced by the labels the script gave them.
The photographs must match, and so must the outcome of every step — success,
or a refusal with the same code. Anything reachable one way and not another is
a difference this module names, by scenario, step and transport.

What it does not do: judge behaviour. Whether the core is *right* is the job of
the unit tests. This asks only whether each transport is the core.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from agentco import auth, db, events, leases, policy, snapshots
from agentco.errors import Refusal
from agentco.outbox import PUSH_VERBS, Outbox, drain, registry_publisher
from agentco.pgadapter import is_postgres_target
from agentco.publish import Registry, RegistryError
from agentco.refusals import classify
from agentco.sop import SopLibrary
from agentco.work import CapabilityError, Queue, parse_terminal_status, unknown_item

TRANSPORTS = ("http", "mcp", "mcp-remote", "outbox")

#: Everything the plane reads from the environment to find a store or a
#: registry. `run_scenario` and the CLI's budget probe pin all of them to
#: "unset" so a run can only ever touch the temporary stores it was built on —
#: the second party on P5.V ran `conform` with AGENTCO_DB set and watched it
#: write 29 items into the operator's live database, then found the budget
#: probe doing the same after the scenarios were fixed. The pin is per call
#: site, so a new site that opens a store must wrap itself the same way.
#:
#: 🛑 **A variable read under two spellings must be pinned under both.** The
#: `AGENTCO_*` → `ASOP_*` rename left the canonical names off this tuple, so
#: they were never unset — and `policy._declared()` prefers the canonical name
#: over the legacy one, which meant an operator with `ASOP_VERIFIERS` exported
#: had their real registry silently displace the scenario's. Measured with
#: `ASOP_HUMANS=alice ASOP_VERIFIERS=carol ASOP_ADJUDICATORS=alice`, three
#: scenarios turned a refusal into an acceptance: `verifier-binding/mcp`
#: (carol attest), `judged-gate/mcp` (carol adjudicate), `procedure/mcp`
#: (alice sop_revise). Only `*/mcp`, because `World` hands the registries to
#: `Queue`/`create_app` explicitly and only the MCP handlers resolve policy
#: from the environment. `tests/test_conformance_isolation.py` holds both
#: halves of that check.
STORE_ENV_VARS = (
    "AGENTCO_DB", "AGENTCO_REGISTRY_DB", "AGENTCO_WORK_STORE", "AGENTCO_SOP_STORE",
    "AGENTCO_REGISTRY_URL", "AGENTCO_SECRET", "AGENTCO_REGISTRY_KEYS", "AGENTCO_ACTOR",
    "AGENTCO_CAPABILITIES", "AGENTCO_HUMANS", "AGENTCO_VERIFIERS", "AGENTCO_PROTECTED_TAGS",
    "AGENTCO_ADJUDICATORS",
    "AGENTCO_OUTBOX", "AGENTCO_AGENT_LABEL", "AGENTCO_REGISTRY_OPERATOR",
    # The canonical spellings of the four renamed registry declarations. These
    # are what `_declared()` reads FIRST, so leaving them out was the whole of
    # the hole above.
    "ASOP_HUMANS", "ASOP_VERIFIERS", "ASOP_PROTECTED_TAGS", "ASOP_ADJUDICATORS",
    # Snapshot reach, which has no legacy spelling. Measured NOT to change any
    # scenario outcome today — pinned anyway, because these decide what a
    # snapshot may read, and the first scenario that exercises a file-root
    # snapshot should not quietly depend on the operator's own allowlist.
    "ASOP_SNAPSHOT_FILE_ROOTS", "ASOP_SNAPSHOT_HTTP_HOSTS", "ASOP_SNAPSHOT_SCHEMES",
)

#: The verbs a scenario may use. Every transport carries a subset; the core
#: carries all of them, which is what makes the core the reference.
VERBS = (
    "claim_scope", "release_scope", "snapshot",
    "work_create", "work_pull", "work_report", "attest", "adjudicate",
    "sop_create", "sop_revise", "sop_activate", "sop_retire", "sop_run",
    "sop_propose", "sop_outcomes", "run_get", "promote",
)

#: Push verbs the scenarios do not exercise, by decision (see `CARRIES`). The
#: memory verbs: shared memory is outside the 1.0 wire promise (ADR 0011) and is
#: a store the conformance core does not have. `work_answer`: like the other
#: person-side work verbs (`resolve`) it is one HTTP route, not a core verb; it
#: is covered in `tests/test_work_answer.py`. `work_revise`: the same, covered
#: in `tests/test_work_revise.py`.
OUTSIDE_CONFORMANCE: frozenset[str] = frozenset({"memory_create", "memory_revise", "work_answer", "work_revise"})

#: What each transport carries, as the ladder documents it. HTTP carries every
#: verb; MCP the fourteen-tool roster (ADR 0004 option C: `sop_run` and
#: `adjudicate` are the two v3 verbs a harness performs in its own loop;
#: authoring, retiring, reading runs and promoting stay HTTP-only by
#: decision); the outbox the push set. A verb a transport does not carry is performed through the core in that
#: transport's run — the question is not "can the outbox create work" (it
#: cannot, by decision) but "does what it does carry mean the same thing".
CARRIES: dict[str, frozenset[str]] = {
    "core": frozenset(VERBS),
    "http": frozenset(VERBS),
    "mcp": frozenset({
        "claim_scope", "release_scope", "snapshot",
        "work_create", "work_pull", "work_report", "attest", "adjudicate",
        "sop_revise", "sop_activate", "sop_run",
    }),
    # The same tools, proxied to the registry over HTTP: a fourth relay with
    # its own field mapping (`_RemoteBackend`), conformed like the other three.
    "mcp-remote": frozenset({
        "claim_scope", "release_scope", "snapshot",
        "work_create", "work_pull", "work_report", "attest", "adjudicate",
        "sop_revise", "sop_activate", "sop_run",
    }),
    # The two memory verbs are the push verbs outside the suite. The scenarios'
    # core is the work queue plus the SOP library; shared memory is a third
    # store, off by default and outside the 1.0 wire promise (ADR 0011), and
    # conforming it would mean growing the core and `photograph()` first. It is
    # covered end to end in `tests/test_outbox_memory.py`, and
    # `OUTSIDE_CONFORMANCE` is pinned there so the carve-out cannot grow quietly.
    "outbox": frozenset(PUSH_VERBS) - OUTSIDE_CONFORMANCE,
}

#: Arguments a transport's schema cannot express at all, per verb. A step that
#: sends one is performed through the core (its outcome then reads `via:
#: core`), exactly as a verb the transport does not carry. The one entry:
#: MCP's `sop_run` has no gate parameter — a filer cannot author a step's gate
#: there by construction (ASOP v3 §2.2), where HTTP refuses it by name.
UNEXPRESSIBLE: dict[str, dict[str, frozenset[str]]] = {
    "mcp": {"sop_run": frozenset({"verify"})},
    "mcp-remote": {"sop_run": frozenset({"verify"})},
}

KEYS = {
    "alice": "alice-secret",      # executes
    "bob": "bob-secret",          # verifies
    "carol": "carol-secret",      # reviews, adjudicates, may be declared human
    "operator": "operator-secret",
}


class ConformanceError(Exception):
    """A scenario step could not be performed at all — a harness bug, not a finding."""


class UnresolvedReference(ConformanceError):
    """A step names a label an EARLIER step never produced.

    Not a harness bug and not a crash: it is what a scenario looks like on a
    transport where the producing step refused. Recorded as its own outcome so
    the comparison reports a difference — the whole point of a mutation test
    is that dropping a field from one transport is VISIBLE, and a suite that
    exploded on the follow-up step instead would report a stack trace where a
    finding belongs.
    """


# --------------------------------------------------------------------------- #
# scenarios
# --------------------------------------------------------------------------- #


def step(actor: str, verb: str, save: Optional[str] = None, **args: Any) -> dict:
    """One line of a script. `save` names the identifier the step produces."""
    if verb not in VERBS:
        raise ConformanceError(f"unknown verb {verb!r}")
    return {"actor": actor, "verb": verb, "args": args, "save": save}


JUDGED = {"kind": "judged", "check": "a reviewer reads the diff", "max_park_seconds": 900,
          "on_timeout": "escalate", "escalate_to": "carol"}
DETERMINISTIC = {"kind": "deterministic", "check": "pytest -q", "max_park_seconds": 900,
                 "on_timeout": "fail"}


#: The step bodies the procedure scenarios share. Written once because the
#: point of a scenario is the VERB's behaviour across transports, and four
#: transports diverging on a hand-copied step body would be a finding about
#: nothing.
DEPLOY_ROLES = {"deployer": {"kind": "agent"}}
DEPLOY_STEPS = [
    {"name": "migrate", "role": "deployer", "purpose": "run the migration",
     "gate": {"kind": "deterministic", "check": "migrate --check", "max_park_seconds": 900,
              "on_timeout": "fail"}},
    {"name": "cut over", "role": "deployer", "definition_of_done": "the service answers",
     "gate": {"kind": "deterministic", "check": "curl -fsS /healthz", "max_park_seconds": 900,
              "on_timeout": "fail"}},
]
#: A protected step. `money` freezes it against agents, and its role is human,
#: so its gate must be human too — the record contract enforces that pairing.
PAY_ROLES = {"payer": {"kind": "human"}}
PAY_STEPS = [
    {"name": "pay", "role": "payer", "purpose": "pay", "tags": ["money"],
     "gate": {"kind": "human", "check": "the owner signs off", "verifier": "carol",
              "max_park_seconds": 86400, "on_timeout": "escalate", "escalate_to": "carol"}},
]
DEV_ROLES = {"implementer": {"kind": "agent"}, "validator": {"kind": "agent"}}
EXPORT_ROLES = {"exporter": {"kind": "agent"}}
EXPORT_STEPS = [
    {"name": "export", "role": "exporter", "purpose": "export the ledger",
     "definition_of_done": "matches the fixture",
     "gate": {"kind": "deterministic", "check": "pytest -q", "max_park_seconds": 900,
              "on_timeout": "fail"}},
]


def _with_lesson(steps: list, index: int, lesson: str) -> list:
    out = [dict(s) for s in steps]
    out[index] = {**out[index], "common_mistakes": [lesson]}
    return out


def _repurposed(steps: list, purpose: str) -> list:
    out = [dict(s) for s in steps]
    out[0] = {**out[0], "purpose": purpose}
    return out


def _attestation(check: str, exit_status: int = 0, *, judged: bool = False) -> dict:
    """A well-formed attestation. A judged or human gate also needs a verdict.

    ASOP 0.4 (§5.3) refuses a judged/human attestation without
    `verdict: {passed: bool, reason: nonblank}`; a deterministic one carries
    none, so only the judged scenarios ask for it. `passed` follows the exit
    status here because these scenarios exercise routing, not disagreement.
    """
    record = {"check": check, "exit_status": exit_status, "environment": "conformance",
              "at": "2026-09-02T15:00:00+00:00"}
    if judged:
        record["verdict"] = {"passed": exit_status == 0, "reason": "the reviewer read the diff"}
    return record


DEV_STEPS = [
    {"name": "implement", "role": "implementer", "purpose": "write the code",
     "gate": DETERMINISTIC},
    {"name": "validate", "role": "validator", "purpose": "confirm it answers the requirement",
     "gate": JUDGED},
]


SCENARIOS: dict[str, dict] = {
    "scope": {
        "steps": [
            step("alice", "claim_scope", save="lease", repo="org/repo", prefixes=["src/api"], intent="implement"),
            step("bob", "claim_scope", save="lease2", repo="org/repo", prefixes=["src/api/routes"], intent="review"),
            step("alice", "release_scope", lease_uid="@lease"),
            step("bob", "release_scope", lease_uid="lease_nope"),
            step("alice", "snapshot", repo="org/repo", artifact_uri="docs://spec", purpose="reading the spec"),
        ],
    },
    "work": {
        "steps": [
            step("operator", "work_create", save="t1", title="export the ledger"),
            step("alice", "work_pull", save="pull1"),
            step("alice", "work_report", item="@t1", attempt="@pull1.attempt", status="in_progress"),
            step("alice", "work_report", item="@t1", attempt="@pull1.attempt", status="nonsense"),
            step("alice", "work_report", item="w-deadbeef", attempt=1, status="done"),
            step("alice", "work_report", item="@t1", attempt="@pull1.attempt", status="done", result="exported"),
            step("bob", "work_report", item="@t1", attempt="@pull1.attempt", status="done", result="again"),
            step("alice", "work_pull", save="pull2"),
            step("operator", "work_create", save="t2", title="render the report", requires=["gpu"]),
            step("alice", "work_pull", save="pull3", capabilities=[]),
            step("bob", "work_pull", save="pull4", capabilities=["gpu"], ttl_seconds=4321),
        ],
    },
    "judged-gate": {
        # `carol` reviews and adjudicates, so the operator declares her human,
        # and `bob` — the verifying route that relays an adjudication with its
        # attestation — is a declared adjudicator. Undeclared, ASOP v3 §6.1
        # makes nobody one, which is the `adjudicator-binding` scenario below.
        "humans": ["carol"],
        "adjudicators": ["bob"],
        # The verifier registry fails closed (ASOP §5.3, §9): `bob` must be a
        # declared verifier for his verdict to land, and `alice` is declared too
        # so her self-attestation is refused by SEPARATION, not by the registry.
        "verifiers": ["alice", "bob"],
        "steps": [
            step("operator", "work_create", save="g1", title="migrate the schema", verify=JUDGED),
            step("alice", "work_pull", save="pull1", capabilities=[]),
            step("alice", "work_report", item="@g1", attempt="@pull1.attempt", status="done"),
            step("alice", "attest", item="@g1", attestation=_attestation(JUDGED["check"], judged=True), capabilities=["verify"]),
            step("bob", "attest", item="w-deadbeef", attestation=_attestation(JUDGED["check"], judged=True), capabilities=["verify"]),
            step("bob", "attest", item="@g1", attestation=_attestation(JUDGED["check"], judged=True), capabilities=["verify"],
                 adjudication={"verdict": "good", "evidence": "step 2 was redundant"}),
            step("carol", "adjudicate", item="@g1", verdict="bad", evidence="a second opinion"),
            step("carol", "adjudicate", item="w-deadbeef", verdict="bad", evidence="nothing"),
        ],
    },
    "deterministic-gate": {
        "humans": ["carol"],
        "steps": [
            step("operator", "work_create", save="d1", title="run the export", verify=DETERMINISTIC),
            step("alice", "work_pull", save="pull1"),
            step("alice", "work_report", item="@d1", attempt="@pull1.attempt", status="done",
                 attestation=_attestation("pytest -q", 1)),
            step("alice", "attest", item="@d1", attestation=_attestation("pytest -q", 0)),
            step("bob", "attest", item="@d1", attestation=_attestation("pytest -q", 0),
                 adjudication={"verdict": "good", "evidence": "x"}),
        ],
    },
    "adjudication": {
        "humans": ["carol"],
        "steps": [
            step("operator", "work_create", save="a1", title="fix the invoice"),
            step("alice", "work_pull", save="pull1"),
            step("alice", "work_report", item="@a1", attempt="@pull1.attempt", status="done"),
            step("alice", "adjudicate", item="@a1", verdict="good", evidence="my own shortcut"),
            step("carol", "adjudicate", item="@a1", verdict="bad", evidence="skipped the reproduce step"),
            step("bob", "adjudicate", item="@a1", verdict="good", evidence="a second opinion"),
        ],
    },
    "procedure": {
        "humans": ["carol"],
        "steps": [
            step("carol", "sop_create", save="deploy", title="deploy", task_type="deploy",
                 purpose="ship it", roles=DEPLOY_ROLES, steps=DEPLOY_STEPS),
            step("carol", "sop_activate", sop="@deploy", version=1),
            step("alice", "sop_revise", sop="@deploy",
                 changes={"steps": _with_lesson(DEPLOY_STEPS, 0, "ran the migration last")}),
            step("alice", "sop_activate", sop="@deploy", version=2),
            # A provenance pointer (hub 1.1) is accepted on a revision, and a
            # malformed one is refused, the same on every transport.
            step("alice", "sop_revise", sop="@deploy",
                 changes={"purpose": "ship it, from a run", "provenance": {"kind": "run", "ref": "run:w-0001"}}),
            step("alice", "sop_revise", sop="@deploy",
                 changes={"purpose": "ship it", "provenance": {"kind": "run"}}),
            step("carol", "sop_create", save="pay", title="pay the vendor", task_type="payment",
                 purpose="pay", roles=PAY_ROLES, steps=PAY_STEPS),
            step("carol", "sop_activate", sop="@pay", version=1),
            step("alice", "sop_revise", sop="@pay", changes={"steps": _repurposed(PAY_STEPS, "skip approval")}),
            step("carol", "sop_revise", sop="@pay", changes={"steps": _repurposed(PAY_STEPS, "pay, with approval")}),
            step("alice", "sop_activate", sop="@pay", version=2),
            step("carol", "sop_activate", sop="@pay", version=0),
            step("carol", "sop_activate", sop="asop-deadbeef", version=1),
            # Retirement: human-only, refuses new runs, keeps the record.
            step("alice", "sop_retire", sop="@pay"),
            step("carol", "sop_retire", sop="@pay"),
            step("operator", "sop_run", save="r1", sop="@pay",
                 inputs={"invoice": "INV-1"}, bindings={"payer": "carol"}),
            step("carol", "sop_retire", sop="asop-deadbeef"),
        ],
    },
    "run-tree": {
        "humans": ["carol"],
        "steps": [
            step("carol", "sop_create", save="dev", title="develop", task_type="feature",
                 purpose="requirement to verified code", inputs=[{"name": "requirement"}],
                 roles=DEV_ROLES, constraints=[{"distinct": ["implementer", "validator"]}],
                 steps=DEV_STEPS),
            step("carol", "sop_activate", sop="@dev", version=1),
            # The tree: three beads, `after` carried as blocked_by, per-step pins.
            step("operator", "sop_run", save="run1", sop="@dev",
                 inputs={"requirement": "REQ-1"},
                 bindings={"implementer": "alice", "validator": "bob"},
                 metadata={"epic": "release-week"}),
            step("operator", "run_get", run="@run1"),
            step("operator", "sop_outcomes", sop="@dev"),
            # A run of a version that is not there at all.
            step("operator", "sop_run", sop="asop-deadbeef", inputs={}, bindings={}),
        ],
    },
    "run-refusals": {
        "humans": ["carol"],
        "steps": [
            step("carol", "sop_create", save="dev", title="develop", task_type="feature",
                 purpose="requirement to verified code", inputs=[{"name": "requirement"}],
                 roles=DEV_ROLES, constraints=[{"distinct": ["implementer", "validator"]}],
                 steps=DEV_STEPS),
            # A DRAFT cannot be run.
            step("operator", "sop_run", sop="@dev", inputs={"requirement": "REQ-1"},
                 bindings={"implementer": "alice", "validator": "bob"}),
            step("carol", "sop_activate", sop="@dev", version=1),
            # inputs_missing.
            step("operator", "sop_run", sop="@dev", inputs={},
                 bindings={"implementer": "alice", "validator": "bob"}),
            # role_unbound.
            step("operator", "sop_run", sop="@dev", inputs={"requirement": "REQ-1"},
                 bindings={"implementer": "alice"}),
            # constraint_unsatisfiable — one agent cannot fill both sides of a
            # separation of duties, and the plane will not quietly let it.
            step("operator", "sop_run", sop="@dev", inputs={"requirement": "REQ-1"},
                 bindings={"implementer": "alice", "validator": "alice"}),
            # The filer may not author the gate. This is the whole of v3 §2.2.
            step("operator", "sop_run", sop="@dev", inputs={"requirement": "REQ-1"},
                 bindings={"implementer": "alice", "validator": "bob"}, verify=DETERMINISTIC),
        ],
    },
    "nesting": {
        "humans": ["carol"],
        "steps": [
            step("carol", "sop_create", save="dev", title="develop", task_type="feature",
                 purpose="requirement to verified code", inputs=[{"name": "requirement"}],
                 roles=DEV_ROLES, constraints=[{"distinct": ["implementer", "validator"]}],
                 steps=DEV_STEPS),
            step("carol", "sop_activate", sop="@dev", version=1),
            step("carol", "sop_create", save="rel", title="release", task_type="release",
                 purpose="ship a feature", roles={"owner": {"kind": "agent"}},
                 steps=[
                     {"name": "plan", "role": "owner", "purpose": "decide what ships",
                      "gate": DETERMINISTIC},
                     {"name": "develop", "uses": {"asop_id": "@dev", "version": 1}},
                 ]),
            step("carol", "sop_activate", sop="@rel", version=1),
            step("operator", "sop_run", save="run1", sop="@rel",
                 inputs={"requirement": "REQ-1"},
                 bindings={"owner": "carol", "implementer": "alice", "validator": "bob"}),
            step("operator", "run_get", run="@run1"),
        ],
    },
    "promotion": {
        "humans": ["carol"],
        "steps": [
            step("operator", "work_create", save="goal", title="ship the thing",
                 metadata={"task_type": "adhoc"}),
            step("operator", "work_create", save="c1", title="build it",
                 metadata={"parent": "@goal"}, verify=DETERMINISTIC),
            step("alice", "work_pull", save="pull1"),
            step("alice", "work_report", item="@c1", attempt="@pull1.attempt", status="done",
                 attestation=_attestation("pytest -q", 0)),
            step("alice", "work_pull", save="pull2"),
            step("alice", "work_report", item="@goal", attempt="@pull2.attempt", status="done",
                 result="shipped"),
            # Human-only, and refused for an agent whatever it would produce.
            step("alice", "promote", run="@goal", task_type="adhoc"),
            step("carol", "promote", save="drafted", run="@goal", task_type="adhoc"),
            # A DRAFT does not block a second promotion — nobody is following it
            # yet, so there is nothing for a variant to be a variant OF.
            step("carol", "promote", save="drafted2", run="@goal", task_type="adhoc"),
            step("carol", "sop_activate", sop="@drafted", version=1),
            # Activated, it covers `adhoc`, and the path for a variant is a new
            # VERSION rather than a second procedure counting the same work.
            step("carol", "promote", run="@goal", task_type="adhoc"),
            step("carol", "promote", run="w-deadbeef", task_type="adhoc"),
        ],
    },
    "lessons": {
        "humans": ["carol"],
        "steps": [
            step("carol", "sop_create", save="export", title="export", task_type="export",
                 purpose="export the ledger", roles=EXPORT_ROLES,
                 steps=_with_lesson(EXPORT_STEPS, 0, "typed by a person")),
            step("carol", "sop_activate", sop="@export", version=1),
            step("operator", "sop_run", save="r1", sop="@export", inputs={}, bindings={"exporter": "alice"}),
            step("alice", "work_pull", save="pull1"),
            step("alice", "work_report", item="@r1.step1", attempt="@pull1.attempt", status="done",
                 result="skipped the diff", attestation=_attestation("pytest -q", 0)),
            step("carol", "adjudicate", item="@r1.step1", verdict="bad",
                 evidence="skipped the diff and reported done"),
            # Closing the run's parent, which its last step just unblocked.
            step("alice", "work_pull", save="pullp1"),
            step("alice", "work_report", item="@r1", attempt="@pullp1.attempt", status="done",
                 result="run 1 closed"),
            step("operator", "sop_run", save="r2", sop="@export", inputs={}, bindings={"exporter": "alice"}),
            step("alice", "work_pull", save="pull2"),
            step("alice", "work_report", item="@r2.step1", attempt="@pull2.attempt", status="done",
                 attestation=_attestation("pytest -q", 0)),
            step("carol", "adjudicate", item="@r2.step1", verdict="good", evidence="the diff is redundant"),
            # An agent that is neither declared human nor a declared adjudicator
            # may not judge at all — the v3 default (§6.1) fails closed.
            step("bob", "adjudicate", item="@r2.step1", verdict="good", evidence="a second opinion"),
            step("alice", "sop_propose", sop="@export"),
            step("alice", "sop_propose", sop="@export"),
            step("alice", "sop_propose", sop="asop-deadbeef"),
        ],
    },
    "decomposition": {
        "steps": [
            step("operator", "work_create", save="goal", title="the goal"),
            *[step("operator", "work_create", save=f"c{i}", title=f"unit {i}", metadata={"parent": "@goal"})
              for i in range(7)],
            step("operator", "work_create", save="c8", title="one too many", metadata={"parent": "@goal"}),
            step("operator", "work_create", save="fix", title="fix unit 0",
                 metadata={"parent": "@goal", "repairs": "@c0"}),
            step("operator", "work_create", save="orphan", title="loose end", metadata={"parent": "w-deadbeef"}),
        ],
    },
    "adjudicator-binding": {
        # Nobody is declared human; `bob` is a declared ROUTE. That is the
        # opt-in of ASOP v3 §6.1 — declared, never inferred — and `carol`,
        # undeclared, is refused for the same reason the default exists.
        "adjudicators": ["bob"],
        "steps": [
            step("operator", "work_create", save="a1", title="fix the invoice"),
            step("alice", "work_pull", save="pull1"),
            step("alice", "work_report", item="@a1", attempt="@pull1.attempt", status="done"),
            step("carol", "adjudicate", item="@a1", verdict="bad", evidence="undeclared"),
            step("alice", "adjudicate", item="@a1", verdict="good", evidence="my own shortcut"),
            step("bob", "adjudicate", item="@a1", verdict="bad", evidence="skipped the reproduce step"),
        ],
    },
    "verifier-binding": {
        "verifiers": ["bob"],
        "steps": [
            step("operator", "work_create", save="g1", title="review me", verify=JUDGED),
            step("alice", "work_pull", save="pull1"),
            step("alice", "work_report", item="@g1", attempt="@pull1.attempt", status="done"),
            step("carol", "attest", item="@g1", attestation=_attestation(JUDGED["check"], judged=True), capabilities=["verify"]),
            step("bob", "attest", item="@g1", attestation=_attestation(JUDGED["check"], judged=True), capabilities=["verify"]),
        ],
    },
}


# --------------------------------------------------------------------------- #
# the world — one set of stores, reachable four ways
# --------------------------------------------------------------------------- #


class _LoopbackRegistry(Registry):
    """A real `Registry` whose wire is the real app in-process, signed for real."""

    def __init__(self, actor: str, client, via: Optional[str] = None):
        super().__init__(actor, KEYS[actor], "http://conformance.test", via=via)
        self.client = client

    def _call(self, method: str, path: str, body: Optional[dict] = None, query: str = "") -> dict:
        raw = json.dumps(body).encode() if body is not None else b""
        ts = str(int(time.time()))
        headers = {
            "X-AgentCo-Actor": self.actor,
            "X-AgentCo-Timestamp": ts,
            # The query is signed too, as `Registry._call` signs it:
            # since 1.0 a hub refuses a signature that leaves it out (known issue 6b).
            "X-AgentCo-Signature": auth.sign(self.secret, method, path, ts, raw, query=query.lstrip("?") or None),
            "Content-Type": "application/json",
        }
        if self.via:
            headers["X-AgentCo-Via"] = self.via
        response = self.client.request(method, f"{path}{query}", content=raw or None, headers=headers)
        if response.status_code >= 400:
            raise RegistryError(response.status_code, response.json())
        return response.json()


@contextmanager
def _environment(**values: Optional[str]) -> Iterator[None]:
    """Set the operator's declarations for the MCP surface, which reads them from
    the environment because that is where an operator puts them."""
    saved = {k: os.environ.get(k) for k in values}
    try:
        for k, v in values.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class World:
    """Fresh stores in a temp dir, plus every transport pointed at them.

    `registry_db` is the one deliberate hole in the environment pin below:
    everywhere else, "nothing here touches a live registry" means every
    store-finding variable is unset for the run. The registry backend is
    different — proving the SQLite-vs-Postgres claim ("identical semantics")
    means running the SAME conformance scenarios against both, so `run_scenario`
    reads `AGENTCO_DB` ONCE, before the pin erases it, and hands the value in
    here rather than letting the scenario's own environment decide. A fresh
    temporary SQLite file remains the default the instant this argument is
    `None` — an operator who never names a Postgres DSN gets exactly the
    prior behaviour, byte for byte.
    """

    def __init__(
        self, root: Path, humans: list[str], verifiers: list[str], registry_db: Optional[str] = None,
        adjudicators: Optional[list[str]] = None,
    ):
        self.root = root
        self.humans = frozenset(humans)
        self.verifiers = frozenset(verifiers)
        self.adjudicators = frozenset(adjudicators or ())
        self.db_path = registry_db or str(root / "registry.sqlite3")
        self.work_path = str(root / "work.jsonl")
        self.sop_path = str(root / "sops.jsonl")
        self.conn = db.connect(self.db_path)
        self.queue = Queue(self.work_path, verifiers=verifiers, humans=humans,
                           adjudicators=sorted(self.adjudicators))
        self.library = SopLibrary(self.sop_path)
        # The core is the reference every transport is compared against, so it
        # announces like one. Wiring this only into the transports would have
        # made "HTTP emits two events the core does not" a conformance FAILURE
        # that was really a wiring gap — which is precisely what it reported
        # when the announcement lived in `app.py`.
        self.queue.announce = self.library.announce = events.announcer(self.conn)
        self.labels: dict[str, str] = {}     # label -> identifier
        self.saved: dict[str, Any] = {}      # label -> whatever a step produced
        self._client = None
        self._servers: dict[tuple[str, bool], Any] = {}

    # -- transports, built on first use -------------------------------------

    @property
    def client(self):
        if self._client is None:
            from fastapi.testclient import TestClient

            from agentco.app import create_app

            self._client = TestClient(create_app(
                db_path=self.db_path, keys=KEYS, operator="operator",
                work_store=self.work_path, sop_store=self.sop_path,
                humans=sorted(self.humans), verifiers=sorted(self.verifiers),
                adjudicators=sorted(self.adjudicators),
            ))
        return self._client

    def server(self, actor: str, remote: bool = False):
        key = (actor, remote)
        if key not in self._servers:
            from agentco.mcp_server import create_server

            if remote:
                self._servers[key] = create_server(registry=_LoopbackRegistry(actor, self.client))
            else:
                self._servers[key] = create_server(
                    db_path=self.db_path, work_store=self.work_path, sop_store=self.sop_path, actor=actor,
                )
        return self._servers[key]

    def tool(self, actor: str, name: str, remote: bool = False) -> Callable:
        return self.server(actor, remote)._tool_manager.get_tool(name).fn

    def outbox(self, actor: str) -> Outbox:
        return Outbox(self.root / "outbox" / actor / ".agentco")

    def env(self) -> dict[str, Optional[str]]:
        """The whole store-finding environment, pinned: unset everything, then
        the operator declarations this scenario makes.

        Each declaration is written under BOTH spellings. Writing only the
        legacy name meant conformance never exercised the canonical one — the
        name the spec defines and every other implementation prefers was
        covered by unit tests alone, never by the vectors that exist to prove
        the implementations agree. Writing only the canonical name would be the
        mirror of that, and would also break the moment a code path still reads
        the legacy spelling. Both, until the fallback is actually removed.
        """
        pinned: dict[str, Optional[str]] = {name: None for name in STORE_ENV_VARS}
        for canonical, legacy, declared in (
            ("ASOP_HUMANS", "AGENTCO_HUMANS", self.humans),
            ("ASOP_VERIFIERS", "AGENTCO_VERIFIERS", self.verifiers),
            ("ASOP_ADJUDICATORS", "AGENTCO_ADJUDICATORS", self.adjudicators),
        ):
            pinned[canonical] = pinned[legacy] = ",".join(sorted(declared)) or None
        return pinned

    # -- labels ---------------------------------------------------------------

    def resolve(self, value: Any) -> Any:
        """`@label` → the identifier it was saved as; `@label.field` → a field of it."""
        if isinstance(value, str) and value.startswith("@"):
            name, _, field = value[1:].partition(".")
            if field:
                holder = self.saved.get(name)
                if not isinstance(holder, dict) or field not in holder:
                    raise UnresolvedReference(f"{value}: nothing saved under {name!r} with {field!r}")
                return holder[field]
            if name not in self.labels:
                raise UnresolvedReference(f"{value}: nothing saved under {name!r}")
            return self.labels[name]
        if isinstance(value, dict):
            return {k: self.resolve(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.resolve(v) for v in value]
        return value

    def relabel(self, text: Any) -> Any:
        """Replace every identifier the script named inside free text — lesson
        and proposal lines carry the item id they came from."""
        if not isinstance(text, str):
            return text
        for label, ident in self.labels.items():
            if isinstance(ident, str) and ident:
                text = text.replace(ident, f"@{label}")
        return text

    def label_of(self, identifier: Any) -> Any:
        for label, ident in self.labels.items():
            if ident == identifier:
                return f"@{label}"
        # An unlabelled generated id is "?" rather than itself: printing the
        # raw value would make every transport's photograph differ on nothing
        # but uuid4. `as` is the ASOP prefix, added with v3.
        return ("?" if isinstance(identifier, str) and identifier[:2] in ("w-", "so", "as", "le", "sn")
                else identifier)


# --------------------------------------------------------------------------- #
# outcomes
# --------------------------------------------------------------------------- #


def _ok(**extra: Any) -> dict:
    return {"state": "ok", **extra}


def _refused(code: str) -> dict:
    return {"state": "refused", "code": code}


def _code_of(message: str) -> str:
    """The code a rendered refusal starts with — `Refusal.__str__` puts it first,
    followed by a colon and a space. A code may itself contain a colon
    (`revision_policy:protected`), so the split is on the separator, not the
    character."""
    return message.split(": ", 1)[0].strip()


# --------------------------------------------------------------------------- #
# drivers — one function per transport, every verb the transport carries
# --------------------------------------------------------------------------- #


def _core(world: World, s: dict) -> dict:
    actor, verb, a = s["actor"], s["verb"], world.resolve(s["args"])
    kind = policy.kind_of(actor, world.humans)
    try:
        if verb == "claim_scope":
            out = leases.claim(world.conn, actor=actor, repo=a["repo"], prefixes=a["prefixes"], intent=a["intent"])
            return _ok(**_save(world, s, out["lease"]["uid"] if "lease" in out else out.get("leaseUid"), out))
        if verb == "release_scope":
            leases.release(world.conn, actor=actor, lease_uid=a["lease_uid"])
            return _ok()
        if verb == "snapshot":
            snapshots.take(world.conn, actor=actor, artifact_uri=a["artifact_uri"], purpose=a["purpose"])
            return _ok()
        if verb == "work_create":
            item = world.queue.create(
                a["title"], requires=a.get("requires", ()), verify=a.get("verify"), metadata=a.get("metadata"),
            )
            return _ok(**_save(world, s, item.id, {"id": item.id}))
        if verb == "work_pull":
            # Exactly the HTTP handler's loop: a misroute is skipped, anything
            # else the queue refuses is refused. A core that swallowed more than
            # the handler would hide a transport that swallowed less.
            for candidate in world.queue.ready(agent=actor):
                try:
                    leased = world.queue.claim(candidate.id, actor, capabilities=a.get("capabilities"),
                                               **({"ttl_seconds": a["ttl_seconds"]} if a.get("ttl_seconds") else {}))
                except CapabilityError:
                    continue
                if leased is not None:
                    return _ok(state="leased", **_save(world, s, leased.id,
                                                         {"id": leased.id, "attempt": leased.lease_attempt}))
            return {"state": "empty"}
        if verb == "work_report":
            out = world.queue.report_result(
                a["item"], int(a["attempt"]), parse_terminal_status(a["status"]), result=a.get("result"),
                attestation=a.get("attestation"), submitted_by=actor,
            )
            if out is None:
                raise unknown_item(a["item"], "fence this report against")
            return _ok(landed=out.status.value)
        if verb == "attest":
            out = world.queue.attest(a["item"], a["attestation"], submitted_by=actor,
                                     capabilities=a.get("capabilities"), adjudication=a.get("adjudication"))
            if out is None:
                raise unknown_item(a["item"], "attest against")
            return _ok(landed=out.status.value)
        if verb == "adjudicate":
            out = world.queue.adjudicate(a["item"], a["verdict"], a["evidence"], adjudicator=actor)
            if out is None:
                raise unknown_item(a["item"], "adjudicate")
            return _ok()
        if verb == "sop_propose":
            draft = world.library.propose(a["sop"], world.queue, author=actor, author_kind=kind)
            return _ok(drafted=draft.version if draft is not None else None)
        if verb == "sop_create":
            body = {k: v for k, v in a.items() if k != "title"}
            sop = world.library.create(a["title"], author=actor, author_kind=kind, **body)
            return _ok(**_save(world, s, sop.asop_id, {"id": sop.asop_id}))
        if verb == "sop_revise":
            sop = world.library.revise(a["sop"], title=a.get("title"), author=actor, author_kind=kind,
                                       **a.get("changes", {}))
            return _ok(version=sop.version)
        if verb == "sop_activate":
            world.library.activate(a["sop"], int(a["version"]), author=actor, author_kind=kind)
            return _ok()
        if verb == "sop_retire":
            world.library.retire(a["sop"], author=actor, author_kind=kind)
            return _ok()
        if verb == "sop_run":
            extra = {"verify": a["verify"]} if "verify" in a else {}
            run = world.library.run(
                a["sop"], world.queue, inputs=a.get("inputs") or {},
                bindings=a.get("bindings") or {}, metadata=a.get("metadata"), **extra,
            )
            return _ok(**_run_saved(world, s, run))
        if verb == "run_get":
            view = world.library.run_get(a["run"], world.queue)
            return _ok(steps=[st["step"] for st in view["steps"]], status=view["status"])
        if verb == "sop_outcomes":
            rows = world.library.outcomes_by_version(a["sop"], world.queue)
            return _ok(outcomes=[{"version": r["version"], "runs": r["runs"],
                                  "steps": [st["step"] for st in r["steps"]]} for r in rows])
        if verb == "promote":
            draft = world.library.promote(a["run"], world.queue, task_type=a.get("task_type"),
                                          author=actor, author_kind=kind)
            return _ok(**_save(world, s, draft.asop_id, {"id": draft.asop_id}))
    except Exception as exc:  # noqa: BLE001 - classified below, never swallowed
        return _refused(classify(exc).code)
    raise ConformanceError(f"core does not perform {verb!r}")


def _http(world: World, s: dict) -> dict:
    actor, verb, a = s["actor"], s["verb"], world.resolve(s["args"])
    reg = _LoopbackRegistry(actor, world.client)
    try:
        if verb == "claim_scope":
            out = reg.claim_scope(a["repo"], a["prefixes"], a["intent"])
            return _ok(**_save(world, s, out["lease"]["uid"] if "lease" in out else out.get("leaseUid"), out))
        if verb == "release_scope":
            reg.release_scope(a["lease_uid"])
            return _ok()
        if verb == "snapshot":
            reg.snapshot(a["artifact_uri"], a["purpose"])
            return _ok()
        if verb == "work_create":
            fields = {k: v for k, v in a.items() if k != "title"}
            out = reg.work_create(a["title"], **fields)
            return _ok(**_save(world, s, out["item"]["id"], {"id": out["item"]["id"]}))
        if verb == "work_pull":
            out = reg.work_pull(capabilities=a.get("capabilities"), ttl_seconds=a.get("ttl_seconds"))
            if out["state"] != "leased":
                return {"state": "empty"}
            return _ok(state="leased", **_save(world, s, out["item"]["id"],
                                                 {"id": out["item"]["id"], "attempt": out["attempt"]}))
        if verb == "work_report":
            out = reg.work_report(a["item"], int(a["attempt"]), a["status"], result=a.get("result"),
                                  attestation=a.get("attestation"))
            return _ok(landed=out["item"]["status"])
        if verb == "attest":
            out = reg.attest(a["item"], a["attestation"], capabilities=a.get("capabilities"),
                             adjudication=a.get("adjudication"))
            return _ok(landed=out["item"]["status"])
        if verb == "adjudicate":
            reg.adjudicate(a["item"], a["verdict"], a["evidence"])
            return _ok()
        if verb == "sop_create":
            body = {k: v for k, v in a.items() if k != "title"}
            out = reg.sop_create(a["title"], **body)
            return _ok(**_save(world, s, out["sop"]["asop_id"], {"id": out["sop"]["asop_id"]}))
        if verb == "sop_revise":
            body = dict(a.get("changes", {}))
            if a.get("title") is not None:
                body["title"] = a["title"]
            out = reg.sop_revise(a["sop"], **body)
            return _ok(version=out["sop"]["version"])
        if verb == "sop_activate":
            reg.sop_activate(a["sop"], int(a["version"]))
            return _ok()
        if verb == "sop_retire":
            reg.sop_retire(a["sop"])
            return _ok()
        if verb == "sop_run":
            extra = {"verify": a["verify"]} if "verify" in a else {}
            if a.get("metadata"):
                extra["metadata"] = a["metadata"]
            out = reg.sop_run(a["sop"], inputs=a.get("inputs") or {},
                              bindings=a.get("bindings") or {}, **extra)
            return _ok(**_run_saved(world, s, out["run"]))
        if verb == "run_get":
            view = reg.run_get(a["run"])["run"]
            return _ok(steps=[st["step"] for st in view["steps"]], status=view["status"])
        if verb == "sop_outcomes":
            rows = reg.sop_outcomes(a["sop"])["outcomes"]
            return _ok(outcomes=[{"version": r["version"], "runs": r["runs"],
                                  "steps": [st["step"] for st in r["steps"]]} for r in rows])
        if verb == "promote":
            out = reg.promote(a["run"], a.get("task_type"))
            return _ok(**_save(world, s, out["sop"]["asop_id"], {"id": out["sop"]["asop_id"]}))
        if verb == "sop_propose":
            out = reg._call("POST", f"/sops/{a['sop']}/propose", {})
            return _ok(drafted=(out.get("sop") or {}).get("version"))
    except RegistryError as exc:
        payload = exc.payload if isinstance(exc.payload, dict) else {}
        return _refused(payload.get("code") or f"http_{exc.status}")
    raise ConformanceError(f"http does not perform {verb!r}")


def _mcp(world: World, s: dict, remote: bool = False) -> dict:
    actor, verb, a = s["actor"], s["verb"], world.resolve(s["args"])
    caps = a.get("capabilities")
    env = {**world.env(), "AGENTCO_CAPABILITIES": ",".join(caps) if caps else None}
    tool = lambda name: world.tool(actor, name, remote)  # noqa: E731
    with _environment(**env):
        try:
            if verb == "claim_scope":
                out = tool("claim_scope")(repo=a["repo"], prefixes=a["prefixes"], intent=a["intent"])
                return _ok(**_save(world, s, out["lease"]["uid"] if "lease" in out else out.get("leaseUid"), out))
            if verb == "release_scope":
                tool("release_scope")(lease_uid=a["lease_uid"])
                return _ok()
            if verb == "snapshot":
                tool("snapshot")(artifact_uri=a["artifact_uri"], purpose=a["purpose"])
                return _ok()
            if verb == "work_create":
                out = tool("work_create")(**{k: v for k, v in a.items()})
                return _ok(**_save(world, s, out["id"], {"id": out["id"]}))
            if verb == "work_pull":
                out = tool("work_pull")(**({"ttl_seconds": a["ttl_seconds"]} if a.get("ttl_seconds") else {}))
                if out is None:
                    return {"state": "empty"}
                return _ok(state="leased", **_save(world, s, out["id"], {"id": out["id"], "attempt": out["lease_attempt"]}))
            if verb == "work_report":
                out = tool("work_report")(item_id=a["item"], attempt=int(a["attempt"]), status=a["status"],
                                          result=a.get("result"), attestation=a.get("attestation"))
                return _ok(landed=out["status"])
            if verb == "attest":
                out = tool("attest")(item_id=a["item"], attestation=a["attestation"],
                                     adjudication=a.get("adjudication"))
                return _ok(landed=out["status"])
            if verb == "sop_revise":
                out = tool("sop_revise")(sop_id=a["sop"], changes=a.get("changes", {}), title=a.get("title"))
                return _ok(version=out["version"])
            if verb == "sop_activate":
                tool("sop_activate")(sop_id=a["sop"], version=int(a["version"]))
                return _ok()
            if verb == "adjudicate":
                tool("adjudicate")(item_id=a["item"], verdict=a["verdict"], evidence=a["evidence"])
                return _ok()
            if verb == "sop_run":
                out = tool("sop_run")(sop_id=a["sop"], inputs=a.get("inputs") or {},
                                      bindings=a.get("bindings") or {}, metadata=a.get("metadata"))
                return _ok(**_run_saved(world, s, out))
        except Exception as exc:  # noqa: BLE001 - classified below
            # The field when there is one (`RefusedToolError.code`); the
            # rendered prefix otherwise, for anything raised before `_refuse`.
            return _refused(getattr(exc, "code", None) or _code_of(str(exc)))
    raise ConformanceError(f"mcp does not perform {verb!r}")


def _mcp_remote(world: World, s: dict) -> dict:
    return _mcp(world, s, remote=True)


def _outbox(world: World, s: dict) -> dict:
    actor, verb, a = s["actor"], s["verb"], world.resolve(s["args"])
    payload: dict
    if verb == "claim_scope":
        payload = {"repo": a["repo"], "prefixes": a["prefixes"], "intent": a["intent"]}
    elif verb == "release_scope":
        payload = {"leaseUid": a["lease_uid"]}
    elif verb == "snapshot":
        payload = {"artifactUri": a["artifact_uri"], "purpose": a["purpose"]}
    elif verb == "work_report":
        payload = {"itemId": a["item"], "attempt": int(a["attempt"]), "status": a["status"],
                   "result": a.get("result"), "attestation": a.get("attestation")}
    elif verb == "attest":
        payload = {"itemId": a["item"], "attestation": a["attestation"], "capabilities": a.get("capabilities"),
                   "adjudication": a.get("adjudication")}
    elif verb == "adjudicate":
        payload = {"itemId": a["item"], "verdict": a["verdict"], "evidence": a["evidence"]}
    elif verb == "sop_revise":
        payload = {"sopId": a["sop"], "changes": a.get("changes", {}), "title": a.get("title")}
    elif verb == "sop_activate":
        payload = {"sopId": a["sop"], "version": int(a["version"])}
    else:
        raise ConformanceError(f"outbox does not perform {verb!r}")
    box = world.outbox(actor)
    line = box.push(verb, {k: v for k, v in payload.items() if v is not None})
    drain(box, registry_publisher(_LoopbackRegistry(actor, world.client, via="outbox")))
    receipt = _last_receipt(box, line)
    if receipt.get("state") == "refused":
        return _refused(receipt.get("code") or "refused")
    if receipt.get("state") != "published":
        return {"state": receipt.get("state", "unknown"), "detail": receipt.get("detail")}
    result = receipt.get("result") or {}
    if verb == "claim_scope":
        uid = result.get("leaseUid") or (result.get("lease") or {}).get("uid")
        return _ok(**_save(world, s, uid, result))
    if verb in ("work_report", "attest"):
        return _ok(landed=result.get("status") or (result.get("item") or {}).get("status"))
    if verb == "sop_revise":
        return _ok(version=result.get("version"))
    return _ok()


def _last_receipt(box: Outbox, line: Any) -> dict:
    """The receipt the drain just wrote. One box per actor, one line per step,
    drained immediately — so the newest receipt is this step's."""
    receipts = box.read_receipts()
    if not receipts:
        raise ConformanceError("the drainer left no receipt for the line it was given")
    return receipts[-1]


def _save(world: World, s: dict, identifier: Any, produced: Any) -> dict:
    if s.get("save"):
        world.labels[s["save"]] = identifier
        world.saved[s["save"]] = produced if isinstance(produced, dict) else {"id": identifier}
    return {}


def _run_saved(world: World, s: dict, run: dict) -> dict:
    """A filed run, labelled so later steps can name its BEADS.

    `@r1` is the run's parent and `@r1.step1` its first step's bead. Both are
    registered as labels, not only in `saved`, so `photograph()` renders the
    tree with names rather than with the "?" it gives an unrecognised id —
    which is what makes a transport that filed the tree in the wrong SHAPE
    visible as a diff rather than as a wall of question marks.
    """
    produced: dict = {"id": run["runId"]}

    def walk(steps: list, prefix: str) -> None:
        for entry in steps:
            key = f"{prefix}step{entry['step']}"
            produced[key] = entry["itemId"]
            if s.get("save"):
                world.labels[f"{s['save']}.{key}"] = entry["itemId"]
            walk(entry.get("children") or [], f"{key}.")

    walk(run.get("steps") or [], "")
    _save(world, s, run["runId"], produced)
    return {}


DRIVERS: dict[str, Callable[[World, dict], dict]] = {
    "core": _core, "http": _http, "mcp": _mcp, "mcp-remote": _mcp_remote, "outbox": _outbox,
}


# --------------------------------------------------------------------------- #
# the photograph
# --------------------------------------------------------------------------- #


def _ttl_of(item) -> Optional[int]:
    """The lease's length, not its timestamps: a transport that dropped or
    rewrote ttlSeconds shows up here without the clock getting a vote."""
    if not item.lease_expires_at or not item.updated_at:
        return None
    from datetime import datetime

    expires = datetime.fromisoformat(item.lease_expires_at)
    updated = datetime.fromisoformat(item.updated_at)
    return int(round((expires - updated).total_seconds()))


def _labelled_uses(world: World, uses: Any) -> Any:
    """A nested step's `uses` pin, with the inner ASOP's generated id labelled.

    Without this every transport's photograph differs on a uuid4 that the
    script itself chose the label for — a difference about nothing, in the one
    field that says which procedure a nested step actually runs.
    """
    if not isinstance(uses, dict):
        return uses
    return {**uses, "asop_id": world.label_of(uses.get("asop_id"))}


def photograph(world: World) -> dict:
    """Everything that matters about the world, with identifiers replaced by labels."""
    items = []
    for item in sorted(world.queue.list(), key=lambda i: i.created_at):
        meta = item.metadata or {}
        adjudication = meta.get("adjudication") or {}
        report = meta.get("lease_report") or {}
        attestation = item.attestation or {}
        review = meta.get("plan_vs_actual") or {}
        items.append({
            "item": world.label_of(item.id),
            "title": item.title,
            "status": item.status.value,
            "result": world.relabel(item.result),
            "requires": list(item.requires),
            "blocked_by": sorted(world.label_of(b) for b in item.blocked_by),
            "leased_by": item.leased_by,
            "lease_ttl_s": _ttl_of(item),
            "lease_attempt": item.lease_attempt,
            "claims": [c.get("agent") for c in (meta.get("claims") or [])],
            "executor": report.get("reported_by"),
            "report": {"attempt": report.get("attempt"), "status": report.get("status")} if report else None,
            "gate": item.verify,
            "attestation": {k: attestation.get(k) for k in ("submitted_by", "exit_status", "check", "environment", "at")}
            if attestation else None,
            "verify_failures": item.verify_failures,
            "verify_resolution": meta.get("verify_resolution"),
            "adjudication": {k: adjudication.get(k) for k in ("verdict", "by", "evidence", "executors", "proposed_in")}
            if adjudication else None,
            "sop": world.label_of((meta.get("sop_ref") or {}).get("asop_id")) if meta.get("sop_ref") else None,
            "sop_version": (meta.get("sop_ref") or {}).get("version"),
            "sop_step": (meta.get("sop_ref") or {}).get("step"),
            "sop_run": {
                "inputs": meta["sop_run"].get("inputs"),
                "bindings": meta["sop_run"].get("bindings"),
            } if meta.get("sop_run") else None,
            "sop_plan": ({**meta["sop_plan"], "uses": _labelled_uses(world, meta["sop_plan"]["uses"])}
                         if (meta.get("sop_plan") or {}).get("uses") else meta.get("sop_plan")),
            "review": {k: review.get(k) for k in ("flags", "plan", "verdict")} | {
                "actual": {k: v for k, v in (review.get("actual") or {}).items()
                           if k not in ("filed_at", "reported_at")}
            } if review else None,
            "parent": world.label_of(meta["parent"]) if meta.get("parent") else None,
            "repairs": world.label_of(meta["repairs"]) if meta.get("repairs") else None,
            "other_metadata": sorted(k for k in meta if k not in (
                "lease_report", "claims", "adjudication", "sop_ref", "sop_run", "sop_plan",
                "plan_vs_actual", "parent", "repairs", "verify_resolution", "verify_parked_at",
                "verify_retry",
                # Transport bookkeeping, like lease_report's key: only a path
                # that sends an idempotency key (the outbox) records one.
                "attest_keys",
                # Who the transport authenticated the filer as (work.FILED_BY_KEY):
                # a fact about the caller, not about the item's behaviour.
                "filed_by",
            )),
        })
    sops = []
    for asop_id in sorted({a.asop_id for a in world.library._read_all()}, key=lambda i: world.label_of(i)):
        for version in world.library.history(asop_id):
            sops.append({
                "sop": world.label_of(asop_id),
                "version": version.version,
                "status": version.status.value,
                "title": version.title,
                **{field: world.relabel(getattr(version, field)) for field in (
                    "task_type", "purpose", "trigger", "author", "author_kind",
                )},
                **{field: getattr(version, field) for field in (
                    "inputs", "roles", "constraints", "superseded_by",
                )},
                "proposals": [world.relabel(p) for p in version.proposals],
                # Per STEP, which is where the body, the gate and the lesson
                # channel live in v3. A transport that dropped a gate or wrote
                # a lesson onto the wrong step shows up here as a diff.
                "steps": [{
                    "step": st.step,
                    "name": st.name,
                    "role": st.role,
                    "after": list(st.after or []),
                    "uses": _labelled_uses(world, st.uses),
                    "gate": st.gate,
                    # Relabelled: a promoted draft's prose names the run and the
                    # beads it came from, and those ids differ per transport.
                    **{f: world.relabel(getattr(st, f)) for f in (
                        "purpose", "entry_check", "inputs", "definition_of_done",
                        "validation", "write_back",
                    )},
                    "common_mistakes": [world.relabel(m) for m in st.common_mistakes],
                    "proposals": [world.relabel(pr) for pr in st.proposals],
                    "tags": list(st.tags),
                } for st in version.steps],
            })
    feed = []
    for event in events.read(world.conn, limit=1000)["events"]:
        payload = event.get("payload") or {}
        feed.append({
            "kind": event["kind"],
            "actor": event["actor"],
            "repo": event.get("repo"),
            "lease": world.label_of(payload.get("leaseUid")) if payload.get("leaseUid") else None,
            "payload": sorted(payload),
            **{k: payload.get(k) for k in (
                "prefixes", "intent", "holder", "holderAttested", "withHolder", "myIntent", "theirIntent",
                "overlaps", "artifactUri", "purpose", "action", "resolution", "hashKind",
            )},
        })
    return {"items": items, "sops": sops, "events": feed}


# --------------------------------------------------------------------------- #
# running and comparing
# --------------------------------------------------------------------------- #


def _pg_scoped_registry(base_dsn: str) -> tuple[str, Callable[[], None]]:
    """A DSN pointed at a fresh, disposable schema in `base_dsn`'s database,
    plus a callable that drops it.

    `run_scenario` is called once per transport per scenario — up to five
    times per scenario (core, http, mcp, mcp-remote, outbox) — and every one
    of those calls would otherwise point at the SAME literal database named
    by `AGENTCO_DB`. SQLite avoids this for free: each call gets its own
    fresh `tempfile.TemporaryDirectory`, so a run's registry file starts
    empty. A single fixed Postgres database has no such per-call isolation
    built in, so this function builds the equivalent `tests/conftest.py`
    already builds for the pytest suite (that module cannot be imported from
    here — it is test code) — a schema-scoped DSN via `search_path`, created
    before the run and dropped after. Without it, the SECOND transport's run
    of a scenario would see the FIRST transport's leases, snapshots and
    events still sitting in the same tables, and `photograph()`'s comparison
    would report a difference that has nothing to do with either transport.
    """
    import uuid

    import psycopg

    schema = f"conform_{uuid.uuid4().hex[:16]}"
    with psycopg.connect(base_dsn, autocommit=True) as boot:
        boot.execute(f'CREATE SCHEMA "{schema}"')  # pyright: ignore[reportArgumentType, reportCallIssue] -- schema is a generated hex name
    sep = "&" if "?" in base_dsn else "?"
    dsn = f"{base_dsn}{sep}options=-csearch_path%3D{schema}"

    def cleanup() -> None:
        with psycopg.connect(base_dsn, autocommit=True) as boot:
            boot.execute(f'DROP SCHEMA "{schema}" CASCADE')  # pyright: ignore[reportArgumentType, reportCallIssue] -- schema is a generated hex name

    return dsn, cleanup


def run_scenario(name: str, transport: str, root: Optional[Path] = None) -> dict:
    """One scenario, with every step the transport carries performed through it.

    Returns the outcomes step by step and the photograph at the end. `core` is
    the reference run; the others are compared against it.

    `AGENTCO_DB` is read HERE, before the pin two lines down erases it for
    the rest of the run — the one deliberate exception to "every store-finding
    variable is unset", so that `agentco conform` run with `AGENTCO_DB=postgresql://…`
    proves the SAME claim against Postgres that an unset run proves against a
    fresh temporary SQLite file. It reaches every transport that touches the
    registry (http, mcp, mcp-remote, outbox) because each is built from
    `world.db_path` via an explicit `db_path=` argument (`World.client`,
    `World.server`) — never by leaving `AGENTCO_DB` set in the scenario's own
    environment, which would also retarget the work-item/SOP JSONL files
    `photograph()` reads directly from disk and break every scenario that
    files work or authors a procedure, for every transport, not just this one
    registry check.
    """
    # Read, and immediately narrowed to "a Postgres DSN, or nothing at all".
    # `test_the_suite_never_touches_the_operators_stores` is the regression
    # test for the incident this pin exists to prevent (Finding 1: `conform`
    # once wrote 29 items into a live SQLite file named by `AGENTCO_DB`) — a
    # plain path, or unset, must still mean "fresh temporary SQLite file",
    # exactly as before this function read the variable at all. Only a
    # `postgresql://`/`postgres://` value opts in, and it opts in to a
    # freshly-created SCHEMA (`_pg_scoped_registry`), never the literal
    # database name — the same "temp file" contract has been kept, on a
    # backend where a temp FILE cannot exist.
    _requested = os.environ.get("AGENTCO_DB")
    registry_db: Optional[str] = None
    pg_cleanup: Optional[Callable[[], None]] = None
    if _requested and is_postgres_target(_requested):
        registry_db, pg_cleanup = _pg_scoped_registry(_requested)
    scenario = SCENARIOS[name]
    carries = CARRIES[transport]
    logging.getLogger("httpx").setLevel(logging.WARNING)  # the wire is not the finding
    try:
        with tempfile.TemporaryDirectory(prefix=f"agentco-conform-{name}-{transport}-") as tmp, \
                _environment(**{k: None for k in STORE_ENV_VARS}):
            world = World(
                Path(root or tmp), scenario.get("humans", []), scenario.get("verifiers", []),
                registry_db=registry_db, adjudicators=scenario.get("adjudicators", []),
            )
            outcomes = []
            with _environment(**world.env()):
                for s in scenario["steps"]:
                    unexpressible = UNEXPRESSIBLE.get(transport, {}).get(s["verb"], frozenset())
                    via = (transport if s["verb"] in carries and not (unexpressible & set(s["args"]))
                           else "core")
                    try:
                        outcome = DRIVERS[via](world, s)
                    except UnresolvedReference as exc:
                        # The step this one depends on refused on this
                        # transport. Recorded, so the comparison sees a
                        # difference the reference run does not have.
                        outcome = {"state": "unresolved", "reference": str(exc)}
                    outcomes.append({"step": f"{s['actor']} {s['verb']}", "via": via, **outcome})
                picture = photograph(world)
            world.conn.close()
    finally:
        if pg_cleanup is not None:
            pg_cleanup()
    return {"scenario": name, "transport": transport, "outcomes": outcomes, "state": picture}


def _diff(path: str, expected: Any, actual: Any, out: list[str]) -> None:
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in sorted(set(expected) | set(actual)):
            _diff(f"{path}.{key}", expected.get(key, "<absent>"), actual.get(key, "<absent>"), out)
    elif isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            out.append(f"{path}: {len(expected)} entries in core, {len(actual)} here")
        for i, (e, a) in enumerate(zip(expected, actual)):
            _diff(f"{path}[{i}]", e, a, out)
    elif expected != actual:
        out.append(f"{path}: core={expected!r} here={actual!r}")


def compare(name: str, transports: tuple = TRANSPORTS) -> dict:
    """Run a scenario through the core and each transport; name every difference."""
    reference = run_scenario(name, "core")
    report = {"scenario": name, "steps": len(reference["outcomes"]), "transports": {}}
    for transport in transports:
        run = run_scenario(name, transport)
        diffs: list[str] = []
        for i, (e, a) in enumerate(zip(reference["outcomes"], run["outcomes"])):
            e_cmp = {k: v for k, v in e.items() if k != "via"}
            a_cmp = {k: v for k, v in a.items() if k != "via"}
            if e_cmp != a_cmp:
                diffs.append(f"step {i + 1} ({a['step']} via {a['via']}): core={e_cmp} here={a_cmp}")
        _diff("state", reference["state"], run["state"], diffs)
        carried = sum(1 for o in run["outcomes"] if o["via"] == transport)
        report["transports"][transport] = {"conforms": not diffs, "carried": carried, "diffs": diffs}
    return report


def conformance_report(names: Optional[list[str]] = None, transports: tuple = TRANSPORTS) -> dict:
    """Every scenario, every transport. `conforms` is true only when nothing differs anywhere."""
    reports = [compare(n, transports) for n in (names or list(SCENARIOS))]
    failures = [
        f"{r['scenario']} / {t}: {d}"
        for r in reports for t, res in r["transports"].items() for d in res["diffs"]
    ]
    return {"scenarios": reports, "failures": failures, "conforms": not failures}
