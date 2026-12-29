"""
hatun_mcp.server_http — admitted read-only Streamable HTTP entrypoint (/mcp).

Wraps the FastMCP app in a Starlette application that:
  * authenticates each request via the SZL API key (Authorization: Bearer szl_... ,
    or X-Api-Key). Resolves key -> client_id + scope and sets the request contextvars.
  * optionally (HATUN_MCP_X402_SCHEME) admits a request that carries a Cloudflare
    Monetization Gateway PAYMENT-CONTEXT verified by hatun_mcp.payment_context, as
    the read-only identity x402:<digest>, and reports PAYMENT-SETTLEMENT for upto.
  * validates the Origin header (DNS-rebinding defense; MCP transport requirement).
  * admits only explicit operator-bound credentials and reviewed read-only RPCs.
  * ignores caller-supplied sovereign-mode and second-approver claims.
  * serves the draft server-card discovery extension so registries can enumerate
    the 38 static tools even behind the auth wall.
  * binds the exact card bytes to a cached in-toto Statement v1 / DSSE artifact.
  * serves /healthz, /readyz, and /pubkey (DSSE verification key).

Run:  uvicorn hatun_mcp.server_http:app --host 0.0.0.0 --port 7860
SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Mapping, Optional

from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route

from .deployment import PUBLIC_BASE
from . import server as _server
from .server import (
    SIGNER, CLIENTS, KHIPU, mcp, STREAMABLE_HTTP_SETTINGS,
    _ctx_client, _ctx_scope, _ctx_sovereign, _ctx_second_approver, _ctx_payment,
)
from .payment_context import (
    DEFAULT_LEEWAY_SECONDS,
    JWKS_URL,
    MAX_LEEWAY_SECONDS,
    SCHEMES,
    PaymentAdmission,
    PaymentContextInvalid,
    PaymentContextVerifier,
    PaymentKeysUnavailable,
    PaymentTerms,
    parse_atomic_amount,
    settlement_header_value,
)
from .governance import (
    DOCTRINE,
    DSSE_KEY_ID,
    IN_TOTO_PAYLOAD_TYPE,
    IN_TOTO_STATEMENT_TYPE,
    DsseSigner,
)
from .console import CONSOLE_HTML
from .state import console_state, observed_signer_mode, set_card_tool_names

ALLOWED_ORIGINS = set(
    o.strip() for o in os.environ.get(
        "HATUN_MCP_ALLOWED_ORIGINS",
        f"{PUBLIC_BASE},https://smithery.ai,http://localhost",
    ).split(",")
)

MCP_MANIFEST_PATH = "/.well-known/mcp"
OAUTH_PROTECTED_RESOURCE_PATH = "/.well-known/oauth-protected-resource"
MCP_MANIFEST_URI = f"{PUBLIC_BASE}{MCP_MANIFEST_PATH}"
MCP_MANIFEST_ATTESTATION_PATH = "/.well-known/mcp-manifest-attestation"
MCP_MANIFEST_ATTESTATION_URI = f"{PUBLIC_BASE}{MCP_MANIFEST_ATTESTATION_PATH}"
MCP_MANIFEST_PREDICATE_TYPE = (
    "https://szlholdings.com/attestations/mcp-manifest/v1"
)
SOURCE_REPOSITORY = "https://github.com/szl-holdings/hatun-mcp"
_DISCOVERY_HEADERS = {
    "Cache-Control": "no-store",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET",
    "Access-Control-Allow-Headers": "Content-Type",
}

# Fixed domain-separation salt + iteration count for the API-key fingerprint KDF.
# The salt is a public, non-secret constant: it makes the fingerprint deterministic
# (so the same caller keeps a stable client_id / reputation) while forcing every
# guess through a computationally expensive KDF. Overridable for ops rotation.
_FP_SALT = os.environ.get("HATUN_MCP_FP_SALT", "hatun-mcp/api-key-fingerprint/v1").encode()
_FP_ITERATIONS = int(os.environ.get("HATUN_MCP_FP_ITERATIONS", "210000"))
_KEY_PATTERN = re.compile(r"szl_[A-Za-z0-9_-]{1,252}\Z")
_SCOPE_BINDING_PATTERN = re.compile(r"HATUN_MCP_SCOPE_[0-9a-f]{16}\Z")
_VALID_SCOPES = frozenset({"read", "write", "admin"})
_MAX_RPC_BYTES = 256 * 1024
_BODY_TIMEOUT_SECONDS = 10.0

# HTTP is an operator-admitted read-only surface. The complete package catalog
# remains available to trusted local stdio callers; discovery is not permission.
# New/dynamic tools require an explicit review before entering this allowlist.
_HTTP_READ_TOOLS = frozenset({
    "szl_github_estate_snapshot",
    "szl_yuyay_score",
    "szl_formula_evaluate",
})
_HTTP_OPERATOR_TOOLS = frozenset({"szl_owned_cortex_infer"})
_HTTP_LOCAL_FORMULAS = frozenset({
    "puriq", "sigmoid", "liu_hui_pi",
}) | __import__("hatun_mcp.formulas", fromlist=["EXECUTABLE_FORMULAS"]).EXECUTABLE_FORMULAS
_HTTP_READ_RESOURCES = frozenset({"hatun://doctrine/locked-numbers"})
_HTTP_METADATA_METHODS = frozenset({
    "initialize", "notifications/initialized", "notifications/cancelled", "ping",
    "tools/list", "resources/list", "resources/templates/list", "prompts/list",
})

# ── x402 payment admission (Cloudflare Monetization Gateway PAYMENT-CONTEXT) ────
# Off unless HATUN_MCP_X402_SCHEME is exact or upto. A verified context admits the
# caller to the same read-only HTTP profile as an operator key, under the identity
# x402:<first 16 hex of sha256(token)>. The audience is fixed to the operator's
# public origin plus this one paid path; request Host headers cannot change it.
X402_PAID_PATH = "/mcp/"
_LOG = logging.getLogger("hatun_mcp.x402")
_SCALAR_ENV = re.compile(r"[0-9]{1,2}")


@dataclass(frozen=True)
class X402Config:
    terms: PaymentTerms
    paid_tools: frozenset
    leeway: int


def x402_config(environ: Mapping[str, str], *, public_base: str) -> Optional[X402Config]:
    """Parse the operator's x402 settings; invalid settings fail startup.

    Unset or ``off`` disables payment admission. Error messages exclude the
    supplied values, like ``deployment.public_base``.
    """
    scheme = environ.get("HATUN_MCP_X402_SCHEME", "").strip()
    if scheme in ("", "off"):
        return None
    error = (
        "HATUN_MCP_X402_* must set SCHEME to exact or upto, AMOUNT_ATOMIC to an "
        "integer in [1000, 100000000], optional PAID_TOOLS to admitted HTTP read "
        "tools and optional LEEWAY_SECONDS to 0-30"
    )
    if scheme not in SCHEMES:
        raise ValueError(error)
    try:
        amount = parse_atomic_amount(environ.get("HATUN_MCP_X402_AMOUNT_ATOMIC", "").strip())
    except ValueError:
        raise ValueError(error) from None
    raw_tools = environ.get("HATUN_MCP_X402_PAID_TOOLS")
    if raw_tools is None:
        paid_tools = _HTTP_READ_TOOLS
    else:
        names = frozenset(name.strip() for name in raw_tools.split(",") if name.strip())
        if not names or not names <= _HTTP_READ_TOOLS:
            raise ValueError(error)
        paid_tools = names
    raw_leeway = environ.get("HATUN_MCP_X402_LEEWAY_SECONDS", str(DEFAULT_LEEWAY_SECONDS)).strip()
    if _SCALAR_ENV.fullmatch(raw_leeway) is None or int(raw_leeway) > MAX_LEEWAY_SECONDS:
        raise ValueError(error)
    return X402Config(
        terms=PaymentTerms(
            audience=f"{public_base}{X402_PAID_PATH}", scheme=scheme, amount=amount,
        ),
        paid_tools=paid_tools,
        leeway=int(raw_leeway),
    )


_X402 = x402_config(os.environ, public_base=PUBLIC_BASE)
_PAYMENT_VERIFIER = (
    PaymentContextVerifier(_X402.terms, leeway=_X402.leeway) if _X402 is not None else None
)
if _X402 is not None and not PUBLIC_BASE.startswith("https://"):
    # Gateway audiences are the public HTTPS URL; a loopback base refuses them all.
    _LOG.warning(json.dumps({"event": "x402_audience_not_public",
                             "audience": _X402.terms.audience}))


def _payment_admission_policy() -> dict:
    """Public description of what this origin accepts as payment, if anything."""
    if _X402 is None:
        return {"state": "DISABLED"}
    upto = _X402.terms.scheme == "upto"
    return {
        "state": "ENABLED",
        "protocol": "x402",
        "gateway": "cloudflare-monetization-gateway",
        "header": "PAYMENT-CONTEXT",
        "verification": "Ed25519 (EdDSA) JWT against the pinned JWKS",
        "jwks": JWKS_URL,
        "scheme": _X402.terms.scheme,
        "amount_atomic": str(_X402.terms.amount),
        "audience": _X402.terms.audience,
        "paid_tools": sorted(_X402.paid_tools),
        "settlement": (
            "PAYMENT-SETTLEMENT reports amount_atomic for a successful paid tools/call "
            "and 0 for every other successful response"
            if upto else
            "no PAYMENT-SETTLEMENT; the gateway settles the signed amount for every "
            "matching request"
        ),
        "identity": "x402:<first 16 hex of sha256(PAYMENT-CONTEXT)>",
        "settlement_evidence": False,
    }


def http_auth_configured(environ: Mapping[str, str] | None = None) -> bool:
    """Observe only bindings that the canonical key resolver can actually use.

    Windows uppercases environment names but resolves them case-insensitively.
    Linux uppercase-only fingerprints must not appear configured when the
    canonical lowercase fingerprint lookup would still reject the caller.
    """
    bindings = os.environ if environ is None else environ
    prefix = "HATUN_MCP_SCOPE_"
    for name in bindings:
        if not isinstance(name, str) or name[:len(prefix)].upper() != prefix:
            continue
        canonical = prefix + name[len(prefix):].lower()
        if (_SCOPE_BINDING_PATTERN.fullmatch(canonical)
                and bindings.get(canonical) in _VALID_SCOPES):
            return True
    return False


def _http_transport_policy() -> dict:
    return {
        "profile": "operator-read-only",
        "credential_authority": "explicit-operator-scope-binding",
        "portal_validation": "NOT_IMPLEMENTED",
        "tools": sorted(_HTTP_READ_TOOLS),
        "operator_only_tools": sorted(_HTTP_OPERATOR_TOOLS),
        "operator_proposals": "UNSIGNED_NO_ACTION_AUTHORITY",
        "local_formulas": sorted(_HTTP_LOCAL_FORMULAS),
        "resources": sorted(_HTTP_READ_RESOURCES),
        "write_authorization": "UNAVAILABLE",
        "approval_headers": "NOT_TRUSTED",
        "catalog_is_authorization": False,
        "transport": "stateless-streamable-http",
        "legacy_sse": "DISABLED",
        "payment_admission": _payment_admission_policy(),
    }


def resolve_api_key(raw_key: str | None) -> tuple[str | None, str]:
    """Resolve only a bounded key with an explicit valid operator scope binding.

    A prefix or fingerprint alone is not authentication. This is a local
    operator allowlist, not a customer-portal validation/introspection service.
    The existing PBKDF2 fingerprint and HATUN_MCP_SCOPE_<fingerprint> names are
    retained; absent, empty and unknown scope values fail closed.
    """
    if not isinstance(raw_key, str) or not _KEY_PATTERN.fullmatch(raw_key):
        return None, "read"
    fp = hashlib.pbkdf2_hmac(
        "sha256",
        raw_key.encode(),
        _FP_SALT,
        _FP_ITERATIONS,
    ).hex()[:16]
    scope = os.environ.get(f"HATUN_MCP_SCOPE_{fp}")
    if scope not in _VALID_SCOPES:
        return None, "read"
    return f"client_{fp}", scope


def _transport_error(status: int, code: str, reason: Optional[str] = None) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    if status == 401:
        headers["WWW-Authenticate"] = 'Bearer realm="hatun-mcp"'
    if status == 503:
        headers["Retry-After"] = "30"
    body = {"error": code} if reason is None else {"error": code, "reason": reason}
    return JSONResponse(body, status_code=status, headers=headers)


_SETTLEMENT_HEADERS = (b"payment-settlement", b"payment-response")


def _payment_send(send, admission: PaymentAdmission, config: X402Config,
                  paid_tool: Optional[str]):
    """Add the upto settlement to the response start; never forward a downstream one.

    The JSON-RPC response is produced after the governed call has finished, so the
    outcome is known when headers start. ``exact`` and any status >= 400 set no
    header. ``upto`` reports the configured amount only when the one governed call
    was the paid tool and it succeeded; every other successful response reports 0,
    which settles nothing.
    """
    started = False

    async def wrapped(message):
        nonlocal started
        if message["type"] == "http.response.start" and not started:
            started = True
            # Frameworks pass http.HTTPStatus (an IntEnum); settle on the plain code.
            status = int(message["status"])
            headers = [
                (name, value) for name, value in message.get("headers", [])
                if name.lower() not in _SETTLEMENT_HEADERS
            ]
            actual = (
                config.terms.amount
                if paid_tool is not None and admission.succeeded(paid_tool) else 0
            )
            value = settlement_header_value(
                scheme=config.terms.scheme, status_code=status,
                actual=actual, authorized=admission.payment.amount,
            )
            if value is not None:
                headers.append((b"payment-settlement", value.encode("ascii")))
            _LOG.info(json.dumps({
                "event": "x402_response",
                "identity": "x402:" + admission.payment.context_sha256[:16],
                "status": status,
                "scheme": config.terms.scheme,
                "settlement_atomic": None if value is None else str(actual),
            }, separators=(",", ":")))
            message = {**message, "headers": headers}
        await send(message)

    return wrapped


def _admit_http_rpc(message, *, operator_key: bool = False) -> JSONResponse | None:
    """Admit a single read-only MCP message before any server dispatch."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _transport_error(400, "invalid_mcp_message")
    method = message.get("method")
    if not isinstance(method, str):
        return _transport_error(400, "invalid_mcp_message")
    if method in _HTTP_METADATA_METHODS:
        return None
    params = message.get("params")
    if not isinstance(params, dict):
        return _transport_error(400, "invalid_mcp_parameters")
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or not (
            name in _HTTP_READ_TOOLS or (operator_key and name in _HTTP_OPERATOR_TOOLS)
        ):
            return _transport_error(403, "tool_not_admitted_for_http")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            return _transport_error(400, "invalid_mcp_parameters")
        if name == "szl_formula_evaluate":
            # Other names, including invalid KL inputs, can fall back to a live
            # backend. This profile admits only guaranteed local formula paths.
            formula = arguments.get("name")
            if not isinstance(formula, str) or formula not in _HTTP_LOCAL_FORMULAS:
                return _transport_error(403, "formula_not_admitted_for_http")
        return None
    if method == "resources/read":
        uri = params.get("uri")
        if isinstance(uri, str) and uri in _HTTP_READ_RESOURCES:
            return None
        return _transport_error(403, "resource_not_admitted_for_http")
    return _transport_error(403, "method_not_admitted_for_http")


