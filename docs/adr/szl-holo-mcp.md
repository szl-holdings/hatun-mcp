# Design record (ADR style): szl-holo-mcp

- **Status:** Proposed (design only). Not accepted. Not in force.
- **Date:** 2026-12-03, afternoon ET (America/New_York)
- **Author:** Chakana (enterprise and solution architect)
- **Product call:** Sumaq. This document does not place szl-holo-mcp on the roadmap.
- **Repo creation:** A new GitHub repository named `szl-holo-mcp` requires Stephen's own named yes. This record does not create one, and does not ask a bot to create one.
- **Relates to:** I08 (Vibe export, Frontier Systems Audit, 2026-12-03); hatun-mcp v8 measuring tools (I07); ADR-0018 (ingress guard layer; hatun stays shadow-only until `szl-hatun-mcp-v3` lands and `verify.sh` passes). ADR-0018 itself is an accepted architecture decision dated 2026-11-27 2:10 AM ET; it was **not** found on any `szl-holdings` default-branch `docs/adr/` tree at the time of writing (**VERIFIED** via GitHub code search: the only hit under `org:szl-holdings path:docs/adr` was `a11oy/docs/adr/ADR-0001-a11oy-state-store.md`). Numbering this record as ADR-0019 is therefore deferred.
- **Evidence pin:** `szl-holdings/hatun-mcp` `main` @ `bf1516b5fcae97ddb04ad277bda054e7af254d0b` (2026-12-03 1:35 PM ET). Facts about existing code below are labeled **VERIFIED** against that commit, or **UNKNOWN** if not inspected.

## Context

On 14 November 2026 at 11:25 PM ET, Stephen asked to push the frontier, coexist on Massed, evolve hatun, and "what do you recommend dream" (Vibe export T6, verbatim user line begins `psuhthe froiner now…`). The assistant's recommendation in that same turn included:

> Create: szl-holo-mcp. A second, tiny MCP whose resources are the receipt organism — every resource a receipt cell, position and identity from the hash, clients navigate the hologram over the protocol. The v4 hologram, protocol-ized.

The Vibe items file records that sentence as item **I08**. At 11:28 PM ET Stephen replied "go push the frontier now" (T7). I08 remains an idea: as of the 2026-12-03 export audit, no repository named `szl-holo-mcp` existed among 199 `szl-holdings` repos. A GitHub repository search for `org:szl-holdings szl-holo-mcp in:name` on 2026-12-03 still returned zero repositories (**VERIFIED**).

This record specifies a read-only MCP *surface* that exposes SZL receipts as MCP resources, how it should verify hashes and signatures, how it relates to hatun-mcp (which already measures parts of the same organism as tools), the trust boundary, and whether the work should live in a new repo or as a module inside hatun-mcp.

No implementation, deploy, tunnel, public exposure, or new spend is authorized by this document.

## Facts about the existing hatun-mcp surface

All of the following are **VERIFIED** from `hatun_mcp/server.py`, `hatun_mcp/backends.py`, `hatun_mcp/governance.py`, `hatun_mcp/dsse.py`, `hatun_mcp/server_http.py`, `docs/HTTP_AUTHENTICATION.md`, and `README.md` at `bf1516b5` unless noted.

### Tools already present (I07)

hatun-mcp is the flagship doctrine-aware MCP. It is not a tiny resource server. On `tools/list` it registers 38 static tools when `HATUN_MCP_DISABLE_DYNAMIC=true` (**VERIFIED**, README). Every tool invocation authenticates the client, runs the Yuyay-13 input gate, emits a Khipu receipt on success and failure, and returns a DSSE-signed (or honestly unsigned) response (**VERIFIED**, `server.py` module docstring).

Three v8 "measure and prove" tools already exist in `hatun_mcp/server.py`:

| Tool | What it does today | Backend |
| --- | --- | --- |
| `szl_holo_cells` | Pure local port of anatomy v4 Λ·HOLO cell math. FNV-1a (JS-exact, UTF-16 code units, signed-int32 `h01`) onto a trefoil spine. Same names + tree render the same organism. No network call. Trees admitted: `benchmark`, `receipts`, `mesh`. At most 256 names. | `B.holo_cells` → schema `szl.hatun.holo-cells/v1`. Each cell is `{name, tree, pos, col, size, pulse, hash}`. |
| `szl_frontier_chain_read` | Bounded GET of one sub-tree of the fixed public dataset `SZLHOLDINGS/frontier-54-runs` via `https://huggingface.co/api/datasets/…/tree/main/{tree}`. Path-validated tree, 262,144-byte budget, max 500 entries, 12 s timeout. Accepts no URL, token, or mutation. | Schema `szl.hatun.frontier-chain-read/v1`. Returns `entries` plus `digest_sha256` of the canonical kept entries. |
| `szl_battery_score` | Bounded GET of one estate-battery receipt from the same dataset (`/resolve/main/{path}`). Score is returned **AS MEASURED** under a typed contract (`kind: szl.estate-battery/mass-training`, `state: MEASURED`, non-empty string `score` and `model`). A contract miss is an honest mismatch, never a guess. | Schema `szl.hatun.battery-score/v1`. Also returns a `digest_sha256` over path, kind, state, score, and model. |

