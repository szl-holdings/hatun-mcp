# SPDX-License-Identifier: Apache-2.0
"""Canonical call digests and hash-linked receipt bundles.

This is a Python JSON profile aligned with RFC 8785/JCS in code-point key
order and separators, not a claim of full JCS compatibility: number spelling
is Python's, with finite floats, and non-string keys are rejected. Signed
bundles carry a public key so verification needs no secret or network. That
proves integrity and key possession, not independently trusted signer
identity; an external key-identity binding is required. This in-memory chain
does not provide durable delivery, replay protection, or restart recovery.
The bundle digest covers every receipt field except dsse: sequence,
call_digest, outcome_digest, policy_digest, expiry, parent_digest, and
issued_at. The original sketch hashed a subset, which let tampered position
or issue time pass verification; this binding closes that gap (audit
must-fix). A supplied bundle list also cannot prove its own completeness:
trailing-record truncation is detectable only against the expected terminal
bundle digest, so verify_chain requires that commitment.
"""
from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import math
import re
from typing import Any, Optional

from ..governance import DsseSigner

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    _CRYPTO = True
except ImportError:  # pragma: no cover - depends on the runtime image
    _CRYPTO = False

CANONICALIZATION = "szl-call-digest-json-v1"
PAYLOAD_TYPE = "application/vnd.szl.hatun-mcp.call-receipt+v1"
GENESIS = "0" * 64
_DIGEST = re.compile(r"[0-9a-fA-F]{64}\Z")
_FIELDS = (
    "sequence", "call_digest", "outcome_digest", "policy_digest", "expiry",
    "parent_digest", "bundle_digest", "issued_at",
)


