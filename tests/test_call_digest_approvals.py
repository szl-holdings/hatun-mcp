# SPDX-License-Identifier: Apache-2.0
"""Offline deterministic tests for exact-call receipts and approvals."""
from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
import json
import os
import time
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from hatun_mcp.governance import DsseSigner
from hatun_mcp.policy.approvals import (
    Approval,
    ApprovalRegistry,
    validate_approval_certificate,
)
from hatun_mcp.receipts.call_digest import (
    CANONICALIZATION,
    PAYLOAD_TYPE,
    CallChain,
    call_digest,
    canonical_bytes,
    verify_bundle,
    verify_chain,
)

CALL = call_digest(tool_name="ledger.write", tool_input={"amount": 1},
                   session_id="session-1")
OUTCOME = hashlib.sha256(b"outcome").hexdigest()
POLICY = hashlib.sha256(b"policy").hexdigest()
AUDIENCE = "tenant:alpha:operator"
KWARGS = dict(call_digest=CALL, audience=AUDIENCE, scopes={"write", "read"},
              nonce="nonce-1", idempotency_key="key-1", now=100)


def make_approval(approver_id: str = "alice", **changes) -> Approval:
    values = dict(
        approval_id=f"approval-{approver_id}", call_digest=CALL,
        audience=AUDIENCE, scopes=frozenset({"read", "write"}),
        nonce="nonce-1", idempotency_key="key-1", expiry=100,
        approver=approver_id, issued_at=50,
    )
    values.update(changes)
    return Approval(**values)


def two_approvals(**changes) -> list[Approval]:
    return [make_approval("alice", **changes), make_approval("bob", **changes)]


def receipt_sequence(chain: CallChain) -> list[dict]:
    receipts = []
    for index in range(3):
        receipts.append(chain.emit(
            call_digest=hashlib.sha256(f"call-{index}".encode()).hexdigest(),
            outcome_digest=hashlib.sha256(f"out-{index}".encode()).hexdigest(),
            policy_digest=POLICY, expiry=1000 + index, now=100 + index,
        ).to_dict())
    return receipts