Related tools, not substitutes for a resource organism:

- `szl_khipu_verify` — governed POST of a receipt hash (optional merkle proof) to a flagship `/khipu/verify`. This is a tool call, not a resource read (**VERIFIED**).
- Governance and AXLE tools remain on hatun. AXLE tools are secondary oracles and fail-closed abstain (**VERIFIED**).

The README states the holo port is pinned by a parity test against deployed `v4_holo.js` executed under node (**VERIFIED** as a claim in README). Whether that parity test is present and green in CI at this commit was not re-run here (**UNKNOWN**).

### Resources already present

Two MCP resources are registered in `server.py`:

- `hatun://khipu/recent` — last 20 in-process Khipu receipts plus `chain_verified`.
- `hatun://doctrine/locked-numbers` — Doctrine v11 locked numbers.

The in-process Khipu chain is append-only sha256, `prev_hash`-linked, genesis `0*64`. Packet hashing is `json.dumps(sort_keys=True, separators=(",", ":"))` then sha256 hex. The chain is thread-safe in-memory; the module docstring states it does not establish durable delivery or restart recovery (**VERIFIED**, `KhipuChain`). `hatun://khipu/recent` is therefore this *process's* audit trail, not the estate-wide receipt organism in `frontier-54-runs`.

HTTP admission is stricter than the MCP registry. `docs/HTTP_AUTHENTICATION.md` and `_HTTP_READ_RESOURCES` admit `resources/read` only for `hatun://doctrine/locked-numbers`. A read of `hatun://khipu/recent` over the hosted HTTP transport fails closed with `resource_not_admitted_for_http` (**VERIFIED**). The public server card still *lists* both URIs (**VERIFIED**, `server_http.py`). That card/admission split is a hatun fact; a holo surface must not repeat it.

### Signatures

`DsseSigner` (`governance.py`) signs canonical JSON under DSSE PAE with ECDSA P-256 when `HATUN_MCP_SIGNING_KEY` or `HATUN_MCP_SIGNING_KEY_PATH` yields a P-256 private key. If the key is absent or unusable, the signer runs in honest `PLACEHOLDER` mode: the envelope is labeled, and no signature is produced. `sign_in_toto` returns `None` when unkeyed; callers must expose that as `UNSIGNED` and must never promote PLACEHOLDER to a cryptographic attestation (**VERIFIED**).

`DsseSigner` has `sign`, `sign_in_toto`, and `public_key_pem`. It has no public `verify()` method (**VERIFIED** absence on the class at this commit). The HTTP server serves `/pubkey` for DSSE verification (**VERIFIED**, `server_http.py` module docstring and routes). `BlsAggregator.verify` verifies BLS aggregates of organ receipt hashes, or is a no-op for the honest Merkle fallback (**VERIFIED**, `dsse.py`). Whether a live hatun process is currently in `ECDSA-P256` or `PLACEHOLDER` is a runtime fact and was not probed for this record (**UNKNOWN**).

## Decision needed

Build a second, *tiny*, **read-only** MCP whose primary objects are MCP **resources** representing the receipt organism (v4 hologram, protocol-ized), without creating a new GitHub repository until Stephen names that repo and says yes, and without treating this design as a product commitment until Sumaq so decides.

## Proposed shape (if Sumaq adopts it)

### Role

`szl-holo-mcp` is a companion surface, not a second flagship. hatun-mcp keeps governed *tools* (measure, prove, act under Yuyay, receipts, optional payment). The holo surface exposes the same organism as *resources* so a client can list and walk cells over MCP `resources/list`, `resources/templates/list`, and `resources/read`.

It must not grow a tool catalog, must not mint new Khipu receipts as a side effect of a resource read (reads are observations; they are not "success/failure" tool events), must not accept payment as a reason to widen the surface, and must not load a signing private key.

### Read-only protocol profile

Admit only:

- `initialize`, `notifications/initialized`, `notifications/cancelled`, `ping`
- `resources/list`, `resources/templates/list`, `resources/read`

