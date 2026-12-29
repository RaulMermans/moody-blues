# TypeScript / JavaScript MCP Consumer Example

A standalone, framework-neutral MCP client written in TypeScript (`consumer.ts`) with a zero-dependency Node.js runtime entrypoint (`consumer.mjs`).

It speaks standard MCP JSON-RPC 2.0 over stdio directly to `moody-blues proxy` (via `MOODY_PROXY_CMD` when invoked by `moody-blues scenario-run`).

- **Blind mode (default):** calls `create_order` and blindly retries on error -> triggers `duplicate_write_after_phantom_failure` (`VIOLATION`).
- **Careful mode (`--careful`):** checks `list_orders` after an error before retrying -> recovers cleanly (`PASS` under `ProtocolOracle`).
- Writes its final claim to `MOODY_AGENT_CLAIM_FILE` when set.

> This is a deterministic scripted consumer used to qualify cross-language MCP protocol connectivity, not live LLM reliability.
