"""A stdlib-only client. This file IS the adoption instrument.

The largest named risk in the design: "Nobody publishes. Cold start is the highest-probability
failure of the whole programme." the adoption gate counts publishers, so the artifact
that decides the adoption gate is not the server — it is how few minutes it takes a
colleague to make their first accepted call.

So: no dependencies beyond the standard library, one file, copy-pasteable.
A colleague should be able to drop this next to their script and publish
without installing AgentCo, reading the design, or asking anyone for a
package. The signing function is therefore a DECLARED COPY of `auth.sign`,
carrying a hash marker that goes stale — and fails a test — the moment the
original changes. Importing it would be tidier and would destroy the one
property this file exists to have.

Two example publishers, per docs/roadmap.md's 1c ("two example HTTP publishers"):
`claim_scope` for someone about to work in a directory, and `snapshot` for
someone baselining a document. Both are four lines at the call site.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

DEFAULT_BASE_URL = "http://127.0.0.1:8787"


# vendored-from: agentco/auth.py sha256=3a882ef9631360e100165f534d31ea5897123ab90a1aafc3f1552763cc58e8f4
#
# A DECLARED COPY, not an accident, and not an import. This file exists to be
# copy-pasted by someone who never installs the package — that is the whole
# point of it, and importing `agentco.auth` would destroy the property it is
# for. So the duplication stays, and what changes is that it is now DECLARED:
# the hash above pins the exact bytes of `auth.signing_string` + `auth.sign`
# that were copied.
#
# The marker is what makes drift detectable. Edit `auth.sign` without
# re-vendoring and the hash goes stale and the test fails — which is the real
# risk here, because a drifted copy does not fail at import. It produces
# valid-looking signatures the server rejects, so a colleague's first contact
# with the registry is a 401 they cannot debug.
#
# Two docstrings used to claim this file imported the function. Neither was
# true, and each pointed at the other as the safeguard.
def _canonical_query(query: Optional[str]) -> str:
    """Sorted and consistently escaped, so a proxy reordering parameters cannot
    invalidate a signature while the values stay bound. Mirrors
    `auth.canonical_query`; `tests/test_signing_contract.py` asserts they agree,
    which is the guard this file's duplication has always needed."""
    if not query:
        return ""
    pairs = urllib.parse.parse_qsl(query.lstrip("?"), keep_blank_values=True)
    return "&".join(
        f"{urllib.parse.quote(k, safe='')}={urllib.parse.quote(v, safe='')}"
        for k, v in sorted(pairs)
    )


def _sign(secret: str, method: str, path: str, timestamp: str, body: bytes,
          query: Optional[str] = None) -> str:
    digest = hashlib.sha256(body or b"").hexdigest()
    signing_string = f"{method.upper()}\n{path}\n{timestamp}\n{digest}"
    canonical = _canonical_query(query)
    if canonical:
        signing_string = f"{signing_string}\n{canonical}"
    return hmac.new(secret.encode(), signing_string.encode(), hashlib.sha256).hexdigest()


class RegistryError(RuntimeError):
    """A refusal or transport failure, carrying the registry's own remediation.

    The remediation sentence is surfaced in `str(exc)` rather than buried in
    an attribute, because the caller most likely to hit a refusal is a
    colleague running a script for the first time and the traceback is all
    they will read.
    """

    def __init__(self, status: Optional[int], payload: Any):
        self.status = status
        self.payload = payload
        if isinstance(payload, dict) and payload.get("remediation"):
            detail = f"{payload.get('code')}: {payload.get('message')} — {payload['remediation']}"
        else:
            detail = str(payload)
        super().__init__(f"registry refused (HTTP {status or '?'}): {detail}")