# ── SAFE-NOW hardening (R2): real security response headers on every route ──────
# The browser-facing surface is the HTML console at "/"; it ships inline <script>,
# inline <style>, and inline style="" attributes, so script-src/style-src keep
# 'unsafe-inline' (a strict nonce CSP would blank the console). The console fetches
# this server's own routes only: /api/console-state and /pubkey for observation,
# plus /mcp/ after an explicit operator proposal submit. connect-src stays 'self';
# the browser never sends an operator key or prompt directly to the Cortex origin.
# Remote evidence is labeled as upstream observation rather than local telemetry.
# JSON/MCP responses ignore CSP, so one policy is safe
# for every route. frame-ancestors allows the legitimate HF embed but nothing else;
# we never send X-Frame-Options: DENY (it would break that embed). HSTS is honest
# here — this is a real TLS server.
_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'self' https://huggingface.co https://*.hf.space"
)
_SECURITY_HEADERS = {
    "Content-Security-Policy": _CSP,
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "cross-origin",
}


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        for k, v in _SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        return response


class GovernanceAuthMiddleware:
    """Authenticate and admit every HTTP MCP transport before dispatch.

    ASGI body replay keeps the same bounded, inspected bytes visible to the SDK.
    Legacy SSE is disabled because its long-lived session cannot safely inherit
    an identity from independently authenticated message POST requests.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith(
            ("/mcp", "/sse", "/messages")
        ):
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        origin = request.headers.get("origin")
        if origin and ALLOWED_ORIGINS and origin not in ALLOWED_ORIGINS \
                and "*" not in ALLOWED_ORIGINS:
            await _transport_error(403, "origin_not_allowed")(scope, receive, send)
            return
        authorization = request.headers.getlist("authorization")
        api_keys = request.headers.getlist("x-api-key")
        x402 = _X402
        # With payment admission off, PAYMENT-CONTEXT is never parsed or trusted.
        payments = request.headers.getlist("payment-context") if x402 is not None else []
        if (
            len(authorization) > 1 or len(api_keys) > 1 or (authorization and api_keys)
            or len(payments) > 1 or (payments and (authorization or api_keys))
        ):
            await _transport_error(401, "ambiguous_credentials")(scope, receive, send)
            return
        admission = None
        if payments:
            if scope["path"] != X402_PAID_PATH:
                await _transport_error(403, "payment_context_not_accepted_for_path")(
                    scope, receive, send)
                return
            try:
                payment = await _PAYMENT_VERIFIER.verify(payments[0])
            except PaymentContextInvalid as exc:
                _LOG.warning(json.dumps({"event": "x402_rejected", "reason": exc.reason}))
                await _transport_error(403, "payment_context_invalid", exc.reason)(
                    scope, receive, send)
                return
            except PaymentKeysUnavailable as exc:
                # Fail closed: no fresh pinned keys means no paid request is served.
                _LOG.error(json.dumps({"event": "x402_keys_unavailable", "reason": exc.reason}))
                await _transport_error(503, "payment_verification_unavailable", exc.reason)(
                    scope, receive, send)
                return
            admission = PaymentAdmission(payment)
            client_id, key_scope = "x402:" + payment.context_sha256[:16], "read"
        else:
            auth = authorization[0] if authorization else ""
            raw = auth[7:] if auth.lower().startswith("bearer ") else (
                api_keys[0] if api_keys and not authorization else None
            )
            client_id, key_scope = resolve_api_key(raw)
            if client_id is None:
                code = ("payment_or_operator_key_required" if x402 is not None
                        else "operator_key_required")
                await _transport_error(401, code)(scope, receive, send)
                return
        if scope["path"].startswith(("/sse", "/messages")):
            await _transport_error(410, "legacy_transport_disabled")(scope, receive, send)
            return

        downstream_receive = receive
        paid_tool = None
        if scope["method"] == "POST":
            content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                await _transport_error(415, "json_content_type_required")(scope, receive, send)
                return
            body = bytearray()
            try:
                async with asyncio.timeout(_BODY_TIMEOUT_SECONDS):
                    while True:
                        event = await receive()
                        if event["type"] == "http.disconnect":
                            return
                        if event["type"] != "http.request":
                            await _transport_error(400, "invalid_mcp_message")(scope, receive, send)
                            return
                        chunk = event.get("body", b"")
                        if len(body) + len(chunk) > _MAX_RPC_BYTES:
                            await _transport_error(413, "mcp_message_too_large")(scope, receive, send)
                            return
                        body.extend(chunk)
                        if not event.get("more_body", False):
                            break
            except TimeoutError:
                await _transport_error(408, "mcp_body_timeout")(scope, receive, send)
                return
            try:
                message = json.loads(body)
            except (ValueError, UnicodeDecodeError, RecursionError):
                await _transport_error(400, "invalid_mcp_message")(scope, receive, send)
                return
            error = _admit_http_rpc(message, operator_key=admission is None)
            if error is not None:
                await error(scope, receive, send)
                return
            if admission is not None and message["method"] == "tools/call":
                name = message["params"]["name"]
                paid_tool = name if name in x402.paid_tools else None
            replayed = False

            async def downstream_receive():
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": bytes(body), "more_body": False}
                return await receive()

        downstream_send = send
        if admission is not None:
            downstream_send = _payment_send(send, admission, x402, paid_tool)
        tok_client = _ctx_client.set(client_id)
        tok_scope = _ctx_scope.set(key_scope)
        # Unverified request headers are not approval or sovereign authority.
        tok_sov = _ctx_sovereign.set(False)
        tok_sec = _ctx_second_approver.set(None)
        tok_pay = _ctx_payment.set(admission)
        try:
            await self.app(scope, downstream_receive, downstream_send)
        finally:
            _ctx_client.reset(tok_client)
            _ctx_scope.reset(tok_scope)
            _ctx_sovereign.reset(tok_sov)
            _ctx_second_approver.reset(tok_sec)
            _ctx_payment.reset(tok_pay)


# ── well-known server card (for Smithery / registry scanning) ───────────────────
def _server_card() -> dict:
    tools = []
    # Static, hand-maintained mirror (authoritative for registries behind auth wall):
    card_tools = [
        ("szl_a11oy_code_chat", "Chat with a11oy.code unified open-LLM router"),
        ("szl_owned_cortex_infer", "Operator-key-only owned Cortex proposal; unsigned evidence, no action authority"),
        ("szl_killinchu_detect", "Detect/identify a drone from RF/Remote-ID/ADS-B"),
        ("szl_killinchu_cue", "Signed BoE target cue (state-changing, 2-person gate)"),
        ("szl_immune_scan", "a11oy Immune (Hukulla) screen of code/SBOM/image (signed verdict)"),
        ("szl_a11oy_sentinel_scan", "a11oy Sentinel immune scan (twin of szl_immune_scan)"),
        ("szl_companion_reason", "a11oy companion reasoning (grounded; refuses to fabricate)"),
        ("szl_a11oy_operator_reason", "a11oy Operator reasoning (twin of szl_companion_reason)"),
        ("szl_github_estate_snapshot", "Bounded, fixed-target, public-only GitHub estate evidence snapshot"),
        ("szl_khipu_verify", "Verify a Khipu receipt hash + merkle proof"),
        ("szl_lean_verify", "Verify a Lean theorem on lutar-lean kernel"),
        ("szl_puriq_evaluate", "Compute PURIQ P(x,t) + factor breakdown"),
        ("szl_yachay_dome_predict", "Yachay-Dome impact prediction for a track"),
        ("szl_wayra_recent", "Recent WAYRA ingestions (honest stub until WAYRA ships)"),
        ("szl_anatomy_3d_render", "Three.js scene snapshot URL for an organ"),
        ("szl_doctrine_lookup", "Semantic lookup across Doctrine v11/v12/v13 + thesis v20"),
        ("szl_yuyay_score", "13-axis Yuyay breakdown of content"),
        ("szl_thesis_query", "RAG query against thesis-corpus-v18 HF dataset"),
        ("szl_drone_lookup", "Canonical drone DB entry from killinchu"),
        ("szl_formula_evaluate", "Evaluate a doctrine formula primitive (PURIQ P(x,t), KL, sigmoid, Liu Hui pi)"),
        ("szl_lambda_quorum", "Governance-critical Λ verdict under Byzantine n>=3f+1 quorum (n=5,f=1) + BLS aggregate"),
        ("szl_frontier_chain_read", "Bounded fixed-endpoint read of the public frontier-54-runs dataset tree"),
        ("szl_battery_score", "Estate-battery receipt score AS MEASURED (typed contract enforced)"),
        ("szl_holo_cells", "Deterministic Lambda-HOLO cell placement (FNV-1a + trefoil spine; local port)"),
        ("szl_axle_status", "AXLE secondary-oracle health probe (corroborates, never authorizes)"),
        ("szl_axle_environments", "List AXLE managed Lean environments (secondary oracle)"),
        ("szl_axle_verify_proof", "Verify a Lean proof vs a formal statement, SECONDARY oracle (strict: no permitted sorries by default)"),
        ("szl_axle_check", "Check Lean code for errors, SECONDARY oracle"),
        ("szl_axle_disprove", "Attempt to disprove theorems, SECONDARY oracle (adversarial probe)"),
        ("szl_axle_sorry2lemma", "Extract sorries/errors to standalone lemma targets (sorry-gate ratchet hook)"),
        ("szl_axle_extract_proof_states", "Extract per-line proof states (self-proving lane feed)"),
        ("szl_axle_call", "Allowlisted passthrough for any of the 16 AXLE endpoints (secondary oracle)"),
        ("yuyay_gate_check", "Run the 13-axis Yuyay gate over input (input-as-data defense) + Khipu receipt"),
        ("khipu_append_and_verify", "Append a Khipu link and recompute-verify the append-only chain"),
        ("dsse_sign", "Real ECDSA P-256 DSSE envelope (honesty=UNSIGNED when no key in process)"),
        ("mesh_quorum_status", "Byzantine n>=3f+1 mesh-quorum status over named organs"),
        ("puriq_master_tool", "THE named PURIQ entrypoint: Yuyay-13 -> quorum -> Khipu -> DSSE"),
        ("governance_pacbayes_bound", "Published PAC-Bayes (McAllester) generalization bound (F7), real closed-form"),
    ]
    for name, desc in card_tools:
        input_schema = {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        } if name == "szl_github_estate_snapshot" else {
            "type": "object",
            "properties": {},
            "additionalProperties": True,
        }
        if name == "szl_owned_cortex_infer":
            input_schema = {
                "type": "object", "additionalProperties": False, "required": ["prompt"],
                "properties": {
                    "prompt": {"type": "string", "minLength": 1, "maxLength": 4000},
                    "max_new_tokens": {"type": "integer", "minimum": 16, "maximum": 128, "default": 64},
                    "k": {"type": "integer", "minimum": 1, "maximum": 4, "default": 3},
                },
            }
        tools.append({
            "name": name, "description": desc,
            "inputSchema": input_schema,
        })
    return {
        "serverInfo": {"name": "hatun-mcp", "version": "1.0.1",
                       "vendor": "SZL Holdings",
                       "description": "Doctrine-aware MCP server — PURIQ governance "
                                      "(Yuyay-13 gate, Khipu receipts, DSSE-signed "
                                      "responses) extended to the world's agents."},
        "authentication": {"required": True,
                            "schemes": ["apiKey"] + (["x402"] if _X402 is not None else []),
                            "note": "Provide an SZL API key as Authorization: Bearer szl_... "
                                    "An explicit operator scope binding is required."
                                    + (" Alternatively, a Cloudflare Monetization Gateway "
                                       "PAYMENT-CONTEXT verified at this origin admits "
                                       "the read-only profile on /mcp/."
                                       if _X402 is not None else "")},
        "http_transport_policy": _http_transport_policy(),
        "tools": tools, "resources": [
            {"uri": "hatun://khipu/recent", "description": "Recent Khipu receipts"},
            {"uri": "hatun://doctrine/locked-numbers", "description": "Doctrine v11 LOCKED numbers"},
        ], "prompts": [],
        "governance": {"protocol_revision": DOCTRINE["protocol_revision"],
                       "signer_mode": SIGNER.mode,
                       "doctrine_locked": {k: DOCTRINE[k] for k in
                                           ("lean_declarations", "lean_sorries_total", "yuyay_axes")}},
    }


def _deterministic_json_bytes(value: dict) -> bytes:
    """Serialize public discovery artifacts into one stable UTF-8 byte form."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _exact_source_revision(value: str | None) -> str | None:
    revision = (value or "").strip().lower()
    if len(revision) == 40 and all(
        character in "0123456789abcdef" for character in revision
    ):
        return revision
    return None


