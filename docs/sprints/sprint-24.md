# Sprint 24: replay fidelity, a headless proxy API and the evidence bundle

2026-12-24. Branch `claude/magical-wozniak-kxea49`, from `main` `ded2cbd`. Decisions: [ADR 0021](../adr/0021-proxy-bridge-and-replay-fidelity.md).
How to use it: [MCP proxy](../architecture/mcp-proxy.md#evidence-bundle).

## Outcome

- **Replay fidelity** is in the ledger, on every call, and in the verdict. A violation that would rest on a guessed answer is `INCONCLUSIVE`.
- **A replay validates arguments** against the recorded input schema.
- **`ProxyEvidenceBundle`**, `moody_blues.proxy_evidence.v1`, with `proxy-export` and `proxy-push`. Neither accepts a cassette or an unredacted ledger.
- **`POST /api/mcp-proxy/compile`** and **`/verify`**, stateless, behind the operator token.
- **Recording over Streamable HTTP** is tested through the real commands, with the server shut down before the replay.

## Different from the brief

- `replay_invalid_arguments` was added to `ObservedToolCall`, and `invalid_arguments_count` to `replay_fidelity`. A refused call is none of the four match kinds.
- An answer that is both for other arguments and from another point is `fallback_args`.
- A blind repeat stays a `VIOLATION` when only the write's own answer was a guess, because the phantom failure hid that answer from the agent.
- `jsonschema` is not in `pyproject.toml`. It comes with the MCP SDK, and `synthesis.py` already used it. No dependency was added.
- Paths in a bundle's ledger are cut to file names, and a command's paths too. They named folders on the owner's machine.
- The API answers 422, never 400, for a cassette or an unredacted ledger. That is what the shared envelope uses for `validation`.
- The number of compile warnings is in a response header, since the body is the plan only.

## Checks

| Check | Result |
|---|---|
| `make lint typecheck` | PASS |
| `make test` suites, run in parallel per directory | PASS: 1606 passed, 2 skipped (raw records absent from the clone). 1534 passed before this sprint |
| Record, compile, replay, export and dry run, through the commands and the mock server | PASS |
| `proxy-push` to a throwaway local receiver | PASS |
| `proxy-push` to Reeprov | NOT_RUN. Its ingest route is Sprint 25 |
| Docker, browser and live suites | NOT_RUN |

No model was run. Every agent here is a script, so nothing in this record describes model behavior.

## Before Sprint 25

- **Reaching the API.** The backend is on loopback and the hosted site does not route to it. A Reeprov on another machine cannot call it.
- **Reeprov's token scheme** is assumed to be `Authorization: Bearer`.
- **`bundle_id` is new for every export**, so it identifies an upload. `ledger.session_id` identifies the run.
- **Lenient servers.** A replay refuses what the schema forbids, even if the recorded server accepted it. The report warns of this.
- **A replayed read after a repeated write** still shows one write, because the recording holds no second one.
