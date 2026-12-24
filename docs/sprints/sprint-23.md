# Sprint 23: workflow manifest, scenario compiler and shadow replay

2026-12-24. Branch `claude/wonderful-johnson-tfj5nd`, from `main` `b812054`. Decisions: [ADR 0020](../adr/0020-workflow-manifest-and-shadow-replay.md).
How to use it: [MCP proxy](../architecture/mcp-proxy.md#the-safe-loop).

## Outcome

- **`proxy-init`** drafts a manifest from a server or a cassette. **`proxy-compile`** turns a confirmed one into a fault plan, and refuses one that is not.
- **`proxy --record`** and **`proxy --replay`**: faults run against real answers with no server and no side effects.
- **Phantom successes** are made from the output schema and checked against it.
- **Injections** can reach named texts in a structured result.
- **Depth cap** of 64 in the ledger.
- Proxy commands moved out of `cli.py` into `mcp_proxy/commands.py`.
- The demo in `examples/mcp-proxy/` runs the whole loop.

## Different from the brief

- `access.py` held no file permissions; it tells reads from writes. The owner-only file helpers were added there, and the ledger now uses them too.
- `ObservedToolSchema` has a new optional `output_schema`. A replay without it could not serve the recorded tools.
- `ProxyFaultPlan` has a new optional `declared_risk`, so that the proxy and the oracle use the owner's word.
- Replay does not match by order alone. It follows the writes that were replayed, for the reason in the ADR.
- `proxy-compile --only` was added, because a plan with every fault does not show which one an agent reacted to.
- A server that sets only `readOnlyHint: false` gives `unknown`, not a write class: it did not say whether a repeat is harmful.

## Checks

| Check | Result |
|---|---|
| `make lint typecheck` | PASS |
| `make test` suites, run in parallel per directory | PASS: 1534 passed, 2 skipped (raw records absent from the clone). 1455 passed before this sprint |
| Record, init, compile, replay and verify, through the commands and the mock server | PASS |
| Recording over Streamable HTTP, and against a server from outside this repository | NOT_RUN |
| Docker, browser and live suites | NOT_RUN. Nothing they cover changed |

No model was run. Every agent here is a script, so nothing in this record describes model behavior.

## Before Sprint 24

- **Never upload a cassette.** A bridge should send the redacted ledger and the verdict, and `target.replay_path` so that a replay is labeled as one.
- **Read the replay summary with the verdict.** It says when an answer was guessed, but only on stderr. A bridge needs those counts in the ledger.
- **A replay does not validate arguments.** A call the real server would reject can get a recorded success.
- **One clean pass is a thin recording.** Without a read after the write, a careful agent is shown the list from before it, with a warning.
- **Unclassified tools count as writes** when a replay keeps its place, unless the plan declares them.
- **Exceptions are not replayed**, so an upstream timeout seen while recording is missing from the cassette.
- **Resources and prompts** are still neither recorded, replayed nor faulted.