def _build_manifest_attestation(
    *,
    manifest_bytes: bytes,
    signer: DsseSigner,
    source_revision: str | None,
) -> dict:
    """Bind the exact served card bytes to an in-toto Statement v1.

    This function has no request input. The caller caches its result once per
    process, so the public GET cannot be repurposed as a signing oracle.
    """
    digest = hashlib.sha256(manifest_bytes).hexdigest()
    revision = _exact_source_revision(source_revision)
    signing_state = "SIGNED" if signer.mode == "ECDSA-P256" else "UNSIGNED"
    statement = {
        "_type": IN_TOTO_STATEMENT_TYPE,
        "subject": [
            {
                "name": MCP_MANIFEST_URI,
                "digest": {"sha256": digest},
            }
        ],
        "predicateType": MCP_MANIFEST_PREDICATE_TYPE,
        "predicate": {
            "manifest": {
                "uri": MCP_MANIFEST_URI,
                "mediaType": "application/json",
                "byteLength": len(manifest_bytes),
            },
            "producer": {
                "service": "hatun-mcp",
                "repository": SOURCE_REPOSITORY,
                "sourceRevision": {
                    "state": "OBSERVED" if revision else "UNAVAILABLE",
                    "value": revision,
                },
            },
            "attestation": {
                "signingState": signing_state,
                "algorithm": "ECDSA-P256" if signing_state == "SIGNED" else None,
                "transparencyLog": "UNAVAILABLE",
            },
            "scope": {
                "integrity": "EXACT_BYTES",
                "runtimeToolParity": "NOT_ATTESTED",
                "mcpServerCardSpecification": "DRAFT_EXTENSION",
            },
        },
    }
    envelope = signer.sign_in_toto(statement)
    signed = envelope is not None
    if signed != (signing_state == "SIGNED"):
        raise RuntimeError("manifest attestation signer state is inconsistent")
    return {
        "schemaVersion": "1.0",
        "manifest": {
            "uri": MCP_MANIFEST_URI,
            "mediaType": "application/json",
            "byteLength": len(manifest_bytes),
            "digest": {"sha256": digest},
        },
        "statement": statement,
        "dsseEnvelope": envelope,
        "signing": {
            "state": signing_state,
            "signerMode": signer.mode,
            "keyid": DSSE_KEY_ID if signed else None,
            "publicKey": f"{PUBLIC_BASE}/pubkey" if signed else None,
            "transparencyLog": "UNAVAILABLE",
        },
        "receiptMinted": False,
    }