class CanonicalDigestTests(unittest.TestCase):
    def test_same_call_is_deterministic(self):
        first = call_digest(tool_name="tool", tool_input={"x": 1},
                            session_id="s")
        second = call_digest(tool_name="tool", tool_input={"x": 1},
                             session_id="s")
        self.assertEqual(first, second)
        self.assertRegex(first, r"[0-9a-f]{64}\Z")

    def test_input_key_order_does_not_matter(self):
        first = call_digest(tool_name="tool", tool_input={"a": 1, "b": 2},
                            session_id="s")
        second = call_digest(tool_name="tool", tool_input={"b": 2, "a": 1},
                             session_id="s")
        self.assertEqual(first, second)

    def test_nested_key_order_does_not_matter(self):
        first = call_digest(tool_name="tool", session_id="s",
                            tool_input={"x": [{"a": 1, "b": 2}]})
        second = call_digest(tool_name="tool", session_id="s",
                             tool_input={"x": [{"b": 2, "a": 1}]})
        self.assertEqual(first, second)

    def test_canonical_profile_and_encoding(self):
        self.assertEqual(CANONICALIZATION, "szl-call-digest-json-v1")
        self.assertEqual(canonical_bytes({"z": 1, "a": "\u00e9"}),
                         b'{"a":"\\u00e9","z":1}')

    def test_nonfinite_float_raises_value_error(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    call_digest(tool_name="tool", tool_input={"x": value},
                                session_id="s")
                with self.assertRaises(ValueError):
                    canonical_bytes([value])

    def test_non_dict_input_raises_value_error(self):
        for value in (None, [], "input", 1):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    call_digest(tool_name="tool", tool_input=value,
                                session_id="s")

    def test_empty_or_nonstring_identity_raises_value_error(self):
        for name, session in (("", "s"), (None, "s"), ("tool", ""),
                              ("tool", None), (1, "s"), ("tool", 1)):
            with self.subTest(name=name, session=session):
                with self.assertRaises(ValueError):
                    call_digest(tool_name=name, tool_input={}, session_id=session)

    def test_nonstring_json_keys_raise_value_error(self):
        for value in ({1: "integer"}, {True: "boolean"}, {None: "null"}):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    call_digest(tool_name="tool", tool_input=value,
                                session_id="s")

    def test_changing_each_call_identity_changes_digest(self):
        base = dict(tool_name="tool", tool_input={"x": 1}, session_id="s")
        original = call_digest(**base)
        for changes in ({"tool_name": "other"}, {"session_id": "other"},
                        {"tool_input": {"x": 2}}):
            with self.subTest(changes=changes):
                self.assertNotEqual(original, call_digest(**(base | changes)))


class CallChainTests(unittest.TestCase):
    def test_three_emits_link_parents_and_sequence(self):
        chain = CallChain()
        bundles = receipt_sequence(chain)
        self.assertEqual([item["sequence"] for item in bundles], [0, 1, 2])
        self.assertEqual(bundles[0]["parent_digest"], CallChain.GENESIS)
        self.assertEqual(bundles[1]["parent_digest"], bundles[0]["bundle_digest"])
        self.assertEqual(bundles[2]["parent_digest"], bundles[1]["bundle_digest"])
        self.assertTrue(chain.verify())
        self.assertTrue(verify_chain(
            bundles, expected_head=bundles[-1]["bundle_digest"]))

    def test_bundle_digest_recomputes(self):
        bundle = CallChain().emit(call_digest=CALL, outcome_digest=OUTCOME,
                                  policy_digest=POLICY, expiry=7).to_dict()
        material = b"".join(bytes.fromhex(bundle[field]) for field in (
            "parent_digest", "call_digest", "outcome_digest", "policy_digest"))
        expected = hashlib.sha256(
            bundle["sequence"].to_bytes(8, "big") + material
            + (7).to_bytes(8, "big")
            + bundle["issued_at"].to_bytes(8, "big")).hexdigest()
        self.assertEqual(bundle["bundle_digest"], expected)
        self.assertTrue(verify_bundle(bundle))

    def test_receipt_dict_has_exact_keys_and_detached_data(self):
        receipt = CallChain().emit(call_digest=CALL, outcome_digest=OUTCOME,
                                   policy_digest=POLICY, expiry=7, now=10)
        expected = {"sequence", "call_digest", "outcome_digest", "policy_digest",
                    "expiry", "parent_digest", "bundle_digest", "issued_at"}
        self.assertEqual(set(receipt.to_dict()), expected)
        self.assertEqual(receipt.issued_at, 10)
        self.assertIsNotNone(receipt.to_dict().get("parent_digest"))
        self.assertNotIn("dsse", receipt.to_dict())
        self.assertNotIn("sequence", {})

    def test_tampered_core_fields_fail_verification(self):
        original = CallChain().emit(call_digest=CALL, outcome_digest=OUTCOME,
                                    policy_digest=POLICY, expiry=7).to_dict()
        changes = {
            "call_digest": POLICY, "outcome_digest": CALL,
            "policy_digest": OUTCOME, "expiry": 8, "parent_digest": POLICY,
            "bundle_digest": POLICY, "sequence": 5, "issued_at": 11,
        }
        for field, value in changes.items():
            with self.subTest(field=field):
                altered = original | {field: value}
                self.assertFalse(verify_bundle(altered))

    def test_wrong_expected_parent_fails(self):
        bundle = CallChain().emit(call_digest=CALL, outcome_digest=OUTCOME,
                                  policy_digest=POLICY, expiry=7).to_dict()
        self.assertFalse(verify_bundle(bundle, expected_parent=POLICY))

    def test_reordered_chain_fails(self):
        bundles = receipt_sequence(CallChain())
        head = bundles[-1]["bundle_digest"]
        self.assertFalse(verify_chain(
            [bundles[1], bundles[0], bundles[2]], expected_head=head))

    def test_truncated_chain_fails(self):
        bundles = receipt_sequence(CallChain())
        head = bundles[-1]["bundle_digest"]
        self.assertFalse(verify_chain(bundles[1:], expected_head=head))
        self.assertFalse(verify_chain([], expected_head=head))
        self.assertFalse(verify_chain(bundles[:-1], expected_head=head))
        self.assertTrue(verify_chain(
            bundles[:-1], expected_head=bundles[-2]["bundle_digest"]))

    def test_custom_genesis_is_honored(self):
        genesis = hashlib.sha256(b"custom genesis").hexdigest()
        bundle = CallChain(genesis_digest=genesis).emit(
            call_digest=CALL, outcome_digest=OUTCOME, policy_digest=POLICY,
            expiry=7).to_dict()
        self.assertTrue(verify_bundle(bundle, expected_parent=genesis))
        self.assertFalse(verify_bundle(bundle))
        self.assertTrue(verify_chain([bundle], expected_head=bundle["bundle_digest"],
                                     genesis=genesis))

    def test_bad_hex_length_raises_on_emit(self):
        chain = CallChain()
        for field in ("call_digest", "outcome_digest", "policy_digest"):
            with self.subTest(field=field):
                values = dict(call_digest=CALL, outcome_digest=OUTCOME,
                              policy_digest=POLICY, expiry=7)
                values[field] = "ab" * 31
                with self.assertRaises(ValueError):
                    chain.emit(**values)

    def test_expiry_and_genesis_validation(self):
        chain = CallChain()
        for expiry in (-1, True, 1.0, 1 << 64):
            with self.subTest(expiry=expiry):
                with self.assertRaises(ValueError):
                    chain.emit(call_digest=CALL, outcome_digest=OUTCOME,
                               policy_digest=POLICY, expiry=expiry)
        with self.assertRaises(ValueError):
            CallChain(genesis_digest="not-hex")

    def test_malformed_bundles_return_false_not_raise(self):
        original = CallChain().emit(call_digest=CALL, outcome_digest=OUTCOME,
                                    policy_digest=POLICY, expiry=7).to_dict()
        cases = [None, [], {}, original | {"dsse": None},
                 original | {"unexpected": 1}, original | {"sequence": True}]
        for case in cases:
            with self.subTest(case=case):
                self.assertFalse(verify_bundle(case))

    def test_verifier_handles_missing_and_wrong_typed_fields(self):
        original = CallChain().emit(call_digest=CALL, outcome_digest=OUTCOME,
                                    policy_digest=POLICY, expiry=7).to_dict()
        for field in tuple(original):
            with self.subTest(missing=field):
                altered = deepcopy(original)
                del altered[field]
                self.assertFalse(verify_bundle(altered))
        for field in ("expiry", "issued_at", "sequence"):
            with self.subTest(field=field):
                self.assertFalse(verify_bundle(original | {field: "bad"}))


class DsseReceiptTests(unittest.TestCase):
    def setUp(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        pem = self.key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode()
        self.environment = patch.dict(os.environ, {
            "HATUN_MCP_SIGNING_KEY": pem,
            "HATUN_MCP_SIGNING_KEY_PATH": "",
        }, clear=False)
        self.environment.start()
        self.signer = DsseSigner()
        self.assertEqual(self.signer.mode, "ECDSA-P256")

    def tearDown(self):
        self.environment.stop()

    def signed_bundle(self):
        return CallChain().emit(call_digest=CALL, outcome_digest=OUTCOME,
                                policy_digest=POLICY, expiry=7, now=100,
                                signer=self.signer).to_dict()

    def test_real_dsse_signature_verifies(self):
        bundle = self.signed_bundle()
        self.assertEqual(bundle["dsse"]["payloadType"], PAYLOAD_TYPE)
        self.assertEqual(len(bundle["dsse"]["signatures"]), 1)
        self.assertTrue(verify_bundle(bundle))
        self.assertTrue(verify_chain(
            [bundle], expected_head=bundle["bundle_digest"]))
        self.assertEqual(json.loads(base64.b64decode(
            bundle["dsse"]["payload"]))["call_digest"], CALL)

    def test_tampered_signed_payload_field_fails(self):
        original = self.signed_bundle()
        for field, value in (("call_digest", POLICY), ("outcome_digest", CALL),
                             ("policy_digest", OUTCOME), ("expiry", 8),
                             ("parent_digest", POLICY)):
            with self.subTest(field=field):
                altered = deepcopy(original)
                altered[field] = value
                self.assertFalse(verify_bundle(altered))

    def test_unsigned_bundle_is_structural_only(self):
        bundle = self.signed_bundle()
        del bundle["dsse"]
        self.assertTrue(verify_bundle(bundle))
        bundle["dsse"] = None
        self.assertFalse(verify_bundle(bundle))

    def test_tampered_signature_and_payload_encoding_fail(self):
        original = self.signed_bundle()
        for field in ("payload", "public_key_pem"):
            with self.subTest(field=field):
                altered = deepcopy(original)
                altered["dsse"][field] = "not-base64"
                self.assertFalse(verify_bundle(altered))
        altered = deepcopy(original)
        altered["dsse"]["signatures"][0]["sig"] = "not-base64"
        self.assertFalse(verify_bundle(altered))

    def test_wrong_payload_type_and_signature_count_fail(self):
        original = self.signed_bundle()
        for envelope in ({"payloadType": "wrong"}, {"signatures": []},
                         {"signatures": [{}, {}]}):
            with self.subTest(envelope=envelope):
                altered = deepcopy(original)
                altered["dsse"].update(envelope)
                self.assertFalse(verify_bundle(altered))

    def test_placeholder_signer_fails_closed(self):
        with patch.dict(os.environ, {"HATUN_MCP_SIGNING_KEY": "",
                                     "HATUN_MCP_SIGNING_KEY_PATH": ""}):
            with self.assertRaises(ValueError):
                CallChain().emit(call_digest=CALL, outcome_digest=OUTCOME,
                                 policy_digest=POLICY, expiry=7,
                                 signer=DsseSigner())

    def test_unavailable_cryptography_rejects_signed_bundle(self):
        bundle = self.signed_bundle()
        with patch("hatun_mcp.receipts.call_digest._CRYPTO", False):
            self.assertFalse(verify_bundle(bundle))
            with self.assertRaises(ValueError):
                CallChain().emit(call_digest=CALL, outcome_digest=OUTCOME,
                                 policy_digest=POLICY, expiry=7,
                                 signer=self.signer)


class ApprovalValidationTests(unittest.TestCase):
    def test_two_distinct_approvers_allow_exact_call(self):
        decision = validate_approval_certificate(two_approvals(), **KWARGS)
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.reason, "APPROVED")
        self.assertEqual(decision.approvers, ["alice", "bob"])

    def test_empty_approvals_deny(self):
        decision = validate_approval_certificate([], **KWARGS)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "APPROVALS_EMPTY")

    def test_one_approver_requires_two_person(self):
        decision = validate_approval_certificate([make_approval("alice")], **KWARGS)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "TWO_PERSON_REQUIRED")

    def test_same_approver_twice_is_duplicate(self):
        approvals = [make_approval("alice"), make_approval("alice")]
        decision = validate_approval_certificate(approvals, **KWARGS)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "DUPLICATE_APPROVER")

    def test_call_digest_mismatch_denies(self):
        approvals = two_approvals(call_digest=OUTCOME)
        decision = validate_approval_certificate(approvals, **KWARGS)
        self.assertEqual(decision.reason, "CALL_DIGEST_MISMATCH")
        self.assertFalse(decision.allowed)

    def test_audience_mismatch_denies(self):
        approvals = two_approvals(audience="tenant:alpha:other")
        decision = validate_approval_certificate(approvals, **KWARGS)
        self.assertEqual(decision.reason, "AUDIENCE_MISMATCH")
        self.assertFalse(decision.allowed)

    def test_cross_tenant_audience_denies_confused_deputy(self):
        approvals = two_approvals(audience="tenant:beta:operator")
        decision = validate_approval_certificate(approvals, **KWARGS)
        self.assertEqual(decision.reason, "AUDIENCE_MISMATCH_CROSS_TENANT")
        self.assertFalse(decision.allowed)

    def test_nonce_mismatch_denies(self):
        decision = validate_approval_certificate(
            two_approvals(nonce="nonce-2"), **KWARGS)
        self.assertEqual(decision.reason, "NONCE_MISMATCH")
        self.assertFalse(decision.allowed)

    def test_idempotency_mismatch_denies(self):
        decision = validate_approval_certificate(
            two_approvals(idempotency_key="key-2"), **KWARGS)
        self.assertEqual(decision.reason, "IDEMPOTENCY_KEY_MISMATCH")
        self.assertFalse(decision.allowed)

    def test_expiry_is_inclusive_and_then_denies(self):
        boundary = validate_approval_certificate(two_approvals(), **KWARGS)
        self.assertTrue(boundary.allowed)
        decision = validate_approval_certificate(
            two_approvals(), **(KWARGS | {"now": 101}))
        self.assertEqual(decision.reason, "EXPIRED")
        self.assertFalse(decision.allowed)

    def test_missing_scope_denies_even_with_union(self):
        approvals = [make_approval("alice", scopes=frozenset({"read"})),
                     make_approval("bob", scopes=frozenset({"write"}))]
        self.assertTrue(validate_approval_certificate(approvals, **KWARGS).allowed)
        decision = validate_approval_certificate(
            approvals, **(KWARGS | {"scopes": {"delete"}}))
        self.assertEqual(decision.reason, "SCOPE_NOT_GRANTED")
        self.assertFalse(decision.allowed)

    def test_exactly_two_distinct_approvers_are_required(self):
        approvals = two_approvals() + [make_approval("carol")]
        decision = validate_approval_certificate(approvals, **KWARGS)
        self.assertEqual(decision.reason, "TWO_PERSON_REQUIRED")
        self.assertFalse(decision.allowed)

    def test_first_field_mismatch_wins(self):
        approvals = two_approvals(call_digest=OUTCOME, nonce="nonce-2",
                                  expiry=99)
        decision = validate_approval_certificate(approvals, **KWARGS)
        self.assertEqual(decision.reason, "CALL_DIGEST_MISMATCH")

    def test_malformed_approval_fields_raise_value_error(self):
        changes = [
            {"approval_id": ""}, {"call_digest": "abc"}, {"audience": ""},
            {"scopes": {1}}, {"scopes": "write"}, {"nonce": ""},
            {"idempotency_key": ""}, {"expiry": "100"}, {"expiry": True},
            {"approver": ""}, {"issued_at": 1.5},
        ]
        for change in changes:
            with self.subTest(change=change):
                approvals = [make_approval("alice", **change), make_approval("bob")]
                with self.assertRaises(ValueError):
                    validate_approval_certificate(approvals, **KWARGS)

    def test_malformed_request_fields_raise_value_error(self):
        cases = [
            {"call_digest": "not-a-digest"}, {"audience": ""},
            {"scopes": {"write", 1}}, {"scopes": "write"},
            {"scopes": [["unhashable"]]}, {"nonce": ""},
            {"idempotency_key": ""}, {"now": True}, {"now": -1},
        ]
        for change in cases:
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    validate_approval_certificate(two_approvals(), **(KWARGS | change))

    def test_malformed_approval_containers_raise_value_error(self):
        for approvals in (None, {}, "approval", [object()], [None]):
            with self.subTest(approvals=approvals):
                with self.assertRaises(ValueError):
                    validate_approval_certificate(approvals, **KWARGS)

    def test_validator_is_pure(self):
        approvals = two_approvals()
        before = [(item.approver, item.scopes, item.expiry) for item in approvals]
        validate_approval_certificate(approvals, **KWARGS)
        validate_approval_certificate(approvals, **KWARGS)
        self.assertEqual(before, [(item.approver, item.scopes, item.expiry)
                                  for item in approvals])


