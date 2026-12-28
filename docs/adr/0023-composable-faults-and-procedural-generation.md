# ADR 0023: Composable fault engine, procedural generation, replay fidelity, and live fault authorization

- **Date:** 2026-12-28
- **Status:** Accepted (Sprint 26)
- **Context:** Sprint 25 introduced `ComposableScenarioSpec` (`moody_blues.scenario_spec.v1`) and
  logged high-priority debt blocking procedural resilience testing: hardcoded `FaultSpec.operation`
  literals (TD-07), missing procedural & coverage-directed generators (TD-08), implicit live MCP
  fault injection (TD-09), replay exception & multi-write fidelity gaps (TD-14), and undeclared
  transitive dependencies `jsonschema` / `pyyaml` (TD-06).

## Decision

1. **Generalize `FaultSpec.operation` (TD-07):** Replace the closed literal
   `Literal["create_customer", "submit_job", "read"]` with a constrained operation identifier
   (`OperationName`), keeping per-world operation authorization strictly enforced by each trusted
   plugin's `check_fault_targets(value, operations=...)` and `WorldDescriptor.fault_operations`.
   CRM golden fixtures (`crm_e44393a.json`), `WORLD_TIERS`, and serialized JSON remain byte-identical.
2. **Extend MCP fault mechanisms declaratively (no executable fault code):** Add `span`
   (consecutive failures), non-executable `TriggerCondition` (`after_tool`, `after_fault_rule`,
   `min_writes`, `argument_contains`), `interrupted_workflow` (503 pre-execution interruption), and
   `partial_completion` (explicit partial-completion signal graded by `ProtocolOracle`). Separate
   fault definition, scheduling, delivery, and observed outcome via `FaultDeliverySummary`.
3. **Add `backend/moody_blues/scenarios/` for deterministic, non-LLM generation and world
   execution (TD-08):**
   - `validator.py`: 7-gate pre-execution safety and validity validator.
   - `coverage.py`: transparent coverage tracker with semantic equivalence deduplication.
   - `generator.py`: deterministic seeded `randomized`, `combinatorial`, and `coverage_directed`
     generator supporting both synthetic worlds and offline MCP replay.
   - `world_adapter.py`: parameterized CRM & Job Queue materializer executing through the
     unchanged `run_scenario` + `TruthOracle` pipeline and emitting `GeneratedRunEvidence`
     (`moody_blues.generated_run.v1`) with 1-command reproduction (`scenario-reproduce`).
   - `evaluation.py`: frozen comparative benchmark over development and held-out reference scripts.
4. **Upgrade offline MCP replay fidelity (TD-14):** Capture upstream exceptions
   (`RecordedUpstreamError`) in `ShadowCassetteEntry`, replay them distinctly from synthetic faults
   (`replay_upstream_error=True`, `injected_fault_id=None`), track multi-write phase drift, and
   record an explicit uncertainty warning whenever a replay shows a simulated duplicate write.
5. **Require explicit authorization for live MCP fault injection (TD-09):** Observation-only proxy
   operation and offline `--replay` remain default-safe without extra flags. Live `--target` with
   `--fault-plan` requires `--allow-live-faults --authorized-env <non-prod-label>` and refuses
   production-like environment names or HTTP hostnames.
6. **Declare `jsonschema` and `pyyaml` explicitly in `pyproject.toml` and refresh `uv.lock`
   (TD-06).**

## Consequences

- **Positive:** Moody Blues can now generate, validate, execute, measure coverage for, and
  deterministically reproduce diverse failure scenarios across CRM, Job Queue, and offline MCP
  replay without handcrafting every scenario or touching the Truth Oracle.
- **Preserved invariants:** Zero parallel fault engines; zero arbitrary executable fault code;
  `TruthOracle` and `ProtocolOracle` remain strictly separated; `moody_blues.proxy_evidence.v1`
  remains backward-compatible with Reeprov Sprint 33.
- **Known limits of live fault authorization:** `--authorized-env` and hostname checks catch
  accidental production targeting and enforce explicit operator opt-in, but cannot cryptographically
  prove that an arbitrary URL or stdio command does not touch production infrastructure. Offline
  replay and synthetic worlds remain the default safe path.