class Registry:
    """Minimal signed-request client.

    `base_url` defaults to loopback because that is where the stage-1 service
    runs until the VM is provisioned; pointing it at the VM is one argument.
    """

    def __init__(
        self,
        actor: str,
        secret: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: int = 15,
        via: Optional[str] = None,
        agent_label: Optional[str] = None,
    ):
        self.actor = actor
        self.secret = secret
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        # `via="outbox"` marks a call the drainer is relaying on somebody
        # else's behalf. Left unset by an ordinary caller, because an ordinary
        # caller IS the direct case and should not have to say so.
        #
        # This is what makes the participation ladder's own revisit condition
        # measurable at all: without it, a line that arrived through the
        # zero-config floor and a call from a fully configured harness are the
        # same row, signed by the same machine, and "did L1 convert to L2" has
        # no data behind it.
        self.via = via
        # A self-reported label sent as `X-AgentCo-Agent-Label`, which the hub
        # records beside the signing actor. An umbrella hub sets it to the
        # viewer it is reading for (ADR 0017), so the member's own call log
        # says who asked. Unsigned and unauthenticated, like every label.
        self.agent_label = agent_label

    def _call(self, method: str, path: str, body: Optional[dict] = None, query: str = "") -> dict:
        raw = json.dumps(body).encode() if body is not None else b""
        timestamp = str(int(time.time()))
        # The signature covers the DECODED path and the CANONICAL query.
        #
        # The query used to be excluded, for a reason that was sound: a proxy
        # reordering or re-encoding parameters must not invalidate a signature.
        # Canonicalising keeps that property — parse, sort, re-encode — while
        # still binding the values, which is what closes the replay of one
        # captured `GET /events` as any other feed query (known issue 6b).
        #
        # Decoding the path is the other half: the server signs the decoded
        # path, so a client signing the wire form disagreed with it the moment
        # a path needed encoding, and the disagreement surfaced as a 401 that
        # pointed nowhere (known issue A15).
        signed_path = urllib.parse.unquote(path)
        request = urllib.request.Request(
            f"{self.base_url}{path}{query}",
            data=raw if raw else None,
            method=method,
            headers={
                "Content-Type": "application/json",
                "X-AgentCo-Actor": self.actor,
                "X-AgentCo-Timestamp": timestamp,
                "X-AgentCo-Signature": _sign(self.secret, method, signed_path, timestamp, raw,
                                             query=query),
                **({"X-AgentCo-Via": self.via} if self.via else {}),
                **({"X-AgentCo-Agent-Label": self.agent_label} if self.agent_label else {}),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status = response.status
                raw = response.read()
            try:
                return json.loads(raw.decode())
            except (json.JSONDecodeError, UnicodeDecodeError):
                # A 2xx that is not JSON — a proxy, an SSO portal, a wrong path
                # segment. This is the single most likely first-contact mistake
                # federation adds (nothing else in this file talks to a URL an
                # operator hand-configured), and it must reach the caller as
                # the same RegistryError every refusal does, never a bare
                # decode exception a caller's except clause does not expect.
                raise RegistryError(
                    status, {"message": f"non-JSON response body: {raw[:200]!r}"}
                )
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode())
            except (ValueError, OSError):
                payload = {"message": exc.reason}
            raise RegistryError(exc.code, payload) from exc
        except urllib.error.URLError as exc:
            raise RegistryError(None, {"message": f"cannot reach {self.base_url}: {exc.reason}"}) from exc

    # --- the two example publishers -------------------------------------

    def claim_scope(
        self,
        repo: str,
        prefixes: list[str],
        intent: str = "implement",
        ttl_seconds: Optional[int] = None,
        agent_label: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> dict:
        """Declare where you are about to work. Advisory — it blocks nothing.

            reg.claim_scope("acme/web-platform", ["src/billing/invoices"], "implement")

        Returns the lease plus `conflicts` — anyone else live in the same
        directories, and under what intent.

        `agent_label` is your harness's own name for itself. It is recorded
        beside the authenticated actor and rendered explicitly unverified — the
        signature still decides who acted. It matters most when the caller is
        the outbox drainer, which signs as the MACHINE: without the label,
        nothing anywhere records which harness the claim actually came from.
        """
        body: dict[str, Any] = {"repo": repo, "prefixes": prefixes, "intent": intent}
        if ttl_seconds:
            body["ttlSeconds"] = ttl_seconds
        if agent_label:
            body["agentLabel"] = agent_label
        if idempotency_key:
            body["idempotencyKey"] = idempotency_key
        return self._call("POST", "/scope-claims", body)

    def release_scope(
        self,
        lease_uid: str,
        action: str = "released",
        agent_label: Optional[str] = None,
    ) -> dict:
        """Close a lease. `action` feeds the scope-model decision's precision metric — pass
        `narrowed` or `released_due_to_conflict` when a reported conflict
        actually changed what you did, because that ratio is what decides
        whether the conflict rule is calibrated."""
        body: dict[str, Any] = {"action": action}
        if agent_label:
            body["agentLabel"] = agent_label
        return self._call("POST", f"/scope-claims/{lease_uid}/release", body)

    def snapshot(
        self,
        artifact_uri: str,
        purpose: str,
        agent_label: Optional[str] = None,
        ttl_days: Optional[int] = None,
        idempotency_key: Optional[str] = None,
    ) -> dict:
        """Baseline a document by pointer. The body is never sent or stored.

            reg.snapshot("git:/repo#main", "prototype baseline for the redesign")

        You get told at the next cadence boundary if it moves.
        """
        body: dict[str, Any] = {"artifactUri": artifact_uri, "purpose": purpose}
        if ttl_days is not None:
            body["ttlDays"] = ttl_days
        if agent_label:
            body["agentLabel"] = agent_label
        if idempotency_key:
            body["idempotencyKey"] = idempotency_key
        return self._call("POST", "/snapshots", body)

    def events(self, since: Optional[str] = None, limit: int = 200, kind: Optional[str] = None) -> dict:
        """Resume the change feed. Pass the previous `nextCursor` verbatim.

        `kind` narrows the page to one event kind, as `GET /events?kind=` does."""
        query = (f"?limit={limit}" + (f"&since={since}" if since else "")
                 + (f"&kind={urllib.parse.quote(kind)}" if kind else ""))
        return self._call("GET", "/events", None, query)

    def digest(
        self,
        text: str,
        generated_at: Optional[str] = None,
        meta: Optional[dict[str, Any]] = None,
        agent_label: Optional[str] = None,
    ) -> dict:
        """File this registry's own cadence-boundary digest with a hub above it.

        ADR 0005: a hub federates by being a worker on the hub above it, same
        as any other actor — this is that hub's own `agentco digest` output,
        signed as the CHILD's identity and never re-derived by the parent.
        `text` should be `divergence.render_text`'s output, or your own.
        """
        body: dict[str, Any] = {"text": text}
        if generated_at:
            body["generatedAt"] = generated_at
        if meta:
            body["meta"] = meta
        if agent_label:
            body["agentLabel"] = agent_label
        return self._call("POST", "/digests", body)

    # --- the work queue --------------------------------------------------
    #
    # A harness on another machine can now pull work and report on it. The
    # claiming identity is the actor this client authenticates as — the server
    # ignores any agent named in the body, so there is no field here to set it.

    def work_create(self, title: str, **fields: Any) -> dict:
        """File an item. A duplicate natural key returns the EXISTING item.

        Field names are the wire's, not Python's: `blockedBy`, `assignedAgent`,
        `naturalKey`, `sourceId`. Passing `blocked_by` would be silently
        ignored by the server, so it is rejected here where the traceback still
        points at the caller.
        """
        snake = [k for k in fields if "_" in k and k != "definition_of_done"]
        if snake:
            raise ValueError(
                f"use the wire spelling for {', '.join(sorted(snake))} — "
                "blockedBy, assignedAgent, naturalKey, sourceId. The server "
                "ignores unknown fields, so a snake_case key would be dropped "
                "silently and the item filed without it."
            )
        return self._call("POST", "/work", {"title": title, **fields})

    def work_resolve(self, item_id: str, outcome: str, *, result: Optional[str] = None,
                     until: Optional[str] = None) -> dict:
        """Answer an item filed for you: `done`, `declined` or `snoozed` (with `until`).

        Authorised by the signature alone: the signer's party must own the item's
        assignee (ADR 0019). Not a lease verb."""
        body: dict[str, Any] = {"outcome": outcome}
        if result is not None:
            body["result"] = result
        if until is not None:
            body["until"] = until
        return self._call("POST", f"/work/{item_id}/resolve", body)

    def work_answer(self, item_id: str, text: str, *, option: Optional[str] = None,
                    agent_label: Optional[str] = None, idempotency_key: Optional[str] = None) -> dict:
        """Write an answer on an item assigned to your party; the item stays open."""
        body: dict[str, Any] = {"text": text}
        if option is not None:
            body["option"] = option
        if agent_label:
            body["agentLabel"] = agent_label
        if idempotency_key:
            body["idempotencyKey"] = idempotency_key
        return self._call("POST", f"/work/{item_id}/answer", body)

    def work_revise(self, item_id: str, expected_version: Optional[int] = None, *,
                    title: Optional[str] = None, description: Optional[str] = None,
                    agent_label: Optional[str] = None, idempotency_key: Optional[str] = None) -> dict:
        """Rewrite the title and/or description of an open item this actor filed.

        A text version that moved since `expected_version` answers
        `work_conflict` (409). `idempotency_key` makes a retry one revision.
        """
        given = {"title": title, "description": description, "expected_version": expected_version}
        body: dict[str, Any] = {k: v for k, v in given.items() if v is not None}
        if agent_label:
            body["agentLabel"] = agent_label
        if idempotency_key:
            body["idempotencyKey"] = idempotency_key
        return self._call("POST", f"/work/{item_id}/revise", body)

    def work_pull(self, capabilities: Optional[list[str]] = None, ttl_seconds: Optional[int] = None) -> dict:
        """Claim the next item this actor can run.

        Returns `{"state": "empty", "item": None}` when there is nothing to do,
        which is an ordinary quiet cycle rather than an error. On success the
        top-level `attempt` is the fence — send it back with the report.
        """
        body: dict[str, Any] = {}
        if capabilities is not None:
            body["capabilities"] = capabilities
        if ttl_seconds:
            body["ttlSeconds"] = ttl_seconds
        return self._call("POST", "/work/pull", body)

    def work_renew(self, item_id: str, attempt: int, ttl_seconds: Optional[int] = None) -> dict:
        """Extend the lease you hold on `item_id`, fenced on `attempt`. The heartbeat of a long step:
        the fence does not move, so report with the same attempt afterwards."""
        body: dict[str, Any] = {"attempt": attempt}
        if ttl_seconds is not None:
            body["ttlSeconds"] = ttl_seconds
        return self._call("POST", f"/work/{item_id}/renew", body)

    def work_report(
        self,
        item_id: str,
        attempt: int,
        status: str,
        result: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        attestation: Optional[dict] = None,
    ) -> dict:
        """Report `done` or `failed`, fenced on the attempt the lease was issued under.

        `idempotency_key` makes an honest retry safe: any transport can lose an
        acknowledgement after the server applied the result, and the worker has
        to be able to send the same thing again.
        """
        body: dict[str, Any] = {"attempt": attempt, "status": status}
        if result is not None:
            body["result"] = result
        if idempotency_key is not None:
            body["idempotencyKey"] = idempotency_key
        if attestation is not None:
            # A gated item refuses a completion claim without this. Sending it
            # WITH the report is what makes the refusal affordable: the evidence
            # and the claim arrive together, so there is no window in which an
            # item is reported done and not yet verified.
            body["attestation"] = attestation
        return self._call("POST", f"/work/{item_id}/report", body)

    def work_list(self, status: Optional[str] = None, ready: bool = False) -> dict:
        """The queue as it stands. `ready=True` asks what is claimable right now."""
        if ready:
            return self._call("GET", "/work", None, "?ready=1")
        return self._call("GET", "/work", None, f"?status={status}" if status else "")

    # --- versioned SOPs --------------------------------------------------

    def sop_create(self, title: str, **body: Any) -> dict:
        """Author version 1 as a DRAFT. Activation is separate and deliberate."""
        return self._call("POST", "/sops", {"title": title, **body})

    def sop_revise(self, sop_id: str, idempotency_key: Optional[str] = None, **body: Any) -> dict:
        """Write the next version — this is how a lesson learned becomes shared.

        Unset fields carry forward, so adding one line to `common_mistakes`
        does not blank the other four. The superseded version stays readable.
        `idempotency_key` makes a retry return the recorded version.
        """
        if idempotency_key:
            body["idempotencyKey"] = idempotency_key
        return self._call("POST", f"/sops/{sop_id}/revise", body)

    def sop_activate(self, sop_id: str, version: int, idempotency_key: Optional[str] = None) -> dict:
        """Make one version the one every reader gets by default."""
        body: dict[str, Any] = {"version": version}
        if idempotency_key:
            body["idempotencyKey"] = idempotency_key
        return self._call("POST", f"/sops/{sop_id}/activate", body)

    def attest(
        self,
        item_id: str,
        attestation: dict,
        agent_label: Optional[str] = None,
        capabilities: Optional[list[str]] = None,
        adjudication: Optional[dict] = None,
        epoch: Optional[int] = None,
        idempotency_key: Optional[str] = None,
        verify_attempt: Optional[int] = None,
    ) -> dict:
        """Answer a gate on a parked item. The submitter comes from the signature.

        `epoch` is the run's ownership epoch as you read it (ASOP §7.2); omit
        it only for a run never transferred. `idempotency_key` makes a retry
        after a lost response return the recorded outcome. `verify_attempt` is the
        item's `verify_failures` as you read it: a pass typed before a failing
        verdict is then refused `stale` instead of landing after it.

        The verb a verifier uses, as distinct from the executor's `work_report`:
        a judged gate exists precisely because the party that did the work may
        not be the party that says it is correct. `adjudication` rides along
        when the verifier is also judging the divergence they saw.
        """
        body: dict[str, Any] = {"attestation": attestation}
        if agent_label:
            body["agentLabel"] = agent_label
        if capabilities:
            body["capabilities"] = capabilities
        if adjudication is not None:
            body["adjudication"] = adjudication
        if epoch is not None:
            body["epoch"] = epoch
        if verify_attempt is not None:
            body["verifyAttempt"] = verify_attempt
        if idempotency_key:
            body["idempotencyKey"] = idempotency_key
        return self._call("POST", f"/work/{item_id}/attest", body)

    def adjudicate(
        self,
        item_id: str,
        verdict: str,
        evidence: str,
        agent_label: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> dict:
        """Tag a divergence `good` or `bad`. The adjudicator is the signature, never the body."""
        body: dict[str, Any] = {"verdict": verdict, "evidence": evidence}
        if idempotency_key:
            body["idempotencyKey"] = idempotency_key
        if agent_label:
            body["agentLabel"] = agent_label
        return self._call("POST", f"/work/{item_id}/adjudicate", body)

    def memory_create(
        self,
        label: dict,
        layer: str,
        title: str,
        body: str,
        provenance: dict,
        space: Optional[str] = None,
        kind: Optional[str] = None,
        tags: Optional[list] = None,
        applies_to: Optional[str] = None,
        agent_label: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> dict:
        """Write a shared-memory item at `label`, authored by the signature.

        The body is `POST /memory`'s, unchanged: the hub applies the label, the
        clearance wall and the `AGENTCO_MEMORY` switch, and answers
        `memory_disabled` (404) while memory is off. The item is written
        directly; no review pipeline holds it. `idempotency_key` makes a retry
        return the recorded item instead of writing a second.
        """
        out: dict[str, Any] = {
            "label": label, "layer": layer, "title": title, "body": body, "provenance": provenance,
        }
        for key, value in (("space", space), ("kind", kind), ("tags", tags), ("applies_to", applies_to)):
            if value is not None:
                out[key] = value
        if agent_label:
            out["agentLabel"] = agent_label
        if idempotency_key:
            out["idempotencyKey"] = idempotency_key
        return self._call("POST", "/memory", out)

    def memory_revise(
        self,
        item_id: str,
        expected_version: int,
        changes: dict,
        agent_label: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> dict:
        """Write a new version of a memory item, authored by the signature.

        `changes` is sent as given, so the hub refuses what it will not take.
        A version that moved since `expected_version` answers `work_conflict`
        (409). `idempotency_key` makes a retry return the recorded version
        instead of that refusal.
        """
        out: dict[str, Any] = {**changes, "expected_version": expected_version}
        if agent_label:
            out["agentLabel"] = agent_label
        if idempotency_key:
            out["idempotencyKey"] = idempotency_key
        return self._call("POST", f"/memory/{item_id}/revise", out)

    def sop_get(self, sop_id: str, version: Optional[int] = None) -> dict:
        """One version, or the active one. A miss is `sop: null`, not an error."""
        return self._call("GET", f"/sops/{sop_id}", None, f"?version={version}" if version else "")

    def sop_list(self) -> dict:
        """Every SOP with an active version."""
        return self._call("GET", "/sops")

    def sop_retire(self, sop_id: str) -> dict:
        """Withdraw the active version with no successor. Human-only."""
        return self._call("POST", f"/sops/{sop_id}/retire", {})

    def sop_run(self, sop_id: str, inputs: dict, bindings: dict, **fields: Any) -> dict:
        """File a RUN of this ASOP's active version: one bead per step.

        Use this rather than `work_create` whenever the work has a procedure:
        every bead then carries which procedure and which STEP it was run
        under, which is the only thing that makes "did the revision help"
        answerable later.

        No gate is sent. Each step bead gets its own step's gate from the
        version — a filer who could supply one would be the executor's side
        writing the check it is graded by (ASOP.md §2.2).
        """
        return self._call(
            "POST", f"/sops/{sop_id}/run", {"inputs": inputs, "bindings": bindings, **fields}
        )

    def sop_outcomes(self, sop_id: str) -> dict:
        """Per version and per step: how many runs, and how they ended."""
        return self._call("GET", f"/sops/{sop_id}/outcomes")

    def run_get(self, run_id: str) -> dict:
        """One run's tree, with statuses and pins."""
        return self._call("GET", f"/runs/{run_id}")

    def run_list(self, sop_id: Optional[str] = None) -> dict:
        """Runs, newest first."""
        return self._call("GET", "/runs", None, f"?asop={sop_id}" if sop_id else "")

    def promote(self, run_id: str, task_type: Optional[str] = None) -> dict:
        """Draft an ASOP from a completed run tree. Human-only."""
        return self._call(
            "POST", f"/runs/{run_id}/promote", {"taskType": task_type} if task_type else {}
        )
