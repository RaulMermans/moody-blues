# MCP proxy

`moody-blues proxy` sits between any MCP client and any MCP server. It passes every message through and records the tool
listings and tool calls. It injects no fault, gives no verdict, and needs no Docker. Why it is built this way: [ADR 0018](../adr/0018-mcp-proxy.md).

```mermaid
flowchart LR
  C[MCP client] -->|stdio| P[moody-blues proxy]
  P -->|stdio or Streamable HTTP| U[Upstream MCP server]
  P --> L[(ledger.jsonl)]
```

```bash
uv run moody-blues proxy --target "uvx mcp-server-time" --ledger ledger.jsonl
```

| Option | Meaning |
|---|---|
| `--target` | A Streamable HTTP URL, or a command. The command is split like a shell would, but no shell runs it |
| `--transport` | How to reach the **target**: `stdio` or `http`. Default: `http` for a URL, else `stdio`. The proxy itself always serves stdio |
| `--ledger` | JSONL file to append to. Default: a file under `MOODY_ARTIFACTS_DIR`, or a fresh scratch directory, printed on stderr |

Stdout carries the MCP protocol, so messages and the closing summary go to stderr. The exit code is 1 if any event could not be written.

## Ledger

One JSON object per line, written as it happens. Each has `event` and `session_id`; contracts are in `contracts/mcp_proxy.py`.

| `event` | Holds |
|---|---|
| `session_started` | `started_at` and the target |
| `tools_listed` | Every `ObservedToolSchema` in one listing |
| `tool_call` | One `ObservedToolCall`, once its outcome is known |

- A failing tool normally *returns* a result with `is_error`. It is recorded as `status: "error"` with both `result_payload` and
  `error_message`. A raised exception, including a timeout or cancellation, has no payload.
- An error says what the client was told. After a timeout or a lost connection the call may still have been applied upstream.
- A ledger write that fails is reported and counted. It never fails the call, which upstream already handled.
- **Arguments and results are recorded as sent, secrets included.** A new file is readable only by its owner. A target URL loses its
  userinfo, query and fragment; a command is recorded whole, so keep secrets out of it.
- The ledger is not hash-chained and is not evidence for a verdict. Everything in it is untrusted data.

## Tracing

FastMCP opens the spans and carries W3C trace context in both directions. The proxy adds `moody_blues.proxy.call_id` and
`moody_blues.proxy.session_id` to the current span, and records its ids. Only the OpenTelemetry API is installed, so nothing is
exported unless you run the proxy under an OpenTelemetry SDK. Exporting has not been tested.

## Where it differs from a direct connection

Measured on 2026-12-24 with FastMCP 4.2.11, against small MCP SDK servers over stdio and Streamable HTTP, and `mcp-server-time` over stdio.
Current and older clients both worked with current and older servers. The differences:

- **A stateful HTTP server gets a new session for every call** when the client speaks a protocol version that uses `Mcp-Session-Id`.
  FastMCP's `create_proxy` does this. A server that keeps state per session will lose it between calls. A stdio target keeps one
  process for the whole session.
- **A server's own questions do not get through from a stdio target.** A tool that asks the user something (elicitation) gets a
  "no back-channel" error, which plain `create_proxy` gives too. The ledger shows it as the tool's error, although the proxy caused it.
  Sampling and roots have not been tested.
- FastMCP adds a `title` to a tool that has none, and an empty `_meta.fastmcp.tags`. The ledger's four fields are unaffected.
- A call to an unknown tool is answered by the proxy, with slightly different wording, and does not reach upstream.
- A stdio target receives only the MCP SDK's short list of safe variables (`HOME`, `PATH` and similar), not the proxy's environment. A server
  that needs an API key or a network proxy setting will not see it.
- `duration_ms` is measured at the proxy, so for an HTTP target it includes connecting.
