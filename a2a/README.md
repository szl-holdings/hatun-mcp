# A2A AgentCard (proposal, v1.0)

**Status: PROPOSE-ONLY.** This branch adds the A2A discovery artifact. The
`supportedInterfaces[0].url` endpoint (`https://a-11-oy.com/a2a/v1`) is the
planned binding; it is NOT yet served. Serving this card at
`/.well-known/agent-card.json` and landing the JSONRPC v1.0 binding are the
implementation steps this PR proposes. Nothing here changes the MCP surface,
the governed tool catalog, or any deployed route.

## Why A2A

hatun-mcp already speaks MCP (agent-to-tools). A2A is the complementary
horizontal layer (agent-to-agent): publishing an AgentCard lets any A2A-capable
agent discover and DELEGATE to our governed tools instead of re-implementing
them. The estate differentiator stays intact end to end: a delegation through
this gateway carries Khipu receipts, DSSE signatures, the Yuyay-13 acceptance
gate, Byzantine mesh-quorum arithmetic (n >= 3f+1), and the PAC-Bayes
governance bound. MCP remains the tool layer; A2A is the delegation layer.

## Card notes (spec compliance, reviewed against A2A 1.0.1, Oct 21 2026)

- `supportedInterfaces` (v1.0) replaces the old top-level url/transport fields;
  protocol version 1.0 declared per interface.
- `capabilities.streaming: true` matches the existing SSE/streamable-HTTP
  transport; `pushNotifications: false` (not implemented).
- `securitySchemes.hatunOpsKey` is an httpAuth bearer scheme. Credentials are
  provisioned out-of-band and MUST never appear inside the card (spec common-
  mistake rule).
- `version` is the card/service version (0.1.0-a2a-proposal), independent of
  the protocol version.

## Skills mapping (from the live tool catalog, 2026-12-06)

| Skill id | Tools mapped |
| --- | --- |
| governed_inference | szl_owned_cortex_infer, szl_a11oy_code_chat, szl_companion_reason, szl_a11oy_operator_reason |
| governance_gates | yuyay_gate_check, khipu_append_and_verify, dsse_sign, mesh_quorum_status, puriq_master_tool, governance_pacbayes_bound |
| estate_osint | szl_killinchu_detect, szl_killinchu_cue, szl_drone_lookup |
| formal_verify | szl_lean_verify, szl_formula_evaluate |
| estate_state | szl_github_estate_snapshot, szl_frontier_chain_read, szl_wayra_recent, szl_doctrine_lookup |
| health_battery | szl_immune_scan, szl_a11oy_sentinel_scan, szl_battery_score, szl_yuyay_score, szl_thesis_query, szl_holo_cells, szl_lambda_quorum, szl_yachay_dome_predict, szl_anatomy_3d_render |
| axle_oracle | the eight AXLE secondary-oracle tools (register_axle_bridge) |

## Wiring plan (what lands after merge + owner GO)

1. Serve this card at `https://a-11-oy.com/.well-known/agent-card.json`.
2. Add an A2A JSONRPC v1.0 binding at `/a2a/v1` that fronts the SAME governed
   tool catalog (no parallel state, same KHIPU/SIGNER singletons).
3. Task lifecycle: message -> skill routing -> governed tool call -> receipted
   artifact return (text/plain + application/json output modes).

Merge is owner-gated per estate doctrine. Draft PR, no force, no admin.