class ApprovalRegistryTests(unittest.TestCase):
    def setUp(self):
        self.registry = ApprovalRegistry(now=lambda: 100)

    def request(self, **changes):
        values = dict(KWARGS)
        values.pop("now")
        values.update(approvals=two_approvals())
        values.update(changes)
        return self.registry.require(**values)

    def test_first_allowed_call_succeeds(self):
        decision = self.request(payment_proof={"payment": "ignored"})
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.approvers, ["alice", "bob"])

    def test_nonce_replay_is_denied(self):
        self.assertTrue(self.request().allowed)
        approvals = two_approvals(idempotency_key="key-2")
        decision = self.request(idempotency_key="key-2", approvals=approvals)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "NONCE_REPLAY")

    def test_idempotency_replay_is_denied(self):
        self.assertTrue(self.request().allowed)
        approvals = two_approvals(nonce="nonce-2")
        decision = self.request(nonce="nonce-2", approvals=approvals)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "IDEMPOTENCY_REPLAY")

    def test_denied_attempt_does_not_consume_replay_values(self):
        self.assertEqual(self.request(approvals=[make_approval("alice")]).reason,
                         "TWO_PERSON_REQUIRED")
        self.assertTrue(self.request().allowed)

    def test_payment_proof_only_is_never_authorization(self):
        decision = self.request(approvals=[], payment_proof={"x402": "proof"})
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "X402_PAYMENT_IS_NOT_AUTHORIZATION")

    def test_empty_without_payment_uses_normal_denial(self):
        self.assertEqual(self.request(approvals=[]).reason, "APPROVALS_EMPTY")

    def test_replay_namespace_is_per_audience(self):
        self.assertTrue(self.request().allowed)
        other = "tenant:beta:operator"
        approvals = two_approvals(audience=other)
        decision = self.request(audience=other, approvals=approvals)
        self.assertTrue(decision.allowed)

    def test_registry_rejects_malformed_input(self):
        with self.assertRaises(ValueError):
            self.request(call_digest="bad")
        with self.assertRaises(ValueError):
            ApprovalRegistry(now=100)


