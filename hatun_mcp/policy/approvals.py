# SPDX-License-Identifier: Apache-2.0
"""Two-person approval bound to one exact mutation call.

An x402/payment proof is NEVER authorization: payment does not establish an
approver, a scope grant, or consent to a call. This module checks certificate
fields, not approver identity or signatures; callers must authenticate those
identities. ApprovalRegistry replay state is process-local, volatile memory,
not durable storage or a distributed replay-protection service.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import re
import threading
import time
from typing import Any, Optional


_TIME_SOURCE = Callable[[], int]

TWO_PERSON = 2
_DIGEST = re.compile(r"[0-9a-fA-F]{64}\Z")


@dataclass
class Approval:
    """One authenticated-elsewhere approval for an exact call tuple."""

    approval_id: str
    call_digest: str
    audience: str
    scopes: frozenset[str]
    nonce: str
    idempotency_key: str
    expiry: int
    approver: str
    issued_at: int


@dataclass
class ApprovalDecision:
    """A fail-closed decision; ``approvers`` preserves certificate order."""

    allowed: bool
    reason: str
    approvers: list[str]


def _text(value: Any, field: str) -> str:
    if type(value) is not str or not value:
        raise ValueError(f"{field} must be a nonempty string")
    return value


def _digest(value: Any) -> str:
    if type(value) is not str or not _DIGEST.fullmatch(value):
        raise ValueError("call_digest must be 64 hexadecimal characters")
    return value.lower()


def _integer(value: Any, field: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{field} must be a nonnegative integer")
    return value


def _scope_set(value: Any, field: str = "scopes") -> frozenset[str]:
    if type(value) in (str, bytes, dict):
        raise ValueError(f"{field} must be an iterable of strings")
    try:
        result = frozenset(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an iterable of strings") from exc
    if any(type(scope) is not str or not scope for scope in result):
        raise ValueError(f"{field} must contain nonempty strings")
    return result


def _certificates(value: Any) -> list[Approval]:
    if type(value) in (str, bytes, dict):
        raise ValueError("approvals must be an iterable of Approval objects")
    try:
        certificates = list(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("approvals must be iterable") from exc
    for approval in certificates:
        if not isinstance(approval, Approval):
            raise ValueError("each approval must be an Approval")
        _text(approval.approval_id, "approval_id")
        _digest(approval.call_digest)
        _text(approval.audience, "audience")
        _scope_set(approval.scopes, "approval scopes")
        _text(approval.nonce, "nonce")
        _text(approval.idempotency_key, "idempotency_key")
        _integer(approval.expiry, "expiry")
        _text(approval.approver, "approver")
        _integer(approval.issued_at, "issued_at")
    return certificates


def _tenant(audience: str) -> Optional[str]:
    parts = audience.split(":")
    if len(parts) == 3 and parts[0] == "tenant" and parts[1] and parts[2]:
        return parts[1]
    return None


def _decision(allowed: bool, reason: str,
              approvals: Iterable[Approval] = ()) -> ApprovalDecision:
    return ApprovalDecision(allowed, reason,
                            [approval.approver for approval in approvals])


def validate_approval_certificate(approvals, *, call_digest: str, audience: str,
                                  scopes, nonce: str, idempotency_key: str,
                                  now: int) -> ApprovalDecision:
    """Validate a certificate purely; the first specified failure wins.

    The tuple includes each approval's expiry. Exactly two distinct nonempty
    approver identifiers are required. Field mismatches precede union-scope
    and quorum checks, so surplus or mismatched certificates cannot authorize
    a different call. This does not establish approver authentication.
    """
    expected_digest = _digest(call_digest)
    _text(audience, "audience")
    requested_scopes = _scope_set(scopes)
    _text(nonce, "nonce")
    _text(idempotency_key, "idempotency_key")
    _integer(now, "now")
    certificates = _certificates(approvals)
    if not certificates:
        return _decision(False, "APPROVALS_EMPTY")

    requested_tenant = _tenant(audience)
    for approval in certificates:
        if _digest(approval.call_digest) != expected_digest:
            return _decision(False, "CALL_DIGEST_MISMATCH", certificates)
        if approval.audience != audience:
            approval_tenant = _tenant(approval.audience)
            cross_tenant = (requested_tenant is not None
                            and approval_tenant is not None
                            and approval_tenant != requested_tenant)
            reason = ("AUDIENCE_MISMATCH_CROSS_TENANT" if cross_tenant
                      else "AUDIENCE_MISMATCH")
            return _decision(False, reason, certificates)
        if approval.nonce != nonce:
            return _decision(False, "NONCE_MISMATCH", certificates)
        if approval.idempotency_key != idempotency_key:
            return _decision(False, "IDEMPOTENCY_KEY_MISMATCH", certificates)
        if now > _integer(approval.expiry, "expiry"):
            return _decision(False, "EXPIRED", certificates)

    granted_scopes = frozenset().union(*(approval.scopes
                                         for approval in certificates))
    if not requested_scopes.issubset(granted_scopes):
        return _decision(False, "SCOPE_NOT_GRANTED", certificates)
    approvers = [approval.approver for approval in certificates]
    if len(certificates) != TWO_PERSON:
        return _decision(False, "TWO_PERSON_REQUIRED", certificates)
    if len(set(approvers)) != TWO_PERSON:
        return _decision(False, "DUPLICATE_APPROVER", certificates)
    return _decision(True, "APPROVED", certificates)


class ApprovalRegistry:
    """Consume nonce and idempotency key only after the first allowed call."""

    def __init__(self, *, now: Optional[_TIME_SOURCE] = None) -> None:
        self._now = (lambda: int(time.time())) if now is None else now
        if not callable(self._now):
            raise ValueError("now must be callable")
        self._nonces: set[tuple[str, str]] = set()
        self._idempotency_keys: set[tuple[str, str]] = set()
        self._lock = threading.Lock()

    def require(self, *, call_digest: str, audience: str, scopes, nonce: str,
                idempotency_key: str, approvals, payment_proof=None
                ) -> ApprovalDecision:
        """Check replay state and an exact-call certificate atomically.

        ``payment_proof`` is deliberately ignored for authorization. Empty
        approvals still report the payment-specific denial when a proof is
        present, but neither path can allow the call.
        """
        if type(audience) is not str:
            raise ValueError("audience must be a nonempty string")
        if type(nonce) is not str:
            raise ValueError("nonce must be a nonempty string")
        if type(idempotency_key) is not str:
            raise ValueError("idempotency_key must be a nonempty string")
        certificates = _certificates(approvals)
        try:
            current = _integer(int(self._now()), "now")
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("now must be a nonnegative integer") from exc
        with self._lock:
            if (audience, nonce) in self._nonces:
                return _decision(False, "NONCE_REPLAY", certificates)
            if (audience, idempotency_key) in self._idempotency_keys:
                return _decision(False, "IDEMPOTENCY_REPLAY", certificates)
            if not certificates and payment_proof is not None:
                return _decision(False, "X402_PAYMENT_IS_NOT_AUTHORIZATION")
            decision = validate_approval_certificate(
                certificates, call_digest=call_digest, audience=audience,
                scopes=scopes, nonce=nonce, idempotency_key=idempotency_key,
                now=current)
            if decision.allowed:
                self._nonces.add((audience, nonce))
                self._idempotency_keys.add((audience, idempotency_key))
            return decision
