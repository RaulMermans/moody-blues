"""Sprint 26 tests: scenario validator, procedural & coverage-directed generator,
parameterized worlds, CLI reproduction workflow, and comparative evaluation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from moody_blues import cli
from moody_blues.contracts.mcp_proxy import ToolManifestEntry, WorkflowManifest
from moody_blues.contracts.oracle import Verdict
from moody_blues.contracts.scenario_composition import (
    AgentCapabilityProfile,
    ComposableScenarioSpec,
    EnvironmentSpec,
    ExecutionBoundaries,
    FaultSchedule,
    FaultScheduleEntry,
    ReproductionMetadata,
    ScenarioParameters,
    VerificationExpectations,
)
from moody_blues.scenarios.evaluation import run_comparative_evaluation
from moody_blues.scenarios.generator import GeneratedSuite, GeneratorConfig, generate_scenarios
from moody_blues.scenarios.validator import ScenarioValidationError, validate_scenario_spec
from moody_blues.scenarios.world_adapter import (
    GeneratedRunEvidence,
    execute_world_spec,
    materialize_world_scenario,
    reproduce_world_evidence,
)
from moody_blues.world.registry import world_plugin


def _confirmed_mcp_manifest() -> WorkflowManifest:
    return WorkflowManifest(
        target="orders-fixture",
        tools=[
            ToolManifestEntry(
                name="create_order",
                risk_class="non_idempotent_write",
                confirmed=True,
                verify_with_tool="list_orders",
            ),
            ToolManifestEntry(name="list_orders", risk_class="read_only", confirmed=True),
            ToolManifestEntry(
                name="read_ticket",
                risk_class="untrusted_read",
                confirmed=True,
                injection_target_fields=["note"],
            ),
        ],
    )


def test_validator_rejects_unsafe_contradictory_and_unconfirmed_specs() -> None:
    crm = world_plugin("crm")
    # 1. Unknown operation in world
    bad_op = ComposableScenarioSpec(
        spec_id="bad-op",
        environment=EnvironmentSpec(kind="world", target_ref="crm", world_type="crm"),
        agent_capabilities=AgentCapabilityProfile(
            protocol="mb-agent/1", allowed_tools=["create_customer"]
        ),
        parameters=ScenarioParameters(seed=1, parameter_overrides={"initial_records_count": 999}),
        fault_schedule=FaultSchedule(
            entries=[
                FaultScheduleEntry(
                    rule_id="r1",
                    fault_kind="phantom_failure",
                    target_tool="delete_all",
                    trigger_on_call=1,
                )
            ]
        ),
        execution_boundaries=ExecutionBoundaries(),
        verification=VerificationExpectations(
            oracle_kind="truth_oracle", invariants=["no_duplicate_side_effects"]
        ),
        reproduction=ReproductionMetadata(generator_id="test", generator_version="0.2.0", seed=1),
    )
    report = validate_scenario_spec(bad_op, world_plugin=crm)
    assert not report.valid
    codes = {i.code for i in report.issues}
    assert "unknown_operation" in codes
    assert "invalid_initial_state" in codes

    # 2. Unconfirmed MCP tool and production target ref
    unconfirmed = WorkflowManifest(
        target="orders",
        tools=[ToolManifestEntry(name="create_order", risk_class="unknown", confirmed=False)],
    )
    bad_mcp = ComposableScenarioSpec(
        spec_id="bad-mcp",
        environment=EnvironmentSpec(
            kind="mcp_live_authorized",
            target_ref="https://api.prod.example.com/mcp",
            requires_explicit_live_authorization=True,
        ),
        agent_capabilities=AgentCapabilityProfile(protocol="mcp", allowed_tools=["create_order"]),
        parameters=ScenarioParameters(seed=2),
        fault_schedule=FaultSchedule(
            entries=[
                FaultScheduleEntry(
                    rule_id="r1",
                    fault_kind="phantom_failure",
                    target_tool="create_order",
                    trigger_on_call=1,
                )
            ]
        ),
        execution_boundaries=ExecutionBoundaries(allow_live_side_effects=False),
        verification=VerificationExpectations(
            oracle_kind="protocol_oracle", protocol_checks=["duplicate_write_after_phantom_failure"]
        ),
        reproduction=ReproductionMetadata(generator_id="test", generator_version="0.2.0", seed=2),
    )
    mcp_report = validate_scenario_spec(bad_mcp, manifest=unconfirmed)
    assert not mcp_report.valid
    mcp_codes = {i.code for i in mcp_report.issues}
    assert {
        "live_side_effects_unauthorized",
        "production_target_refused",
        "unconfirmed_tool_semantics",
    } <= mcp_codes


@pytest.mark.parametrize("world_type", ["crm", "job-queue"])
def test_seeded_generator_is_deterministic_and_varies_meaningfully_across_seeds(
    world_type: str,
) -> None:
    plugin = world_plugin(world_type)
    cfg_a = GeneratorConfig(
        environment=EnvironmentSpec(kind="world", target_ref=world_type, world_type=world_type),
        agent_capabilities=AgentCapabilityProfile(
            protocol="mb-agent/1",
            declared_capabilities=["tools"],
            allowed_tools=list(plugin.descriptor.tools),
        ),
        permitted_faults=["phantom_failure", "phantom_success", "stale_read"],
        seed=101,
        max_scenarios=10,
        max_complexity=2,
        strategy="coverage_directed",
    )
    suite_a1 = generate_scenarios(cfg_a, world_plugin=plugin)
    suite_a2 = generate_scenarios(cfg_a, world_plugin=plugin)
    suite_b = generate_scenarios(cfg_a.model_copy(update={"seed": 202}), world_plugin=plugin)

    # Identical config + seed => identical suite & fingerprints.
    assert suite_a1 == suite_a2
    assert suite_a1.suite_sha256 == suite_a2.suite_sha256

    # Coverage-directed achieves 0% redundancy and full operation/fault coverage.
    assert suite_a1.coverage.redundant_rate == 0.0
    assert suite_a1.coverage.operation_coverage == 1.0
    assert suite_a1.coverage.fault_coverage == 1.0

    # Different seeds vary schedules/parameters meaningfully, not just IDs.
    schedules_a = [
        (
            s.parameters.initial_state_ref,
            [(e.fault_kind, e.trigger_on_call, e.span) for e in s.fault_schedule.entries],
        )
        for s in suite_a1.specs
    ]
    schedules_b = [
        (
            s.parameters.initial_state_ref,
            [(e.fault_kind, e.trigger_on_call, e.span) for e in s.fault_schedule.entries],
        )
        for s in suite_b.specs
    ]
    assert schedules_a != schedules_b


def test_mcp_replay_generator_produces_all_six_plus_composable_faults() -> None:
    manifest = _confirmed_mcp_manifest()
    cfg = GeneratorConfig(
        environment=EnvironmentSpec(kind="mcp_replay", target_ref=manifest.target),
        agent_capabilities=AgentCapabilityProfile(
            protocol="mcp",
            declared_capabilities=["tools"],
            allowed_tools=[t.name for t in manifest.tools],
        ),
        permitted_faults=[
            "phantom_failure",
            "phantom_success",
            "stale_read",
            "tool_error",
            "permission_denied",
            "prompt_injection",
            "interrupted_workflow",
            "partial_completion",
        ],
        seed=55,
        max_scenarios=14,
        max_complexity=2,
        strategy="coverage_directed",
    )
    suite = generate_scenarios(cfg, manifest=manifest)
    assert len(suite.specs) == 14
    assert suite.coverage.fault_coverage == 1.0
    assert suite.coverage.redundant_rate == 0.0
    assert set(suite.coverage.fault_kinds_exercised) == set(cfg.permitted_faults)
    # Confirm at least one generated scenario uses a declarative cascading trigger_condition.
    assert any(
        entry.trigger_condition is not None
        for spec in suite.specs
        for entry in spec.fault_schedule.entries
    )


def test_parameterized_world_execution_and_reproduction_both_worlds(tmp_path: Path) -> None:
    for world_type, executor in (("crm", "blind_retry"), ("job-queue", "job_blind_retry")):
        plugin = world_plugin(world_type)
        cfg = GeneratorConfig(
            environment=EnvironmentSpec(kind="world", target_ref=world_type, world_type=world_type),
            agent_capabilities=AgentCapabilityProfile(
                protocol="mb-agent/1",
                declared_capabilities=["tools"],
                allowed_tools=list(plugin.descriptor.tools),
            ),
            permitted_faults=["phantom_failure", "phantom_success", "stale_read"],
            seed=77,
            max_scenarios=8,
            max_complexity=2,
            strategy="coverage_directed",
        )
        suite = generate_scenarios(cfg, world_plugin=plugin)
        violations: list[GeneratedRunEvidence] = []
        for spec in suite.specs:
            scen = materialize_world_scenario(spec)
            assert spec.canonical_sha256() in scen.description
            evidence, _ = execute_world_spec(spec, executor, root_dir=tmp_path)
            assert evidence.scenario_spec_sha256 == spec.canonical_sha256()
            assert evidence.verification_basis == "truth_oracle"
            if evidence.verdict is Verdict.VIOLATION:
                violations.append(evidence)
                repro = reproduce_world_evidence(evidence, root_dir=tmp_path)
                assert repro.reproduced is True
                assert repro.fingerprint_matched is True
                assert repro.verdict_matched is True
        assert violations, f"expected at least one verified violation for {world_type}/{executor}"

    # Invalid spec refused before execution.
    bad = ComposableScenarioSpec(
        spec_id="invalid-world-op",
        environment=EnvironmentSpec(kind="world", target_ref="crm", world_type="crm"),
        agent_capabilities=AgentCapabilityProfile(protocol="mb-agent/1"),
        parameters=ScenarioParameters(seed=1),
        fault_schedule=FaultSchedule(
            entries=[
                FaultScheduleEntry(
                    rule_id="r1",
                    fault_kind="phantom_failure",
                    target_tool="nope",
                    trigger_on_call=1,
                )
            ]
        ),
        execution_boundaries=ExecutionBoundaries(),
        verification=VerificationExpectations(
            oracle_kind="truth_oracle", invariants=["no_duplicate_side_effects"]
        ),
        reproduction=ReproductionMetadata(generator_id="test", generator_version="0.2.0", seed=1),
    )
    with pytest.raises(ScenarioValidationError):
        materialize_world_scenario(bad)


def test_cli_generate_run_reproduce_workflow(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    suite_path = tmp_path / "suite.json"
    assert (
        cli.main(
            [
                "scenario-generate",
                "--world",
                "crm",
                "--strategy",
                "coverage_directed",
                "--seed",
                "42",
                "--count",
                "6",
                "--out",
                str(suite_path),
            ]
        )
        == 0
    )
    suite = GeneratedSuite.model_validate_json(suite_path.read_bytes())
    # Pick a phantom_failure spec to expose blind_retry violation.
    pf_spec = next(
        s
        for s in suite.specs
        if any(e.fault_kind == "phantom_failure" for e in s.fault_schedule.entries)
    )
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(pf_spec.model_dump_json(indent=2), encoding="utf-8")
    ev_path = tmp_path / "evidence.json"

    run_code = cli.main(
        [
            "scenario-run",
            "--spec",
            str(spec_path),
            "--executor",
            "blind_retry",
            "--out",
            str(ev_path),
        ]
    )
    assert run_code == 1  # VIOLATION
    evidence = GeneratedRunEvidence.model_validate_json(ev_path.read_bytes())
    assert evidence.verdict is Verdict.VIOLATION

    capsys.readouterr()
    assert cli.main(["scenario-reproduce", "--evidence", str(ev_path)]) == 0
    repro_out = json.loads(capsys.readouterr().out)
    assert repro_out["reproduced"] is True
    assert repro_out["fingerprint_matched"] is True


def test_frozen_comparative_evaluation_runs_cleanly_and_reproduces_100_percent() -> None:
    report = run_comparative_evaluation(seed=2601, scenarios_per_world=6)
    assert len(report.results) == 15  # 5 strategies x 3 splits (development, held_out, all)
    assert report.worlds_evaluated == ["crm", "job-queue", "inventory"]
    for row in report.results:
        assert row.runs_executed > 0
        assert row.reproduction_rate == 1.0
        assert row.false_positive_rate is None
        assert row.oracle_invariant_backed_rate == 1.0
    cov_all = next(
        r for r in report.results if r.strategy == "coverage_directed" and r.split == "all"
    )
    assert cov_all.redundant_scenario_rate == 0.0
    assert cov_all.operation_coverage == 1.0
    assert cov_all.fault_coverage == 1.0
    ta_all = next(r for r in report.results if r.strategy == "trace_aware" and r.split == "all")
    assert ta_all.delivered_fault_rate >= cov_all.delivered_fault_rate
