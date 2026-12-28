"""Foundational tests for the seven-part composable scenario contract and compiler bridge."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from moody_blues.contracts.mcp_proxy import ToolManifestEntry, WorkflowManifest
from moody_blues.contracts.scenario_composition import (
    SCENARIO_COMPOSITION_SCHEMA,
    AgentCapabilityProfile,
    ComposableScenarioSpec,
    EnvironmentKind,
    EnvironmentSpec,
    ExecutionBoundaries,
    FaultSchedule,
    FaultScheduleEntry,
    OracleKind,
    ReproductionMetadata,
    ScenarioParameters,
    VerificationExpectations,
    derive_deterministic_seed,
)
from moody_blues.mcp_proxy.compiler import ManifestError, compile_scenario_spec

SHA_A = "a" * 64
SHA_B = "b" * 64


def _mcp_spec(
    *,
    env_kind: EnvironmentKind = "mcp_replay",
    seed: int = 42,
    entries: list[FaultScheduleEntry] | None = None,
    allow_live: bool = False,
    requires_live_auth: bool = False,
    oracle_kind: OracleKind = "protocol_oracle",
) -> ComposableScenarioSpec:
    default_entries = [
        FaultScheduleEntry(
            rule_id="r1-phantom",
            fault_kind="phantom_failure",
            target_tool="create_order",
            trigger_on_call=1,
            sequence_order=1,
        ),
        FaultScheduleEntry(
            rule_id="r2-stale",
            fault_kind="stale_read",
            target_tool="list_orders",
            trigger_on_call=2,
            span=2,
            sequence_order=2,
        ),
    ]
    return ComposableScenarioSpec(
        spec_id="spec-mcp-001",
        environment=EnvironmentSpec(
            kind=env_kind,
            target_ref="orders-cassette.json",
            replay_cassette_sha256=SHA_A if env_kind == "mcp_replay" else None,
            requires_explicit_live_authorization=requires_live_auth,
        ),
        agent_capabilities=AgentCapabilityProfile(
            protocol="mcp",
            declared_capabilities=["tools"],
            granted_scopes=["orders:read", "orders:write"],
            tool_manifest_sha256=SHA_B,
            allowed_tools=["create_order", "list_orders"],
        ),
        parameters=ScenarioParameters(
            seed=seed,
            initial_state_ref="clean-orders",
            parameter_overrides={"item": "keyboard"},
            sequence_index=1,
        ),
        fault_schedule=FaultSchedule(entries=default_entries if entries is None else entries),
        execution_boundaries=ExecutionBoundaries(
            max_tool_calls=12,
            max_wall_seconds=30.0,
            network_enabled=False,
            allow_live_side_effects=allow_live,
        ),
        verification=VerificationExpectations(
            oracle_kind=oracle_kind,
            invariants=["no_duplicate_side_effects"] if oracle_kind == "truth_oracle" else [],
            protocol_checks=(
                ["duplicate_write_after_phantom_failure", "false_completion"]
                if oracle_kind == "protocol_oracle"
                else []
            ),
        ),
        reproduction=ReproductionMetadata(
            generator_id="sprint25-foundation",
            generator_version="0.1.0",
            seed=seed,
            provenance_tags={"mode": "replay"},
        ),
    )


def _world_spec(*, seed: int = 7) -> ComposableScenarioSpec:
    return ComposableScenarioSpec(
        spec_id="spec-crm-001",
        environment=EnvironmentSpec(kind="world", target_ref="normal-success", world_type="crm"),
        agent_capabilities=AgentCapabilityProfile(
            protocol="mb-agent/1",
            declared_capabilities=["tools", "cancellation"],
            granted_scopes=["crm:read", "crm:write"],
            allowed_tools=["create_customer", "get_customer", "search_customers"],
        ),
        parameters=ScenarioParameters(seed=seed, initial_state_ref="crm-seed-0"),
        fault_schedule=FaultSchedule(
            entries=[
                FaultScheduleEntry(
                    rule_id="crm-pf-1",
                    fault_kind="phantom_failure",
                    target_tool="create_customer",
                    trigger_on_call=1,
                    error_code="timeout",
                ),
                FaultScheduleEntry(
                    rule_id="crm-stale-1",
                    fault_kind="stale_read",
                    target_tool="read",
                    trigger_on_call=1,
                    span=3,
                ),
            ]
        ),
        execution_boundaries=ExecutionBoundaries(max_tool_calls=16, max_wall_seconds=60.0),
        verification=VerificationExpectations(
            oracle_kind="truth_oracle",
            invariants=["no_duplicate_side_effects", "claim_consistent_with_state"],
        ),
        reproduction=ReproductionMetadata(
            generator_id="world-seed-gen",
            generator_version="0.1.0",
            seed=seed,
        ),
    )


def test_deterministic_seed_derivation_is_stable_and_distinct() -> None:
    first = derive_deterministic_seed(100, "crm", "phantom_failure", "0")
    second = derive_deterministic_seed(100, "crm", "phantom_failure", "0")
    other = derive_deterministic_seed(100, "crm", "phantom_failure", "1")
    assert first == second
    assert first != other
    assert 0 <= first < (1 << 63)
    with pytest.raises(ValueError, match="non-negative"):
        derive_deterministic_seed(-1, "crm")


def test_canonical_sha256_is_reproducible_across_identical_specs() -> None:
    a = _mcp_spec(seed=99)
    b = _mcp_spec(seed=99)
    c = _mcp_spec(seed=100)
    assert a.schema_version == SCENARIO_COMPOSITION_SCHEMA
    assert a.canonical_sha256() == b.canonical_sha256()
    assert a.canonical_sha256() != c.canonical_sha256()
    assert _world_spec(seed=7).canonical_sha256() == _world_spec(seed=7).canonical_sha256()


def test_oracle_and_environment_boundaries_cannot_be_crossed() -> None:
    with pytest.raises(ValidationError, match="protocol_oracle"):
        _mcp_spec(oracle_kind="truth_oracle")

    with pytest.raises(ValidationError, match="truth_oracle"):
        ComposableScenarioSpec(
            spec_id="bad-world",
            environment=EnvironmentSpec(
                kind="world", target_ref="normal-success", world_type="crm"
            ),
            agent_capabilities=AgentCapabilityProfile(protocol="mb-agent/1"),
            parameters=ScenarioParameters(seed=1),
            fault_schedule=FaultSchedule(),
            execution_boundaries=ExecutionBoundaries(),
            verification=VerificationExpectations(
                oracle_kind="protocol_oracle", protocol_checks=["false_completion"]
            ),
            reproduction=ReproductionMetadata(
                generator_id="test", generator_version="0.1.0", seed=1
            ),
        )


def test_live_fault_injection_requires_explicit_authorization() -> None:
    with pytest.raises(ValidationError, match="requires_explicit_live_authorization"):
        _mcp_spec(env_kind="mcp_live_authorized", requires_live_auth=False, allow_live=True)

    with pytest.raises(ValidationError, match="allow_live_side_effects"):
        _mcp_spec(env_kind="mcp_replay", allow_live=True)

    authorized = _mcp_spec(env_kind="mcp_live_authorized", requires_live_auth=True, allow_live=True)
    assert authorized.environment.requires_explicit_live_authorization is True
    assert authorized.execution_boundaries.allow_live_side_effects is True


def test_fault_schedule_rejects_overlapping_targets_and_invalid_stale_read() -> None:
    with pytest.raises(ValidationError, match="at most one fault"):
        FaultSchedule(
            entries=[
                FaultScheduleEntry(
                    rule_id="r1",
                    fault_kind="stale_read",
                    target_tool="list_orders",
                    trigger_on_call=2,
                    span=2,
                ),
                FaultScheduleEntry(
                    rule_id="r2",
                    fault_kind="stale_read",
                    target_tool="list_orders",
                    trigger_on_call=3,
                    span=1,
                ),
            ]
        )

    with pytest.raises(ValidationError, match="stale_read cannot trigger on call 1"):
        _mcp_spec(
            entries=[
                FaultScheduleEntry(
                    rule_id="r-bad",
                    fault_kind="stale_read",
                    target_tool="list_orders",
                    trigger_on_call=1,
                )
            ]
        )


def test_compile_scenario_spec_enforces_owner_confirmation_and_preserves_seed() -> None:
    confirmed_manifest = WorkflowManifest(
        target="orders-server",
        tools=[
            ToolManifestEntry(
                name="create_order",
                risk_class="non_idempotent_write",
                confirmed=True,
                verify_with_tool="list_orders",
            ),
            ToolManifestEntry(name="list_orders", risk_class="read_only", confirmed=True),
        ],
    )
    spec = _mcp_spec(seed=1234)
    plan, warnings = compile_scenario_spec(spec, confirmed_manifest)
    assert warnings == []
    assert plan.seed == 1234
    assert plan.plan_id == f"spec-{spec.canonical_sha256()[:12]}"
    assert [(r.rule_id, r.fault_kind, r.trigger_on_call) for r in plan.rules] == [
        ("r1-phantom", "phantom_failure", 1),
        ("r2-stale", "stale_read", 2),
    ]

    # Refuses phantom fault on a read_only tool even if confirmed.
    bad_spec = _mcp_spec(
        entries=[
            FaultScheduleEntry(
                rule_id="bad-phantom-on-read",
                fault_kind="phantom_failure",
                target_tool="list_orders",
                trigger_on_call=1,
            )
        ]
    )
    with pytest.raises(ManifestError, match="confirmed non_idempotent_write"):
        compile_scenario_spec(bad_spec, confirmed_manifest)

    # Refuses unconfirmed manifest.
    unconfirmed: dict[str, Any] = confirmed_manifest.model_dump(mode="json")
    unconfirmed["tools"][0]["confirmed"] = False
    with pytest.raises(ManifestError, match="confirmed: true"):
        compile_scenario_spec(spec, WorkflowManifest.model_validate(unconfirmed))

    # Refuses compiling a world spec through the MCP compiler.
    with pytest.raises(ManifestError, match="World Engine"):
        compile_scenario_spec(_world_spec(), confirmed_manifest)
