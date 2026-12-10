# SPDX-License-Identifier: Apache-2.0
"""Exact-call approval primitives; callers must authenticate approvers."""
from __future__ import annotations

from .approvals import (
    TWO_PERSON,
    Approval,
    ApprovalDecision,
    ApprovalRegistry,
    validate_approval_certificate,
)

__all__ = [
    "TWO_PERSON",
    "Approval",
    "ApprovalDecision",
    "ApprovalRegistry",
    "validate_approval_certificate",
]
