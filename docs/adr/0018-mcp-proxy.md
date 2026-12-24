# ADR 0018: An observational MCP proxy on FastMCP

**Status:** accepted, 2026-12-24. Amended by [ADR 0019](0019-proxy-faults-and-protocol-oracle.md), which adds faults and a verdict from the ledger.

## Context

Testing an agent has needed an adapter in the sandbox and one of two built-in worlds. Agents that use MCP already have a
protocol boundary where their tool calls can be seen. Later work will inject faults and grade outcomes there. That needs a
proxy that is known to change nothing first.

## Decision

- A separate package, `mcp_proxy/`, that imports only its own contracts. It does not touch the sandbox, a world or the Oracle.
- **FastMCP**, through `create_proxy` and one `Middleware`. Writing the protocol by hand would mean tracking two protocol eras and two
  transports. Cost: `fastmcp` and 37 packages it brings in, none of which changed an existing locked version.
  `opentelemetry-api` was already installed and is now declared, because it is imported directly.
- Three FastMCP defaults are not passthrough, so they are overridden: `provider_error_strategy="raise"` (an unreachable server otherwise looks
  like one with no tools), `dereference_schemas=False` (schemas are otherwise rewritten) and `identity="upstream"`.
- The proxy agrees a protocol version with upstream itself, in a small `ProxyClient` subclass. `create_proxy` forces the client's version on upstream, and
  a server on the older MCP SDK refused every request from a current client.
- An error is read from `ToolResult.is_error` as well as from exceptions, because upstream errors arrive as results.
- The proxy serves stdio only. It opens no port.

## Consequences

- The remaining differences from a direct connection are listed in [the architecture page](../architecture/mcp-proxy.md). The main ones are
  a new upstream session per call for stateful HTTP servers, and elicitation failing from stdio targets. FastMCP's `StatefulProxyClient` may address
  the first, but not through `create_proxy`. Decide both before a failure seen here is blamed on an agent or a server.
- What the proxy records is an observation of untrusted parties. It is not evidence, and no verdict may be derived from it.
- A FastMCP upgrade can change passthrough behavior. `tests/unit/test_mcp_proxy.py` compares proxied and direct answers to catch that.