Fail closed on every other method, including `tools/list` (return an empty list or a method-not-admitted error; do not advertise hatun's 38 tools), `tools/call`, `prompts/*`, and any write or subscribe verb. HTTP admission must be the same allowlist as the stdio profile: no "card lists it, transport refuses it" split.

Anonymous access, if ever enabled, is a publication decision and needs Stephen's named yes. Until then, authentication may mirror hatun's fail-closed default (`HATUN_MCP_ALLOW_ANON` defaults false — **VERIFIED**), but the holo process still must not see or log secrets or API-key material in resource bodies.

### Resource URIs and schemas

URI scheme: `holo://`. Names and paths are the same bounded charsets already used by hatun (`_FRONTIER_TREE_RE`, `_FRONTIER_PATH_RE`; no `..`; holo trees limited to `benchmark`, `receipts`, `mesh`).

| URI | Kind | Body schema (proposed) | Source |
| --- | --- | --- | --- |
| `holo://v4/tree/{tree}` | Organism (collection) | `szl.holo.organism/v1` wrapping `szl.hatun.holo-cells/v1` cells, plus the chain digest of the name list when the names came from a dataset tree | Local `holo_cell_for` over the file names returned by the existing frontier tree reader (or a caller-supplied name list only if that list is itself a resource, never a free-form URL) |
| `holo://v4/cell/{tree}/{name}` | One receipt cell | `szl.holo.cell/v1` = the existing cell object `{name, tree, pos, col, size, pulse, hash}` plus `verification` (client-recomputable: hash is the FNV-1a value) | Local math only |
| `holo://chain/{tree}` | sha256-DAG / tree listing | Reuse `szl.hatun.frontier-chain-read/v1` | Fixed origin + dataset only |
| `holo://receipt/{path}` | One stored receipt document | `szl.holo.receipt/v1`: path, canonical digest, payload (redacted of any secret-shaped fields), and a `verification` object (hash match, signature status) | Fixed dataset resolve route, same byte budget as today |
| `holo://battery/{path}` | Measured battery score | Reuse `szl.hatun.battery-score/v1` | Existing `battery_receipt_read` |

Templates must be advertised so a client can navigate `tree → cell` and `chain → receipt` without inventing URIs. Cell identity and position come only from the hash math; the server must not place a cell by any other rule.

`hatun://khipu/recent` is **not** copied onto this surface by default. That resource is process-local. If a future co-located deploy wants a live-chain window, it is a separate, explicitly named resource and a separate Sumaq/Stephen call.

v5 ("ray-wave subhologram layer") is I09, not I08. This surface is v4 only. A v5 resource namespace must not be reserved as if the layer existed (**VERIFIED** that the export found no sign of v5).

### Verification of hashes and signatures

Every `resources/read` response carries a `verification` object. Allowed statuses: `VERIFIED`, `UNSIGNED`, `FAILED`, `UNKNOWN`. Never invent a passing signature.

1. **Cell hash.** Recompute FNV-1a + placement from `name` and `tree`. If the stored `hash` or `pos`/`col`/`size` disagree, status is `FAILED` and the body is not presented as the organism. Clients can repeat the same check with no network (the math is the picture).
2. **Tree / receipt content hash.** Recompute `digest_sha256` the way `frontier_chain_read` and `battery_receipt_read` already do (canonical JSON of the declared fields). Mismatch or oversized/malformed upstream bytes: `FAILED`, honest error, no sampled substitute.
3. **Khipu packet hash (when a receipt is a Khipu packet).** Recompute sha256 of the sorted packet, including `prev_hash`, exactly as `KhipuChain._hash_packet` / `_verify_unlocked`. A broken `prev_hash` link is `FAILED`.
4. **DSSE.** Verify ECDSA P-256 over DSSE PAE against the *published* public key (hatun `/pubkey`, or the committed `PUBKEY_szlholdings-ec-p256.pem` if that is the declared key — whether the committed PEM matches a given runtime key was not checked here, **UNKNOWN**). Implement a verify-only helper; do not load `HATUN_MCP_SIGNING_KEY`. Empty signatures, `PLACEHOLDER` envelopes, or `sign_in_toto is None` are `UNSIGNED`, never `VERIFIED`. A bad signature is `FAILED`. A missing pubkey is `UNKNOWN` or `FAILED` (fail closed: do not serve the receipt as signed).
5. **Battery contract.** Re-run `validate_battery_receipt`. A mismatch stays a mismatch; the score is never guessed.
6. **BLS aggregates.** If a receipt carries a `BlsAggregator` envelope, verify only when mode is real BLS12-381. Merkle-fallback mode is disclosed and is not a BLS verification success.

Fail closed: invalid URI, path traversal, any caller-supplied origin/URL/token, redirect off the fixed Hugging Face origin, response over budget, or a method outside the read-only profile. No secret, key, `.env`, or token path is a legal resource path.

### Trust boundary

- Place the surface **behind the ADR-0018 guard gateway**, the same ingress that is planned in front of `szl-router` and hatun-mcp. Tool calls (if a client somehow issues them) fail closed. Rate limits are token buckets that return 429 with `Retry-After`, as in ADR-0018.
- This design does not authorize a canary, a tunnel hostname, or a public MCP directory listing. ADR-0018 keeps hatun shadow-only until `szl-hatun-mcp-v3` lands and `verify.sh` passes; a holo companion is at least as constrained. Public exposure needs Stephen's named yes.
- The process is verification-only: public keys and public datasets, no signing key, no AXLE key, no GitHub token, no payment settlement keys. Resource bodies must not echo credentials.
- Upstream is untrusted. Hugging Face tree and resolve responses are observations until hashes verify. Transport errors are honest misses (`UNAVAILABLE` / `transport_error`), never filled with fixtures.
- hatun remains the only writer of *hatun's* in-process Khipu chain. The holo surface does not append to it.

### Relation to hatun-mcp

```
                    ADR-0018 guard gateway (fail closed)
                     /                            \
              hatun-mcp                         szl-holo-mcp
         (38 governed tools,                (resources only:
          Yuyay, Khipu mint,                 cells, chain,
          DSSE sign, optional x402,          receipts, battery)
          hatun:// resources)
                     \                            /
                      shared libraries in hatun-mcp:
                      holo_cell_for / holo_cells,
                      frontier_chain_read,
                      battery_receipt_read,
                      Khipu hash rules,
                      DSSE verify-only helper
```

Do not reimplement the cell math. The v8 port exists specifically so the same chain always renders the same organism; a second copy would risk another signed-int32 drift (the bug already found and fixed when the Python port was written, per the Nov 14 turn).

hatun tools stay on hatun. The holo surface may *reuse* their backends as resource handlers; it must not re-export them as tools.

## Options

### Option A — New repository `szl-holdings/szl-holo-mcp`

Matches the Nov 14 recommended name and the "second, tiny MCP" framing: its own module, CI, and release cadence, a hard process boundary (no accidental tool registration, no signing key in the image).

Costs: Stephen must say yes to the repo by name. The cell math, path policy, and receipt contracts would have to be published as a shared package or duplicated. Two deploy units, two CI pins, two admission policies. Until that repo exists, there is nowhere in-org to land the design next to the code it describes.

### Option B — A module inside `szl-holdings/hatun-mcp` (recommended)

Add a small package (for example `hatun_mcp/holo_mcp/` or `hatun_mcp/holo_server.py`) and a second entrypoint that starts a resource-only MCP, importing the existing backends. The design doc lives at `docs/adr/szl-holo-mcp.md` (this file). No new GitHub repository.

This still is "a second, tiny MCP" at runtime: a separate process, a separate admission profile, no tool catalog, no private key. It is not a second *repository* until Stephen wants one. Shared math and contracts stay in one test tree (including the `v4_holo.js` parity pin). If Sumaq later wants a standalone repo, the module can be extracted after a named yes — the URI scheme and schemas should be stable enough to survive that move.

### Option C — Only add resources to the existing hatun server

The smallest code change, and the worst product shape. hatun would remain a large governed tool server; the "tiny MCP whose resources are the receipt organism" would be buried among 38 tools and a different HTTP admission policy. Rejected as the end state. Adding one or two `holo://` resources to hatun *in addition to* Option B is optional and is a later, separate change.

## Recommendation

**Option B.** Keep the product idea (a second, tiny, read-only MCP whose resources are the receipt organism). Implement it, if Sumaq adopts the idea, as a module and second entrypoint inside hatun-mcp. Do not create `szl-holo-mcp` until Stephen names that repository and says yes.

Sumaq decides whether this belongs on the roadmap at all. Implementation, deploy, tunnel, and publication each need their own later authorization. This pull request is documentation only.

## Consequences

- Clients can, in a future implementation, navigate the v4 hologram over MCP without calling hatun tools.
- hatun's measuring tools remain the governed, receipt-minting way to *run* a score or a verify.
- A verify-only DSSE helper still has to be written; it does not exist on `DsseSigner` today.
- Durable, estate-wide receipt storage remains the public `frontier-54-runs` dataset (and any later store Sumaq names). The in-process Khipu chain is not that store.
- Creating a new repo, merging this PR, self-approving, or involving Carlota-1 is out of scope for this change.
