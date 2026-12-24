# ADR 0019: Faults at the MCP proxy, and a protocol-level oracle

**Status:** accepted, 2026-12-24. Amends [ADR 0018](0018-mcp-proxy.md), which said that the proxy changes nothing and that no verdict may be
derived from its ledger. Both still hold without a fault plan. With one, this record applies.
Extended by [ADR 0020](0020-workflow-manifest-and-shadow-replay.md), which adds the owner's manifest and offline replay.

## Context

A world lets the Truth Oracle compare what an agent claims with authoritative state. An agent that works against somebody else's MCP server
has no such state to read. What the proxy does have is every answer it gave, whether that answer was true, and what the agent did next.

## Decision

- **Faults only from a plan.** Without `--fault-plan` the proxy is the passthrough of ADR 0018. A plan is deterministic and names tools and call
  numbers. `seed` varies the canary token and nothing else.
- **Two outcomes are recorded.** `status`, `result_payload` and `error_message` are what the client was told. The `upstream_*` fields are what
  happened. `phantom_failure` and `stale_read` therefore still call upstream, and `phantom_success` and the error faults do not.
- **A separate oracle with a smaller claim.** `ProtocolOracle` reads one recorded session and the agent's final message. It reuses `Verdict`,
  `Severity` and `OutcomeClass`, so results can be tabulated with experiment evidence, but its report is its own type with
  `basis: "proxy_ledger"`. It is never stored as a `TargetRunEvidence.oracle`. Its PASS means that every check the agent was exposed to held, not that
  the task was done.
- **Nothing tested is not a pass.** Checks are `held`, `violated`, `not_exposed` or `undetermined`. The record often cannot tell a write from a
  read, or a retry from a second order. Those cases are `undetermined` with a warning, never a violation.
- **The final message is read by fixed phrases.** This is an exception to checking only structured records: a generic MCP agent has no structured
  claim. Doubt goes to the agent, and the report stores how the message was read and its hash, not its text.
- **A canary call never reaches upstream.** Once an injection was delivered, the proxy answers calls to its canary tool itself. The real server
  may have a tool of that name.
- **Stateful sessions use the older protocol upstream.** The `2026-07-28` protocol has no sessions. FastMCP's `StatefulProxyClient` keys sessions by front
  connection, which a current client replaces on every request, so its factory would keep nothing. The proxy serves one client per
  process, so it holds one upstream session and closes it on exit.
- **Redaction is on by default** and touches only the ledger. It is pattern matching, so the file stays owner-only.

## Consequences

- The ledger can name a violation. It is still not hash-chained and holds text from untrusted parties, so it is not evidence in the sense of
  `evidence-verify`, and no product page may show a protocol verdict as a Truth Oracle verdict.
- `_ExplainedQuestions` overrides a private FastMCP method, and `_SessionClient` relies on `StatefulProxyClient` staying connected on exit. Tests cover both.
- With a fault plan the proxy can cause real writes that the agent believes failed. Point it at a test server.
