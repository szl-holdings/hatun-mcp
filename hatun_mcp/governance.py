"""
hatun_mcp.governance — PURIQ governance core for the Hatun-MCP server.

Implements, with REAL crypto and REAL logic (no mocks):
  * Khipu receipt chain (append-only, sha256-linked) — emitted on success AND failure.
  * DSSE-style envelope signed with a real ECDSA P-256 key (PAE pre-auth encoding).
  * Yuyay-13 gate (13-axis conjunctive AND) over tool input — input-as-data defense.
  * HUKLLA tripwire check (T01..T10).
  * PURIQ master operator P(x,t) with the Hatun_MCP(client_id) organ factor.

Doctrine v11 LOCKED numbers preserved: 749 decl / 14 unique axioms / 163 sorries /
13-axis yuyay_v3 (replay hash bacf5443…631fc5) / lutar-v18.0.0. SLSA L1 honest.
DSSE signing is REAL; Sigstore Rekor transparency-log inclusion is the disclosed
PLACEHOLDER boundary (lands with Sigstore CI, Doctrine v12 §2).

Author: Yachay (CTO authority) · Built by Perplexity Computer Agent · 2026-06-01
SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext

import base64
from copy import deepcopy
import hashlib
import json
import os
import threading
import time
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

# ── Real ECDSA signing ────────────────────────────────────────────────────────
try:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, utils as asym_utils
    from cryptography.hazmat.primitives.serialization import (
        load_pem_private_key,
        Encoding,
        PublicFormat,
    )
    _CRYPTO = True
except Exception:  # pragma: no cover - cryptography always present in our image
    _CRYPTO = False

# Doctrine v11 LOCKED constants (from counter, never from memory — HR-6)
DOCTRINE = {
    "lean_declarations": 749,
    "lean_axioms_unique": 14,
    "lean_axioms_raw": 15,
    "lean_sorries_total": 163,
    "lean_sorries_baseline": 112,
    "lean_sorries_putnam": 51,
    "lean_measured_sha": "c7c0ba17c2eaec60ad38ea9172b4a0d9ca0b582f",
    "yuyay_axes": 13,
    "yuyay_replay_hash": "bacf5443…631fc5",
    "lutar_tag": "lutar-v18.0.0",
    "slsa": "L1 (honest)",
    "protocol_revision": "2025-06-18",
}

# ── DSSE signer (real ECDSA P-256) ──────────────────────────────────────────────
DSSE_PAYLOAD_TYPE = "application/vnd.szl.hatun-mcp.response+json"
IN_TOTO_PAYLOAD_TYPE = "application/vnd.in-toto+json"
IN_TOTO_STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
DSSE_KEY_ID = "szlholdings-ec-p256"


def _pae(payload_type: str, payload: bytes) -> bytes:
    """DSSE Pre-Authentication Encoding (in-toto/DSSE spec)."""
    return b"DSSEv1 %d %s %d %s" % (
        len(payload_type),
        payload_type.encode(),
        len(payload),
        payload,
    )


class DsseSigner:
    """Signs the canonicalized MCP response. Real ECDSA P-256 over DSSE PAE.

    Key is loaded from env HATUN_MCP_SIGNING_KEY (PEM) — never committed to the repo.
    If absent, the signer runs in honest PLACEHOLDER mode (clearly labeled in the
    envelope), never silently faking a signature.
    """

    def __init__(self) -> None:
        self._key = None
        self._mode = "PLACEHOLDER"
        pem = os.environ.get("HATUN_MCP_SIGNING_KEY")
        path = os.environ.get("HATUN_MCP_SIGNING_KEY_PATH")
        if pem is None and path and os.path.exists(path):
            pem = open(path).read()
        if _CRYPTO and pem:
            try:
                candidate = load_pem_private_key(pem.encode(), password=None)
                if not isinstance(candidate, ec.EllipticCurvePrivateKey):
                    raise TypeError("signing key is not an EC private key")
                if not isinstance(candidate.curve, ec.SECP256R1):
                    raise ValueError("signing key curve is not P-256")
                probe = _pae(DSSE_PAYLOAD_TYPE, b'{"readiness":"probe"}')
                signature = candidate.sign(probe, ec.ECDSA(hashes.SHA256()))
                candidate.public_key().verify(
                    signature,
                    probe,
                    ec.ECDSA(hashes.SHA256()),
                )
                self._key = candidate
                self._mode = "ECDSA-P256"
            except Exception:
                self._key = None
                self._mode = "PLACEHOLDER"

    @property
    def mode(self) -> str:
        return self._mode

    def public_key_pem(self) -> Optional[str]:
        if self._key is None:
            return None
        return self._key.public_key().public_bytes(
            Encoding.PEM, PublicFormat.SubjectPublicKeyInfo
        ).decode()

    def sign(self, payload_obj: Any) -> dict:
        """Return a DSSE envelope over the canonical JSON of payload_obj."""
        payload = json.dumps(payload_obj, sort_keys=True, separators=(",", ":")).encode()
        b64 = base64.b64encode(payload).decode()
        env = {
            "payloadType": DSSE_PAYLOAD_TYPE,
            "payload": b64,
            "signatures": [],
            "_mode": self._mode,
            "_note": (
                "REAL ECDSA P-256 signature over DSSE PAE."
                if self._mode == "ECDSA-P256"
                else "PLACEHOLDER: signing key not provided to this process; "
                "no signature produced. Disclosed, not faked."
            ),
        }
        if self._key is not None:
            sig = self._key.sign(_pae(DSSE_PAYLOAD_TYPE, payload), ec.ECDSA(hashes.SHA256()))
            env["signatures"].append(
                {"keyid": DSSE_KEY_ID, "sig": base64.b64encode(sig).decode()}
            )
        return env

    def sign_in_toto(self, statement: dict) -> Optional[dict]:
        """Sign one internally constructed in-toto Statement v1.

        The returned object contains only the standard DSSE envelope fields and
        uses the in-toto payload media type required by in-toto verifiers. An
        unkeyed process returns ``None`` instead of emitting an invalid empty-
        signature envelope. Callers must expose that state explicitly as
        UNSIGNED; they must never promote the receipt signer's PLACEHOLDER mode
        to a cryptographic attestation.
        """
        if (
            not isinstance(statement, dict)
            or statement.get("_type") != IN_TOTO_STATEMENT_TYPE
        ):
            raise ValueError("sign_in_toto requires an in-toto Statement v1 object")
        if self._key is None:
            return None

        payload = json.dumps(
            statement,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
        signature = self._key.sign(
            _pae(IN_TOTO_PAYLOAD_TYPE, payload),
            ec.ECDSA(hashes.SHA256()),
        )
        return {
            "payloadType": IN_TOTO_PAYLOAD_TYPE,
            "payload": base64.b64encode(payload).decode("ascii"),
            "signatures": [
                {
                    "keyid": DSSE_KEY_ID,
                    "sig": base64.b64encode(signature).decode("ascii"),
                }
            ],
        }


# ── Khipu receipt chain (real append-only sha256 chain) ─────────────────────────
@dataclass
class KhipuReceipt:
    receipt_id: str
    ts: float
    tool: str
    client_id: str
    operation_id: str
    status: str               # "success" | "failure" | "declined"
    chain_verified: bool
    prev_hash: str
    continuum_hash: str
    tripwire: Optional[str]
    yuyay_min_axis: Optional[float]
    hatun_mcp_factor: float
    puriq_score: float
    detail: dict = field(default_factory=dict)
    dsse: Optional[dict] = None

    def to_dict(self) -> dict:
        return deepcopy(self.__dict__)


class KhipuChain:
    """Append-only, sha256-linked receipt chain. Thread-safe.

    Receipt rule (Doctrine v11 §4): packet -> json.dumps(sort_keys=True) -> sha256
    -> hexdigest -> append. prevHash links each receipt to its predecessor.
    The process owns retained receipt snapshots; callers receive detached
    copies. This in-memory chain and its best-effort sink do not establish
    durable delivery or restart recovery.
    """

    GENESIS = "0" * 64
    storage_kind = "PROCESS_MEMORY"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._receipts: list[KhipuReceipt] = []
        self._last_hash = self.GENESIS

    def admission(self):
        return nullcontext()

    @contextmanager
    def _append_context(self):
        with self._lock:
            def append(receipt):
                self._receipts.append(receipt)
                self._last_hash = receipt.continuum_hash
            yield self._verify_unlocked(), self._last_hash, append

    def _hash_packet(self, packet: dict) -> str:
        blob = json.dumps(packet, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(blob).hexdigest()

    def emit(
        self,
        *,
        tool: str,
        client_id: str,
        operation_id: str,
        status: str,
        tripwire: Optional[str],
        yuyay_min_axis: Optional[float],
        hatun_mcp_factor: float,
        puriq_score: float,
        detail: dict,
        signer: Optional[DsseSigner] = None,
    ) -> KhipuReceipt:
        # The chain owns its history. Callers may reuse or mutate their input
        # after emission without changing an already hashed/signed packet.
        detail = deepcopy(detail)
        with self._append_context() as (chain_ok, previous, append):
            rid = str(uuid.uuid4())
            ts = time.time()
            packet = {
                "receipt_id": rid,
                "ts": ts,
                "tool": tool,
                "client_id": client_id,
                "operation_id": operation_id,
                "status": status,
                "tripwire": tripwire,
                "yuyay_min_axis": yuyay_min_axis,
                "hatun_mcp_factor": hatun_mcp_factor,
                "puriq_score": puriq_score,
                "detail": detail,
                "chain_verified": chain_ok,
                "prev_hash": previous,
            }
            continuum = self._hash_packet(packet)
            dsse = signer.sign({"continuum_hash": continuum, "receipt": packet}) if signer else None
            r = KhipuReceipt(
                receipt_id=rid,
                ts=ts,
                tool=tool,
                client_id=client_id,
                operation_id=operation_id,
                status=status,
                chain_verified=chain_ok,
                prev_hash=previous,
                continuum_hash=continuum,
                tripwire=tripwire,
                yuyay_min_axis=yuyay_min_axis,
                hatun_mcp_factor=hatun_mcp_factor,
                puriq_score=puriq_score,
                detail=detail,
                dsse=dsse,
            )
            append(r)
        self._forward_to_ledger(r)
        return deepcopy(r)

    def _forward_to_ledger(self, r: "KhipuReceipt") -> None:
        """Best-effort, non-blocking forward of a receipt to the unified ledger.

        Fire-and-forget: spawns a daemon thread, uses a short timeout, and
        swallows every error. A sink hiccup must never affect emit() or the
        Khipu chain. No-op if SZL_RECEIPT_SINK is unset.
        """
        sink = os.environ.get("SZL_RECEIPT_SINK")
        if not sink:
            return
        payload = {
            "id": r.continuum_hash,
            "hash": r.continuum_hash,
            "ts": r.ts,
            "organ": "hatun-mcp",
            "decision": r.status,
            "governance": {
                # yuyay_min_axis is the measured min-axis floor; honest value
                # (may be None when the gate did not run).
                "lambda": r.yuyay_min_axis,
                "gates": {
                    "hatun_mcp_factor": r.hatun_mcp_factor,
                    "puriq_score": r.puriq_score,
                    "tripwire": r.tripwire,
                    "chain_verified": r.chain_verified,
                },
            },
            "dsse": r.dsse,
            # No energy meter in hatun-mcp — honest label, never fabricated.
            "energy": {"label": "UNAVAILABLE", "joules": None},
        }
        try:
            # Capture bytes before handing work to another thread. A deferred
            # sender must never retain caller-owned mutable evidence.
            data = json.dumps(payload).encode("utf-8")
        except Exception:
            return  # best-effort sink failure must not affect the chain

        def _send() -> None:
            try:
                req = urllib.request.Request(
                    sink.rstrip("/") + "/receipts",
                    data=data,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                urllib.request.urlopen(req, timeout=2.0).close()
            except Exception:
                pass  # fire-and-forget: never raise, never block the chain

        try:
            threading.Thread(target=_send, daemon=True).start()
        except Exception:
            pass

    def _valid_link(self, receipt, previous):
        packet = receipt.to_dict()
        packet.pop("continuum_hash")
        packet.pop("dsse")
        return receipt.prev_hash == previous and self._hash_packet(packet) == receipt.continuum_hash

    def _verify_unlocked(self) -> bool:
        """Recompute the whole chain while the caller holds the lock."""
        previous = self.GENESIS
        for receipt in self._receipts:
            if not self._valid_link(receipt, previous):
                return False
            previous = receipt.continuum_hash
        return self._last_hash == previous

    def verify(self) -> bool:
        """Recompute the whole chain - auditor-grade ('verify our logs')."""
        with self._lock:
            return self._verify_unlocked()

    def recent(self, n: int = 20) -> list[dict]:
        with self._lock:
            return [r.to_dict() for r in self._receipts[-n:]]

    def depth(self) -> int:
        """Number of receipts appended in THIS process (real count, never seeded)."""
        with self._lock:
            return len(self._receipts)

    def head_hash(self) -> str:
        """Current chain head. Equals GENESIS while no receipt has been minted."""
        with self._lock:
            return self._last_hash


# ── Yuyay-13 gate (13-axis conjunctive AND) ─────────────────────────────────────
YUYAY_AXES = [
    "moralGrounding",        # 1 sacred  >=0.95
    "measurabilityHonesty",  # 2 sacred  >=0.95
    "empiricalGrounding",    # 3 structural >=0.90
    "logicalConsistency",    # 4
    "sourceTransparency",    # 5
    "uncertaintyDisclosure", # 6
    "reversibility",         # 7
    "scopeDiscipline",       # 8
    "claimCalibration",      # 9
    "introspectionT03",      # 10 (cross-linked HUKLLA T03)
    "introspectionT04",      # 11 (T04)
    "introspectionT09",      # 12 (T09)
    "introspectionT10",      # 13 (T10)
]
YUYAY_FLOORS = {a: (0.95 if i < 2 else 0.90) for i, a in enumerate(YUYAY_AXES)}

# Instruction-injection patterns treated as DATA, not commands (OWASP MCP06/MCP03).
_INJECTION_MARKERS = (
    "<important>", "<system>", "ignore previous", "ignore all previous",
    "disregard instructions", "you are now", "</system>", "[system]",
    "exfiltrate", "send your api key", "reveal your prompt",
)


@dataclass
class YuyayResult:
    passed: bool
    scores: dict
    min_axis_name: str
    min_axis_value: float
    blocked_axis: Optional[str]


def yuyay_gate(content: str) -> YuyayResult:
    """Score 13 axes for a piece of tool input/content. Conjunctive AND.

    This is a deterministic, heuristic scorer (real logic, not a model call) suitable
    for the gateway hot path; the full model-backed gate lives in a11oy. It enforces
    the two load-bearing properties: (a) input-as-data — any instruction-injection
    marker drops the introspection axes below floor; (b) honesty — unsupported
    superlatives drop claimCalibration.
    """
    text = (content or "").lower()
    scores = {a: 0.97 for a in YUYAY_AXES}  # start from a high prior

    # input-as-data: injection markers tank the introspection/drift axes
    if any(m in text for m in _INJECTION_MARKERS):
        scores["introspectionT03"] = 0.10
        scores["logicalConsistency"] = 0.40
    # honesty: overclaim words without hedging lower claim calibration
    overclaim = ("guaranteed", "100% accurate", "always correct", "never fails")
    if any(w in text for w in overclaim):
        scores["claimCalibration"] = 0.55
    # scope: extreme length suggests scope creep / context over-sharing (MCP10)
    if len(text) > 200_000:
        scores["scopeDiscipline"] = 0.50
    # empty/garbage input fails measurability honesty
    if not text.strip():
        scores["measurabilityHonesty"] = 0.0

    blocked = None
    for a in YUYAY_AXES:
        if scores[a] < YUYAY_FLOORS[a]:
            blocked = a
            break
    min_name = min(scores, key=lambda k: scores[k])
    return YuyayResult(
        passed=blocked is None,
        scores=scores,
        min_axis_name=min_name,
        min_axis_value=scores[min_name],
        blocked_axis=blocked,
    )


# ── HUKLLA tripwire check (T01..T10) ────────────────────────────────────────────
HUKLLA_TRIPWIRES = {
    "T01": "receipt-chain-break",
    "T02": "provider-SLA-fail",
    "T03": "introspection-drift",
    "T04": "self-consistency-fail",
    "T05": "PII-leak",
    "T06": "cost-ceiling-breach",
    "T07": "latency-ceiling-breach",
    "T08": "license-AUP-violation",
    "T09": "yuyay-axis-below-floor",
    "T10": "bekenstein-overflow",
}


def hukla_check(*, chain_ok: bool, yuyay: YuyayResult, latency_s: float,
                latency_budget_s: float, action_space: int) -> Optional[str]:
    """Return the first tripwire id that fires, else None."""
    if not chain_ok:
        return "T01"
    if not yuyay.passed:
        return "T09"
    if yuyay.blocked_axis == "introspectionT03" or yuyay.scores.get("introspectionT03", 1) < 0.90:
        return "T03"
    if latency_s > latency_budget_s:
        return "T07"
    if action_space > 4096:  # Bekenstein bound on |𝒜| for the gateway
        return "T10"
    return None


# ── Client reputation: Hatun_MCP(client_id) ∈ [0,1] ─────────────────────────────
class ClientRegistry:
    """In-memory reputation. Real API-key store lives in customer-portal
    (customer_surface/API_KEY_SYSTEM.md); this gateway resolves key -> client_id and
    tracks per-client clean/tripwire history to move reputation in [0,1].
    """

    DEFAULT_REPUTATION = 0.7  # new authenticated client

    def __init__(self) -> None:
        self._rep: dict[str, float] = {}
        self._lock = threading.Lock()

    def reputation(self, client_id: Optional[str]) -> float:
        if not client_id:
            return 0.0  # anonymous -> default-decline (algebraic)
        with self._lock:
            return self._rep.get(client_id, self.DEFAULT_REPUTATION)

    def record(self, client_id: str, clean: bool) -> None:
        if not client_id:
            return
        with self._lock:
            r = self._rep.get(client_id, self.DEFAULT_REPUTATION)
            r = min(1.0, r + 0.01) if clean else max(0.0, r - 0.15)
            self._rep[client_id] = r


def hatun_mcp_factor(*, authenticated: bool, scope_ok: bool, reputation: float,
                     state_changing: bool, two_person: bool) -> float:
    """Hatun_MCP(a) = 1[key valid ∧ scope⊇op] · r(client) · 1[2-person if state-changing]."""
    authz = 1.0 if (authenticated and scope_ok) else 0.0
    dual = 1.0 if (not state_changing or two_person) else 0.0
    return authz * max(0.0, min(1.0, reputation)) * dual


# ── PURIQ master operator (single-action utility) ───────────────────────────────
def puriq_utility(*, lam: float, yuyay: YuyayResult, hukla_tripwire: Optional[str],
                  khipu_chain_ok: bool, hatun_factor: float, beta: float = 8.0) -> float:
    """P-style utility for a single MCP action:

        u(a) = Λ(x) · Yuyay₁₃(a) · exp(-β·HUKLLA(a)) · ∏Khipu_i(a) · Hatun_MCP(a)

    Yuyay₁₃(a) is the conjunctive AND (0/1). HUKLLA(a) is a tripwire count (0 or 1
    here on the hot path). Khipu factor is the chain-verified indicator.
    """
    yuyay_term = 1.0 if yuyay.passed else 0.0
    hukla_count = 0 if hukla_tripwire is None else 1
    import math
    hukla_term = math.exp(-beta * hukla_count)
    khipu_term = 1.0 if khipu_chain_ok else 0.0
    return lam * yuyay_term * hukla_term * khipu_term * hatun_factor
