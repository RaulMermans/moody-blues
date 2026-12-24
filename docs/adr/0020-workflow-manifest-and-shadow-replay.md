# ADR 0020: An owner's manifest, and replay from a raw recording

**Status:** accepted, 2026-12-24. Extends [ADR 0019](0019-proxy-faults-and-protocol-oracle.md).

## Context

Fault plans were written by hand, and a phantom failure really performs the write it hides, so it needed a test server. Many servers do not say
which of their tools write. The ledger cannot be replayed, because it is redacted.

## Decision

- **The owner declares what each tool does**, in a manifest. A draft copies only what the server's annotations state outright. It reads nothing into names,
  and confirms nothing. A plan is not compiled while a tool is undeclared, or a write or untrusted read is unconfirmed.
- **The declaration travels in the plan**, as `declared_risk`. Otherwise the proxy and the oracle would fall back on hints and verbs, a stale read on a
  tool with an unusual name would never fire, and a duplicate order could not be judged.
- **A separate, raw cassette.** It is never mixed with the ledger, is created owner-only, and states that it is unredacted.
- **A replay is an in-memory MCP server** behind the same proxy, middleware and faults. There is one code path, and no transport to open.
- **A replay keeps its place.** Matching by arguments and order alone would show an agent that checks after a phantom failure the list from *before* its
  order, and punish it for being careful. Reads therefore follow the last replayed write.
- **Recording with a fault plan is refused.** The recording is of normal behavior; faults belong to the replay.
- **No new dependency.** PyYAML and `jsonschema` come with FastMCP and the MCP SDK. YAML falls back to JSON without PyYAML.

## Consequences

- A replay is only as good as its recording. Guesses are allowed, as asked arguments vary, but each is reported.
- `upstream_executed` in a replay's ledger is simulated. `target.replay_path` marks such a ledger.
- Synthetic successes are checked, but formats and patterns are only covered for common cases. The rest is a warning.
- A ledger or plan that uses the new fields cannot be read by an older version. Older files still load.