# These are immutable process artifacts. Every server-card alias serves the exact
# bytes hashed below, and the fixed attestation is signed at most once per start.
_SERVER_CARD_BYTES = _deterministic_json_bytes(_server_card())
# Bind the published card's tool names (read back out of the exact served bytes)
# so /api/console-state can MEASURE parity between the static discovery card and
# the live runtime registry instead of assuming they agree.
set_card_tool_names(
    [tool["name"] for tool in json.loads(_SERVER_CARD_BYTES)["tools"]]
)
_MANIFEST_ATTESTATION = _build_manifest_attestation(
    manifest_bytes=_SERVER_CARD_BYTES,
    signer=SIGNER,
    source_revision=os.environ.get("SZL_GIT_SHA"),
)
_MANIFEST_ATTESTATION_BYTES = _deterministic_json_bytes(_MANIFEST_ATTESTATION)


async def server_card(request: Request):
    return Response(
        _SERVER_CARD_BYTES,
        media_type="application/json",
        headers=_DISCOVERY_HEADERS,
    )


# Convenience aliases for the draft server-card discovery extension. This
# project's canonical document lives at /.well-known/mcp/server-card.json; the
# short, guessable paths are the ones a human pokes at first. They serve the SAME
# real card (not a redirect to avoid the http-scheme downgrade some proxies apply
# to 3xx Location headers) so "inspect the server card" resolves no matter which
# path the caller tried.
async def server_card_alias(request: Request):
    return Response(
        _SERVER_CARD_BYTES,
        media_type="application/json",
        headers=_DISCOVERY_HEADERS,
    )