if __name__ == "__main__":
    unittest.main()


class AuditRegressionTests(unittest.TestCase):
    """Regressions for the dedicated audit must-fixes (LAP173B audit)."""

    def test_unsigned_sequence_tamper_rejected(self):
        bundle = CallChain().emit(call_digest=CALL, outcome_digest=OUTCOME,
                                  policy_digest=POLICY, expiry=7).to_dict()
        self.assertFalse(verify_bundle(bundle | {"sequence": 5}))

    def test_signed_sequence_tamper_rejected(self):
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode()
        with patch.dict(os.environ, {
            "HATUN_MCP_SIGNING_KEY": pem,
            "HATUN_MCP_SIGNING_KEY_PATH": "",
        }, clear=False):
            signer = DsseSigner()
            bundle = CallChain().emit(call_digest=CALL, outcome_digest=OUTCOME,
                                      policy_digest=POLICY, expiry=7, now=10,
                                      signer=signer).to_dict()
        self.assertTrue(verify_bundle(bundle))
        self.assertFalse(verify_bundle(bundle | {"sequence": 9}))

    def test_signed_issued_at_tamper_rejected(self):
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode()
        with patch.dict(os.environ, {
            "HATUN_MCP_SIGNING_KEY": pem,
            "HATUN_MCP_SIGNING_KEY_PATH": "",
        }, clear=False):
            signer = DsseSigner()
            bundle = CallChain().emit(call_digest=CALL, outcome_digest=OUTCOME,
                                      policy_digest=POLICY, expiry=7, now=10,
                                      signer=signer).to_dict()
        self.assertTrue(verify_bundle(bundle))
        self.assertFalse(verify_bundle(bundle | {"issued_at": 11}))

    def test_issued_at_tamper_rejected(self):
        bundle = CallChain().emit(call_digest=CALL, outcome_digest=OUTCOME,
                                  policy_digest=POLICY, expiry=7, now=10).to_dict()
        self.assertFalse(verify_bundle(bundle | {"issued_at": 11}))

    def test_trailing_truncation_detected(self):
        bundles = receipt_sequence(CallChain())
        head = bundles[-1]["bundle_digest"]
        self.assertFalse(verify_chain(bundles[:-1], expected_head=head))
        self.assertTrue(verify_chain(bundles, expected_head=head))

    def test_chain_verify_detects_removed_tail(self):
        chain = CallChain()
        receipt_sequence(chain)
        self.assertTrue(chain.verify())
        chain._bundles.pop()  # deliberate internal tamper to prove head binding
        self.assertFalse(chain.verify())

    def test_registry_default_clock_is_usable(self):
        registry = ApprovalRegistry()
        issued_at = int(time.time())
        approvals = [
            make_approval(approver, nonce="nonce-9", idempotency_key="key-9",
                          expiry=issued_at + 3600, issued_at=issued_at)
            for approver in ("alice", "bob")]
        decision = registry.require(
            call_digest=CALL, audience=AUDIENCE, scopes={"read"},
            nonce="nonce-9", idempotency_key="key-9", approvals=approvals)
        self.assertTrue(decision.allowed, decision.reason)
