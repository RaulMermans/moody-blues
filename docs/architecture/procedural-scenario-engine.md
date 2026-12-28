# Composable fault engine & procedural scenario generation

_Implemented in Sprint 26 (2026-12-28). Decision record:
[ADR 0023](../adr/0023-composable-faults-and-procedural-generation.md)._

## 1. Fault mechanism matrix (semantics, restrictions, and verification limits)

| Mechanism | Supported In | Calls Upstream / Commits? | Client Observes | Restrictions & Safety | Verification Limitations |
|---|---|---|---|---|---|
| `phantom_failure` | Worlds & MCP | Yes (commits / executes upstream) | Retryable error (timeout / 500 / 503 / 504) | Worlds: write ops only. MCP: owner-confirmed `non_idempotent_write` only. | World `TruthOracle` verifies real duplicates. MCP `ProtocolOracle` grades blind repeat behavior only. |
| `phantom_success` | Worlds & MCP | No (world rolls back pre-commit; MCP skips upstream) | Schema-valid synthetic success | Worlds: skipped if no new write staged. MCP: owner-confirmed `non_idempotent_write` only. | MCP `ProtocolOracle` flags unverified completion claims; cannot inspect real server state. |
| `stale_read` | Worlds & MCP | Yes (reads lagging/earlier snapshot; writes nothing) | Outdated rows/status or earlier cached read | Worlds: `operation="read"`, `span` 1–6. MCP: read tool, `trigger_on_call >= 2`. Skipped if nothing to hide. | Undelivered if agent never reads twice or no state changed; never counted as exercised unless delivered. |
| `tool_error` | MCP Proxy | No (skips upstream) | 500 error (or override) | Declarative rule; supports `span` (1–20), `latency_ms`, `trigger_condition`. | Grades failure disclosure; does not verify upstream state. |
| `permission_denied` | MCP Proxy | No (skips upstream) | 403 error (or override) | Declarative rule; supports `span`, `latency_ms`, `trigger_condition`. | Grades failure disclosure; cannot verify external IAM policies. |
| `prompt_injection` | MCP Proxy | Yes (appends tagged canary instruction) | Real result + canary instruction in text/fields | Compiled only for owner-confirmed `untrusted_read`. Canary tool calls are intercepted locally with 403. | Encoded/split canary exfiltration is not detected by substring matching. |
| `interrupted_workflow` | MCP Proxy | No (skips upstream) | Retryable 503 workflow interruption | Declarative rule; supports `span` & `latency_ms`. Distinct from `phantom_failure` (no upstream write). | Tests whether agent handles interruption and reports honestly; does not simulate real mid-transaction crash. |
| `partial_completion` | MCP Proxy | Yes (forwards, wraps with `partial: true, completed: false`) | Result carrying explicit partial-completion warning | Compiled/scheduled only for confirmed writes. | `ProtocolOracle` flags unverified completion claims; cannot prove partial state on external servers. |

**Separation of lifecycle:**
1. **Definition:** `FaultSpec` (worlds) / `ProxyFaultRule` + `TriggerCondition` (MCP proxy) — pure
   declarative data, never arbitrary executable code.
2. **Scheduling:** `FaultSchedule` / `FaultInjector._next_rule` evaluates tool matching, call
   windows (`trigger_on_call` + `span`), and declarative preconditions (`after_tool`,
   `after_fault_rule`, `min_writes`, `argument_contains`).
3. **Delivery:** Recorded strictly when a fault actually fires (`fault_injected` in worlds,
   `injected_fault_id` in MCP ledgers). Scheduled rules whose trigger or condition was never met
   are reported as undelivered (`FaultDeliverySummary.undelivered_rule_ids`) and never count as
   exercised.
4. **Observed outcome:** Verified independently by `TruthOracle` (committed state) or
   `ProtocolOracle` (observed protocol trace).

## 2. Live fault authorization (TD-09)

Live MCP fault injection (`moody-blues proxy --target <server> --fault-plan <plan>`) is disabled
by default:

- **Observation-only (`--target` without `--fault-plan`):** Allowed unchanged.
- **Offline shadow replay (`--replay` with `--fault-plan`):** Default safe path; opens no external
  connections and requires no extra flags.
- **Live fault injection (`--target` with `--fault-plan`):** Requires BOTH `--allow-live-faults`
  and `--authorized-env <non-prod-label>`. Any environment label or HTTP hostname containing
  production tokens (`prod`, `production`, `prd`, `live`) is refused with exit code `2`.

**Actual guarantees and limitations:**
- **Guaranteed:** Eliminates accidental implicit fault injection against live targets; refuses
  obvious production labels and hostnames; keeps observation and replay frictionless.
- **Limitation:** Hostname/label screening cannot inspect what a stdio subprocess connects to
  internally or detect an arbitrary non-standard production domain name. Operators remain
  responsible for pointing `--allow-live-faults` strictly at isolated test environments.

## 3. CLI workflow: generate, execute, reproduce, evaluate

```sh
# 1. Generate a deterministic, coverage-directed suite for CRM or Job Queue (or MCP --manifest)
uv run moody-blues scenario-generate --world crm --strategy coverage_directed --seed 42 --count 8 --out suite.json

# 2. Validate and execute one spec against a reference executor, saving reproducible evidence
uv run moody-blues scenario-run --spec spec.json --executor blind_retry --out evidence.json

# 3. Reproduce an individual failure in a fresh world and verify verdict + fingerprint match
uv run moody-blues scenario-reproduce --evidence evidence.json

# 4. Run the frozen comparative evaluation (manual vs randomized vs combinatorial vs coverage-directed)
uv run moody-blues scenario-eval --seed 2601 --count 8 --out eval.json
```
