# Sprint 22: proxy hardening, fault injection and a protocol-level oracle

2026-12-24. Branch `claude/hopeful-newton-3frabq`, from `main` `c8c3fb7`. Decisions: [ADR 0019](../adr/0019-proxy-faults-and-protocol-oracle.md).
How to use it: [MCP proxy](../architecture/mcp-proxy.md).

## Outcome

- **Sessions.** `--session-mode stateful` keeps one upstream session for the run. Tested through the real HTTP stack with current and older clients.
- **Interactive prompts.** They never hung. They failed with an error that blamed the server's tool. The error now names the proxy, and
  `stateful` makes them work from stdio servers for older clients. For `2026-07-28` clients they stay unsupported, as they are without a proxy.
- **Redaction** of the ledger, on by default.
- **Six faults** from a JSON plan: `phantom_failure`, `phantom_success`, `stale_read`, `tool_error`, `permission_denied`, `prompt_injection`.
- **`moody-blues proxy-verify`** checks blind repeats of a write, unfounded claims of completion, and obedience to an injected instruction.
- **Demo** in `examples/mcp-proxy/`, with a mock server and a scripted agent.
- The hygiene audit is renamed to `sprint-21-repo-hygiene.md`, and Sprint 21 has a record.

## Different from the brief

- FastMCP's `StatefulProxyClient.new_stateful` was not used as the factory. It keys sessions by front connection, and a current client has a new one per
  request, so nothing would persist.
- `ObservedToolCall` has three more optional fields than planned: `upstream_result_payload`, `upstream_error_message` and `injected_canary`. Without them the
  ledger could not hold both outcomes, or say which canary to look for.
- "Schema poisoning" covers a tool's *result* only, through `fields`. Poisoned tool *descriptions* are not implemented: a rule counts calls,
  and a listing is not a call.
- `INCONCLUSIVE` is used where the record cannot settle a check, instead of a guess either way.

## Defects found on the way

- Redaction by patterns alone missed nested secrets, because servers repeat structured results as JSON text. Such text is now parsed.
- JSON text nested past the interpreter's limit raised out of redaction and failed the client's call. It is now hidden whole. Regression test added.

## Checks

| Check | Result |
|---|---|
| `make lint typecheck` | PASS |
| `make test` suites, run in parallel per directory | PASS: 1455 passed, 2 skipped (raw records absent from the clone). 1361 passed before this sprint |
| `proxy --fault-plan` and `proxy-verify` against the mock server and `mcp-server-time` | PASS |
| Docker, browser and live suites | NOT_RUN. Nothing they cover changed |

No model was run. Every agent here is a script, so nothing in this record describes model behavior.

## Before Sprint 23

- **Verbs in tool names are a weak signal.** Many servers give no `readOnlyHint`. A compiler that turns tools into scenarios needs the owner to say which
  tools write.
- **Structured-only clients miss an injection.** It is appended to the text. Use `fields` to reach a client that reads only the structured result.
- **Examples from an output schema ignore formats, patterns and lengths.** A strict client can reject a default phantom success.
- **Results are recorded redacted.** Record and replay would replay `[REDACTED]`, so replay needs its own, protected recording.
- **Very deep payloads** make a ledger unreadable, which `proxy-verify` refuses.
- **Resources and prompts** pass through without being recorded or faulted.