def canonical_bytes(value: Any) -> bytes:
    """Serialize finite JSON deterministically, rejecting ambiguous values."""

    def check(item: Any) -> None:
        if item is None or type(item) in (str, bool, int):
            return
        if type(item) is float and math.isfinite(item):
            return
        if type(item) is list:
            for child in item:
                check(child)
            return
        if type(item) is dict and all(type(key) is str for key in item):
            for child in item.values():
                check(child)
            return
        raise ValueError("call digest requires finite JSON with string keys")

    check(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("utf-8")


def call_digest(*, tool_name: str, tool_input: dict, session_id: str) -> str:
    """Hash the exact tool name, input, and session as 64 lowercase hex."""
    if (type(tool_name) is not str or not tool_name
            or type(session_id) is not str or not session_id
            or type(tool_input) is not dict):
        raise ValueError("invalid call digest identity")
    value = {"tool_name": tool_name, "tool_input": tool_input,
             "session_id": session_id}
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _hex64(value: Any, field: str) -> str:
    if type(value) is not str or not _DIGEST.fullmatch(value):
        raise ValueError(f"{field} must be 64 hexadecimal characters")
    return value.lower()


def _expiry(value: Any) -> int:
    if type(value) is not int or not 0 <= value < 1 << 64:
        raise ValueError("expiry must be an unsigned 64-bit integer")
    return value


def _now(value: Optional[int]) -> int:
    if value is None:
        return 0
    if type(value) is not int:
        raise ValueError("now must be an integer")
    return value


def _bundle_digest(sequence: int, parent: str, call: str, outcome: str,
                   policy: str, expiry: int, issued_at: int) -> str:
    material = b"".join(bytes.fromhex(item)
                        for item in (parent, call, outcome, policy))
    return hashlib.sha256(sequence.to_bytes(8, "big") + material
                          + expiry.to_bytes(8, "big")
                          + issued_at.to_bytes(8, "big")).hexdigest()


def _pae(payload: bytes) -> bytes:
    kind = PAYLOAD_TYPE.encode("utf-8")
    return (b"DSSEv1 " + str(len(kind)).encode("ascii") + b" " + kind
            + b" " + str(len(payload)).encode("ascii") + b" " + payload)


@dataclass
class CallReceipt:
    """One append-only receipt snapshot; ``dsse`` is optional authentication."""

    sequence: int
    call_digest: str
    outcome_digest: str
    policy_digest: str
    expiry: int
    parent_digest: str
    bundle_digest: str
    dsse: Optional[dict]
    issued_at: int

    def to_dict(self) -> dict:
        """Return a detached bundle, omitting ``dsse`` when unsigned."""
        result = {field: deepcopy(getattr(self, field)) for field in _FIELDS}
        if self.dsse is not None:
            result["dsse"] = deepcopy(self.dsse)
        return result


def _signed_packet(bundle: dict) -> dict:
    return {field: bundle[field] for field in _FIELDS}


def _sign_packet(signer: DsseSigner, packet: dict) -> dict:
    """Use governance's real key with this module's required payload type."""
    if not _CRYPTO:
        raise ValueError("cryptography is required to sign call receipts")
    key = getattr(signer, "_key", None)
    public_pem = signer.public_key_pem()
    if (not isinstance(key, ec.EllipticCurvePrivateKey)
            or not isinstance(key.curve, ec.SECP256R1)
            or type(public_pem) is not str):
        raise ValueError("a real P-256 signer is required")
    payload = canonical_bytes(packet)
    signature = key.sign(_pae(payload), ec.ECDSA(hashes.SHA256()))
    return {
        "payloadType": PAYLOAD_TYPE,
        "payload": base64.b64encode(payload).decode("ascii"),
        "signatures": [{
            "keyid": "szl-hatun-call-receipt",
            "sig": base64.b64encode(signature).decode("ascii"),
        }],
        "public_key_pem": public_pem,
    }


def _verify_dsse(envelope: Any, packet: dict) -> bool:
    if not _CRYPTO or type(envelope) is not dict:
        return False
    if set(envelope) != {"payloadType", "payload", "signatures", "public_key_pem"}:
        return False
    if envelope["payloadType"] != PAYLOAD_TYPE:
        return False
    if type(envelope["signatures"]) is not list or len(envelope["signatures"]) != 1:
        return False
    signature_entry = envelope["signatures"][0]
    if type(signature_entry) is not dict or type(signature_entry.get("sig")) is not str:
        return False
    try:
        payload_text = envelope["payload"]
        if type(payload_text) is not str:
            return False
        payload = base64.b64decode(payload_text, validate=True)
        signature = base64.b64decode(signature_entry["sig"], validate=True)
        signed_packet = json.loads(payload)
        if canonical_bytes(signed_packet) != payload:
            return False
        if canonical_bytes(packet) != canonical_bytes(signed_packet):
            return False
        public_pem = envelope["public_key_pem"]
        if type(public_pem) is not str:
            return False
        key = serialization.load_pem_public_key(public_pem.encode("ascii"))
        if (not isinstance(key, ec.EllipticCurvePublicKey)
                or not isinstance(key.curve, ec.SECP256R1)):
            return False
        key.verify(signature, _pae(payload), ec.ECDSA(hashes.SHA256()))
        return True
    except Exception:
        # Includes malformed base64/JSON and cryptography verification errors.
        return False


class CallChain:
    """Append canonical receipts linked to the preceding bundle digest."""

    GENESIS = GENESIS

    def __init__(self, *, genesis_digest: str = GENESIS) -> None:
        self._genesis = _hex64(genesis_digest, "genesis_digest")
        self._parent = self._genesis
        self._bundles: list[dict] = []

    def emit(self, *, call_digest: str, outcome_digest: str, policy_digest: str,
             expiry: int, signer: Optional[DsseSigner] = None,
             now: Optional[int] = None) -> CallReceipt:
        """Emit a detached snapshot; omitted ``now`` is recorded as zero.

        ``issued_at`` is covered by the bundle hash and, when a signer is
        given, by the DSSE signed packet (LAP173B audit must-fix: sequence
        and ``issued_at`` are tamper-evident, never trusted local metadata).
        """
        call = _hex64(call_digest, "call_digest")
        outcome = _hex64(outcome_digest, "outcome_digest")
        policy = _hex64(policy_digest, "policy_digest")
        expiry = _expiry(expiry)
        issued_at = _now(now)
        packet = {
            "sequence": len(self._bundles),
            "call_digest": call,
            "outcome_digest": outcome,
            "policy_digest": policy,
            "expiry": expiry,
            "parent_digest": self._parent,
            "issued_at": issued_at,
        }
        packet["bundle_digest"] = _bundle_digest(
            packet["sequence"], self._parent, call, outcome, policy,
            expiry, issued_at)
        envelope = _sign_packet(signer, packet) if signer is not None else None
        receipt = CallReceipt(**packet, dsse=envelope)
        bundle = receipt.to_dict()
        self._bundles.append(bundle)
        self._parent = packet["bundle_digest"]
        return CallReceipt(**deepcopy(packet), dsse=deepcopy(envelope))

    def verify(self) -> bool:
        """Verify retained snapshots against genesis and this chain's head."""
        return _verify_chain(self._bundles, self._genesis,
                             expected_head=self._parent)


def verify_bundle(bundle: dict, *, expected_parent: str = GENESIS) -> bool:
    """Verify one snapshot, returning False for every verification failure.

    A bundle without a ``dsse`` key receives structural verification only.
    An explicitly null envelope, malformed signature, or unverifiable key is
    never treated as unsigned and always returns False.
    """
    try:
        if type(bundle) is not dict:
            return False
        expected_keys = set(_FIELDS)
        if "dsse" in bundle:
            expected_keys.add("dsse")
        if set(bundle) != expected_keys:
            return False
        parent = _hex64(expected_parent, "expected_parent")
        if _hex64(bundle["parent_digest"], "parent_digest") != parent:
            return False
        call = _hex64(bundle["call_digest"], "call_digest")
        outcome = _hex64(bundle["outcome_digest"], "outcome_digest")
        policy = _hex64(bundle["policy_digest"], "policy_digest")
        _hex64(bundle["bundle_digest"], "bundle_digest")
        expiry = _expiry(bundle["expiry"])
        if type(bundle["sequence"]) is not int or bundle["sequence"] < 0:
            return False
        _now(bundle["issued_at"])
        if _bundle_digest(bundle["sequence"], parent, call, outcome, policy,
                          expiry, bundle["issued_at"]) != bundle[
                              "bundle_digest"]:
            return False
        if "dsse" in bundle:
            return _verify_dsse(bundle["dsse"], _signed_packet(bundle))
        return True
    except (ValueError, TypeError, KeyError, OverflowError):
        return False


def _verify_chain(bundles: Any, genesis: str, expected_head: Any) -> bool:
    try:
        if type(bundles) is not list or not bundles:
            return False
        parent = _hex64(genesis, "genesis")
        for sequence, bundle in enumerate(bundles):
            if not verify_bundle(bundle, expected_parent=parent):
                return False
            if bundle["sequence"] != sequence:
                return False
            parent = bundle["bundle_digest"]
        return parent == _hex64(expected_head, "expected_head")
    except (ValueError, TypeError, KeyError):
        return False


def verify_chain(bundles: list[dict], *, expected_head: str,
                 genesis: str = GENESIS) -> bool:
    """Verify a complete ordered chain from genesis to expected_head.

    expected_head is the terminal commitment: without it a supplied
    list cannot prove completeness, so trailing-record truncation would be
    undetectable. It is therefore required, not optional.
    """
    return _verify_chain(bundles, genesis, expected_head)
