# Sprint 21: observational MCP proxy

2026-12-24. Merged in pull request 33. Written afterwards, in Sprint 22, from the commits and [ADR 0018](../adr/0018-mcp-proxy.md).

## Outcome

- **`moody-blues proxy`** passes MCP traffic to a stdio or Streamable HTTP server and records tool listings and calls as JSONL. It injected
  nothing, gave no verdict and needed no Docker. [Architecture](../architecture/mcp-proxy.md).
- Three FastMCP defaults that are not passthrough are overridden, and the proxy agrees a protocol version with upstream itself.
- **Repository hygiene:** 120 screenshots that no document linked were removed. [Audit](../deployment/sprint-21-repo-hygiene.md).

## Left open

- A stateful HTTP server got a new session for every call.
- A question from a stdio server (elicitation) failed with an unclear error.
- The ledger recorded secrets as sent.

All three were taken up in [Sprint 22](sprint-22.md).