async def manifest_attestation(request: Request):
    """Return the fixed in-toto/DSSE binding for the public MCP card."""
    return Response(
        _MANIFEST_ATTESTATION_BYTES,
        media_type="application/json",
        headers=_DISCOVERY_HEADERS,
    )


# The agent-connect descriptor: the real, working way to wire an MCP client into
# this server. Points at the trailing-slash /mcp/ endpoint (the streamable-HTTP
# app is mounted there; the bare /mcp 307-redirects, and behind the HF reverse
# proxy that redirect's Location downgrades to http://, which trips strict
# clients). Giving clients /mcp/ directly avoids the redirect entirely.
def _connect_info() -> dict:
    base = PUBLIC_BASE
    return {
        "service": "hatun-mcp",
        "transport": "streamable-http",
        "mcp_endpoint": f"{base}/mcp/",
        "sse_endpoint": None,
        "authentication": {
            "scheme": "apiKey",
            "header": "Authorization: Bearer szl_...",
            "note": "An explicitly admitted operator key is required; a key prefix alone is not authentication.",
        },
        "http_transport_policy": _http_transport_policy(),
        "server_card": f"{base}/.well-known/mcp/server-card.json",
        "manifest_attestation": MCP_MANIFEST_ATTESTATION_URI,
        "clients": {
            "claude_desktop": {
                "mcpServers": {
                    "hatun-mcp": {
                        "command": "npx",
                        "args": ["-y", "mcp-remote", f"{base}/mcp/",
                                 "--header", "Authorization: Bearer szl_YOUR_KEY"],
                    }
                }
            },
            "cursor": {
                "mcpServers": {
                    "hatun-mcp": {
                        "url": f"{base}/mcp/",
                        "headers": {"Authorization": "Bearer szl_YOUR_KEY"},
                    }
                }
            },
        },
        "docs": "https://github.com/szl-holdings/hatun-mcp",
    }


