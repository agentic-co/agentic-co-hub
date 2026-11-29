"""The shared outbox line-id derivation (hub 1.1; ADR 0013 section 3, harness scope item B6).

Two writers that derive an id from the same content must agree to the byte, because the id is the
hub's idempotency key. The vectors below were produced by the sibling runtime's own derivation, which
this one must keep matching until the runtime imports it instead.
"""

from __future__ import annotations

from agentco.outbox import Outbox, derive_line_id

CLAIM = {"repo": "checkout-service", "prefixes": ["src/payments/"], "intent": "refactor"}


def test_the_id_matches_the_vectors_the_runtime_used_to_derive_itself():
    assert derive_line_id("claim_scope", CLAIM) == "ob_a8774ed3b8b4e7a2"
    assert derive_line_id("work_report", {"itemId": "w-1", "status": "done"}, "att-2") == "ob_80325a442d704b94"


def test_the_id_is_content_derived_and_key_order_does_not_matter():
    reordered = {"intent": "refactor", "prefixes": ["src/payments/"], "repo": "checkout-service"}
    assert derive_line_id("claim_scope", CLAIM) == derive_line_id("claim_scope", reordered)
    assert derive_line_id("claim_scope", CLAIM) != derive_line_id("claim_scope", {**CLAIM, "intent": "x"})
    assert derive_line_id("claim_scope", CLAIM) != derive_line_id("snapshot", CLAIM)


def test_an_attempt_id_separates_a_retry_from_a_replay():
    assert derive_line_id("claim_scope", CLAIM, "a1") != derive_line_id("claim_scope", CLAIM, "a2")
    assert derive_line_id("claim_scope", CLAIM, None) == derive_line_id("claim_scope", CLAIM, "")


def test_push_with_an_attempt_id_derives_the_same_id_a_replay_would(tmp_path):
    box = Outbox(tmp_path)
    first = box.push("claim_scope", CLAIM, attempt_id="a1")
    again = box.push("claim_scope", CLAIM, attempt_id="a1")
    assert first["line_id"] == again["line_id"] == derive_line_id("claim_scope", CLAIM, "a1")


def test_push_keeps_its_old_defaults(tmp_path):
    box = Outbox(tmp_path)
    assert box.push("claim_scope", CLAIM, line_id="ob_mine")["line_id"] == "ob_mine"
    assert box.push("claim_scope", CLAIM)["line_id"] != box.push("claim_scope", CLAIM)["line_id"]
    assert box.push("claim_scope", CLAIM, line_id="ob_mine", attempt_id="a1")["line_id"] == "ob_mine"