async def connect(request: Request):
    return JSONResponse(_connect_info())


async def build_info(request: Request):
    """Expose the exact protected Git revision injected by the Space deployer."""
    revision = os.environ.get("SZL_GIT_SHA", "").strip().lower()
    observed = len(revision) == 40 and all(
        character in "0123456789abcdef" for character in revision
    )
    return JSONResponse(
        {
            "service": "hatun-mcp",
            "build": {
                "state": "OBSERVED" if observed else "UNAVAILABLE",
                "revision": revision if observed else None,
            },
            "runtime": {
                "transport": "streamable-http",
                "protocol_revision": DOCTRINE["protocol_revision"],
            },
            "receipt_minted": False,
        },
        status_code=200 if observed else 503,
        headers={"Cache-Control": "no-store"},
    )


async def console_state_route(request: Request):
    """Real, in-request state for the human console.

    Reads the live FastMCP tool registry, the live Khipu chain, the signer and
    the injected build revision. Values that cannot be read are returned with an
    honest label instead of a number — nothing here is seeded or carried over.
    """
    payload = console_state(
        mcp=mcp,
        khipu=KHIPU,
        signer=SIGNER,
        doctrine=DOCTRINE,
        organ_summary=getattr(_server, "ORGAN_CATALOG_SUMMARY", None),
        public_base=PUBLIC_BASE,
    )
    auth_ready = http_auth_configured()
    payload["health"]["authentication"] = "CONFIGURED" if auth_ready else "UNAVAILABLE"
    if not auth_ready:
        payload["health"]["readiness"] = "NOT-READY"
    payload["http_transport_policy"] = _http_transport_policy()
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


_PROBE_TIMEOUT_SECONDS = 1.0
_PROBE_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chain-probe")
_PROBE_SLOT = threading.Lock()


async def _probe_chain() -> str:
    """Recheck on every probe. Bound both admission and the caller's wait."""
    try:
        async with asyncio.timeout(_PROBE_TIMEOUT_SECONDS):
            # KhipuChain.verify takes its own thread lock and walks the full
            # history. Never enqueue more work behind a timed-out verification.
            while not _PROBE_SLOT.acquire(blocking=False):
                await asyncio.sleep(0.01)
            try:
                job = _PROBE_EXECUTOR.submit(KHIPU.verify)
            except BaseException:
                _PROBE_SLOT.release()
                raise
            # A timeout or disconnect cannot stop a running thread. Only
            # completion of the underlying job may release its slot.
            job.add_done_callback(lambda _: _PROBE_SLOT.release())
            verified = await asyncio.wrap_future(job)
            return "VERIFIED" if verified is True else "FAILED"
    except Exception:
        return "UNAVAILABLE"


async def healthz(request: Request):
    state = await _probe_chain()
    available = state != "UNAVAILABLE"
    return JSONResponse(
        {"status": "ok" if available else "unavailable", "service": "hatun-mcp",
         "chain_verified": state == "VERIFIED", "signer_mode": SIGNER.mode,
         "protocol_revision": DOCTRINE["protocol_revision"]},
        status_code=200 if available else 503,
        headers={"Cache-Control": "no-store"},
    )


async def readyz(request: Request):
    """Report release readiness without hiding an unsigned or broken chain.

    Liveness and release readiness are deliberately separate. The process can
    remain alive while the receipt chain is invalid or the real signing key is
    absent; callers must not infer signed-tool readiness from ``/healthz``.
    """
    chain_state = await _probe_chain()
    chain_verified = chain_state == "VERIFIED"
    signer_mode = observed_signer_mode(SIGNER)
    signer_ready = signer_mode == "ECDSA-P256"
    auth_ready = http_auth_configured()
    ready = chain_verified and signer_ready and auth_ready
    return JSONResponse(
        {
            "status": "ready" if ready else "not_ready",
            "service": "hatun-mcp",
            "ready": ready,
            "checks": {
                "receipt_chain": chain_state,
                "receipt_storage": KHIPU.storage_kind,
                "receipt_replication_required": getattr(KHIPU, "replication_required", False),
                "signer": "CONFIGURED" if signer_ready else "UNAVAILABLE",
                "authentication": "CONFIGURED" if auth_ready else "UNAVAILABLE",
            },
            "signer_mode": signer_mode,
            "protocol_revision": DOCTRINE["protocol_revision"],
        },
        status_code=200 if ready else 503,
        headers={"Cache-Control": "no-store"},
    )


async def pubkey(request: Request):
    pem = SIGNER.public_key_pem()
    if pem is None:
        return PlainTextResponse("PLACEHOLDER: no signing key in this process.", status_code=200)
    return PlainTextResponse(pem, media_type="application/x-pem-file")


async def oauth_protected_resource(request: Request):
    """RFC 9728 Protected Resource Metadata (MCP OAuth 2.1 discovery).

    Advertises this process as an OAuth protected resource. No authorization
    server is configured in-repo yet — operator HTTP admission remains static
    bearer keys and optional x402 (see docs/HTTP_AUTHENTICATION.md) — so
    ``authorization_servers`` is empty. ``protocol_revision`` is not bumped
    until an authorization server actually fronts this endpoint.
    """
    del request
    return JSONResponse(
        {
            "resource": f"{PUBLIC_BASE}/mcp/",
            "authorization_servers": [],
            "bearer_methods_supported": ["header"],
            "resource_documentation": (
                "https://github.com/szl-holdings/hatun-mcp/blob/main/"
                "docs/HTTP_AUTHENTICATION.md"
            ),
        },
        headers={"Cache-Control": "no-store"},
    )


# The canonical JSON service descriptor.
# Returned to API/MCP clients (Accept: application/json, or no text/html). MCP
# transport handshakes never see HTML.
_INDEX_JSON = {
    "service": "hatun-mcp", "tagline": "the great context protocol",
    "mcp_endpoint": "/mcp/", "sse_endpoint": None,
    "server_card": "/.well-known/mcp/server-card.json",
    "oauth_protected_resource": OAUTH_PROTECTED_RESOURCE_PATH,
    "manifest_attestation": MCP_MANIFEST_ATTESTATION_PATH,
    "connect": "/connect",
    "healthz": "/healthz", "readyz": "/readyz", "build_info": "/api/build-info",
    "console_state": "/api/console-state", "pubkey": "/pubkey",
    "docs": "https://github.com/szl-holdings/hatun-mcp",
}


def _prefers_html(request: Request) -> bool:
    """Content-negotiate the root: serve the human console ONLY to browsers.

    A browser sends ``Accept: text/html...`` and ranks it above (or without)
    ``application/json``. MCP/SSE clients send ``application/json`` (or ``*/*``
    with no explicit html preference) and must keep receiving the JSON
    descriptor. We honor an explicit JSON request even if html is also listed:
    if the caller names application/json at all, we return JSON (safest for
    machine clients); html is served only when html is requested and json is
    NOT explicitly named.
    """
    accept = request.headers.get("accept", "").lower()
    if "application/json" in accept:
        return False
    return "text/html" in accept


async def index(request: Request):
    if _prefers_html(request):
        # no-store so the agentic live fetches always reflect current state.
        return HTMLResponse(CONSOLE_HTML, headers={"Cache-Control": "no-store"})
    return JSONResponse(_INDEX_JSON)


# Compose the Starlette app with the stateless Streamable HTTP transport.
#
# IMPORTANT: FastMCP's Streamable HTTP app runs a session manager that MUST be started
# via the ASGI lifespan. When we mount it under a parent Starlette app, the parent must
# adopt the child app's lifespan, otherwise the session manager never starts and /mcp
# returns 404. We build the streamable app at its own root path "" so the parent Mount
# at "/mcp" maps cleanly (no trailing-slash redirect), and we pass its lifespan up.
import contextlib

http_app = mcp.streamable_http_app(**STREAMABLE_HTTP_SETTINGS)


@contextlib.asynccontextmanager
async def lifespan(app):
    # Run the child app's session manager and task group.
    async with contextlib.AsyncExitStack() as stack:
        if http_app.router.lifespan_context is not None:
            await stack.enter_async_context(http_app.router.lifespan_context(http_app))
        yield


app = Starlette(
    routes=[
        Route("/", index),
        Route("/healthz", healthz),
        Route("/api/build-info", build_info),
        Route("/api/console-state", console_state_route),
        Route("/readyz", readyz),
        Route("/pubkey", pubkey),
        Route("/connect", connect),
        Route("/.well-known/mcp/server-card.json", server_card),
        Route(OAUTH_PROTECTED_RESOURCE_PATH, oauth_protected_resource),
        Route("/.well-known/mcp", server_card_alias),
        Route("/.well-known/mcp/", server_card_alias),
        Route(MCP_MANIFEST_ATTESTATION_PATH, manifest_attestation),
        Route("/server-card", server_card_alias),
        Route("/card", server_card_alias),
        Mount("/mcp", app=http_app),
    ],
    lifespan=lifespan,
)
app.add_middleware(GovernanceAuthMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
