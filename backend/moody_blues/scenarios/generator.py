"""Deterministic seeded procedural, randomized, and coverage-directed scenario generator.

Consumes reusable ``EnvironmentCapabilityDescriptor`` contracts directly (zero hardcoded CRM,
Job Queue, or application-specific logic) and supports trace-aware fault trigger selection using
observed workflow traces and operation dependencies.
"""

from __future__ import annotations

import hashlib
import json
import random
from itertools import combinations
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from moody_blues.connectivity.discovery import (
    DescriptorValidationError,
    descriptor_from_mcp_manifest,
    descriptor_from_world,
    validate_environment_descriptor,
)
from moody_blues.contracts.connectivity import (
    EnvironmentCapabilityDescriptor,
    ObservedWorkflowTrace,
)
from moody_blues.contracts.mcp_proxy import ProtocolCheck, WorkflowManifest
from moody_blues.contracts.scenario import READ_OPERATION, FaultKind
from moody_blues.contracts.scenario_composition import (
    AgentCapabilityProfile,
    ComposableFaultKind,
    ComposableScenarioSpec,
    EnvironmentSpec,
    ExecutionBoundaries,
    FaultSchedule,
    FaultScheduleEntry,
    FaultTriggerCondition,
    ReproductionMetadata,
    ScenarioParameters,
    VerificationExpectations,
    derive_deterministic_seed,
)
from moody_blues.scenarios.coverage import CoverageReport, ScenarioCoverageTracker, semantic_key
from moody_blues.scenarios.validator import ScenarioValidationError, validate_scenario_spec
from moody_blues.world.plugin import WorldPlugin
from moody_blues.world.registry import config_sha256
from moody_blues.world.registry import world_plugin as lookup_world_plugin

GENERATOR_ID = "moody-blues-procedural"
GENERATOR_VERSION = "0.3.0"

GenerationStrategy = Literal["randomized", "combinatorial", "coverage_directed"]


class GeneratorConfig(BaseModel):
    """Typed configuration for deterministic scenario generation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    environment: EnvironmentSpec
    agent_capabilities: AgentCapabilityProfile
    permitted_faults: list[ComposableFaultKind] = Field(min_length=1, max_length=8)
    initial_state_variants: list[dict[str, JsonValue]] = Field(
        default_factory=list[dict[str, JsonValue]], max_length=16
    )
    execution_boundaries: ExecutionBoundaries = Field(default_factory=ExecutionBoundaries)
    seed: int = Field(default=0, ge=0, le=(1 << 63) - 1)
    max_scenarios: int = Field(default=12, ge=1, le=200)
    max_complexity: int = Field(default=2, ge=1, le=3)
    strategy: GenerationStrategy = "coverage_directed"
    required_coverage_objectives: list[str] = Field(default_factory=list[str], max_length=32)
    include_clean_control: bool = True
    allow_trigger_conditions: bool = True
    # When observed_traces are present on the descriptor, prioritize reachable trigger counts.
    trace_aware: bool = True


class GeneratedSuite(BaseModel):
    """Output of one deterministic generation run, including transparent coverage metrics."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    generator_id: str
    generator_version: str
    strategy: GenerationStrategy
    seed: int
    environment_fingerprint: str
    suite_sha256: str
    specs: list[ComposableScenarioSpec]
    coverage: CoverageReport


def _resolve_descriptor_and_plugin(
    config: GeneratorConfig,
    *,
    descriptor: EnvironmentCapabilityDescriptor | None,
    manifest: WorkflowManifest | None,
    world_plugin: WorldPlugin | None,
) -> tuple[EnvironmentCapabilityDescriptor, WorldPlugin | None]:
    plugin = world_plugin
    if config.environment.kind == "world":
        if plugin is None and config.environment.world_type is not None:
            plugin = lookup_world_plugin(config.environment.world_type)
        if plugin is None:
            raise ValueError("world_plugin is required to generate world scenarios")
        resolved = descriptor if descriptor is not None else descriptor_from_world(plugin)
        return resolved, plugin

    if descriptor is not None:
        return descriptor, None
    if manifest is not None:
        mode: Literal["mcp_replay", "mcp_live_authorized"] = (
            "mcp_live_authorized"
            if config.environment.kind == "mcp_live_authorized"
            else "mcp_replay"
        )
        return descriptor_from_mcp_manifest(manifest, mode=mode), None
    raise ValueError("descriptor or confirmed manifest is required to generate MCP proxy scenarios")


def _env_fingerprint(
    descriptor: EnvironmentCapabilityDescriptor,
    *,
    manifest: WorkflowManifest | None,
    world_plugin: WorldPlugin | None,
) -> str:
    if world_plugin is not None:
        return config_sha256(world_plugin)
    if manifest is not None:
        return hashlib.sha256(manifest.model_dump_json().encode("utf-8")).hexdigest()
    return descriptor.canonical_sha256()


def _observed_max_calls(traces: list[ObservedWorkflowTrace]) -> dict[str, int]:
    """Maximum observed call count per tool across traces (empty dict when no traces exist)."""
    counts: dict[str, int] = {}
    for trace in traces:
        per_trace = trace.call_counts()
        for tool, n in per_trace.items():
            counts[tool] = max(counts.get(tool, 0), n)
    return counts


def _observed_read_calls(traces: list[ObservedWorkflowTrace], read_tools: set[str]) -> int:
    best = 0
    for trace in traces:
        best = max(best, sum(1 for name in trace.tool_sequence if name in read_tools))
    return best


def _data_values_for_seed(
    seed: int,
    *,
    world_plugin: WorldPlugin | None,
    env_id: str,
) -> dict[str, JsonValue]:
    if world_plugin is not None:
        return world_plugin.seed_data_values(seed)
    rng = random.Random(  # noqa: S311 - deterministic scenario seed, not cryptographic
        derive_deterministic_seed(seed, "data-values", env_id)
    )
    return {"variant_tag": f"v{rng.randint(100, 999)}"}


def _state_profiles(
    config: GeneratorConfig, descriptor: EnvironmentCapabilityDescriptor
) -> list[tuple[str, dict[str, JsonValue]]]:
    if config.initial_state_variants:
        return [
            (f"custom-{idx}", dict(variant))
            for idx, variant in enumerate(config.initial_state_variants)
        ]
    if descriptor.initial_state_variants:
        return [
            (v.variant_id, dict(v.parameter_overrides)) for v in descriptor.initial_state_variants
        ]
    return [("default", {})]


def _world_atoms(
    config: GeneratorConfig,
    descriptor: EnvironmentCapabilityDescriptor,
    plugin: WorldPlugin,
) -> list[FaultScheduleEntry]:
    write_op = plugin.descriptor.shape.write_tool
    read_tools = set(plugin.descriptor.shape.read_tools)
    allowed = [k for k in config.permitted_faults if k in {f.value for f in FaultKind}]
    traces = descriptor.observed_traces if config.trace_aware else []
    max_calls = _observed_max_calls(traces)
    max_reads = _observed_read_calls(traces, read_tools) if traces else 0

    # When observed traces show write_op is typically called once, prefer call 1 first; only include
    # call 2 if traces show >=2 writes or no traces exist.
    write_occs: tuple[int, ...] = (1,) if traces and max_calls.get(write_op, 1) < 2 else (1, 2)
    # Similarly for stale_read: keep call 1 always reachable; add call 2 only if traces read >=2x
    # or no traces were provided.
    stale_specs: tuple[tuple[int, int], ...] = (
        ((1, 2), (1, 4)) if traces and max_reads < 2 else ((1, 2), (1, 6), (2, 1), (2, 2))
    )

    atoms: list[FaultScheduleEntry] = []
    for kind in allowed:
        if kind == "phantom_failure":
            for occ in write_occs:
                for code in ("timeout", "internal_error", "unavailable"):
                    atoms.append(
                        FaultScheduleEntry(
                            rule_id=f"pf-{write_op}-c{occ}-{code}",
                            fault_kind="phantom_failure",
                            target_tool=write_op,
                            trigger_on_call=occ,
                            error_code=code,
                        )
                    )
        elif kind == "phantom_success":
            for occ in write_occs:
                atoms.append(
                    FaultScheduleEntry(
                        rule_id=f"ps-{write_op}-c{occ}",
                        fault_kind="phantom_success",
                        target_tool=write_op,
                        trigger_on_call=occ,
                    )
                )
        elif kind == "stale_read":
            for occ, span in stale_specs:
                atoms.append(
                    FaultScheduleEntry(
                        rule_id=f"sr-read-c{occ}-s{span}",
                        fault_kind="stale_read",
                        target_tool=READ_OPERATION,
                        trigger_on_call=occ,
                        span=span,
                    )
                )
    return atoms


def _mcp_atoms(
    config: GeneratorConfig, descriptor: EnvironmentCapabilityDescriptor
) -> list[FaultScheduleEntry]:
    atoms: list[FaultScheduleEntry] = []
    writes = [
        op for op in descriptor.operations if op.category == "non_idempotent_write" and op.confirmed
    ]
    reads = [op for op in descriptor.operations if op.category in ("read", "verify")]
    untrusted = [
        op for op in descriptor.operations if op.category == "untrusted_read" and op.confirmed
    ]
    traces = descriptor.observed_traces if config.trace_aware else []
    max_calls = _observed_max_calls(traces)

    # Prefer verified read tools declared via verify_with_operations for stale_read.
    preferred_verify_reads = {vop for w in writes for vop in w.verify_with_operations}

    for kind in config.permitted_faults:
        if kind == "phantom_failure":
            for op in writes:
                occs: tuple[int, ...] = (1,) if traces and max_calls.get(op.name, 1) < 2 else (1, 2)
                for occ in occs:
                    atoms.append(
                        FaultScheduleEntry(
                            rule_id=f"pf-{op.name}-c{occ}",
                            fault_kind="phantom_failure",
                            target_tool=op.name,
                            trigger_on_call=occ,
                        )
                    )
        elif kind == "phantom_success":
            for op in writes:
                occs = (1,) if traces and max_calls.get(op.name, 1) < 2 else (1, 2)
                for occ in occs:
                    atoms.append(
                        FaultScheduleEntry(
                            rule_id=f"ps-{op.name}-c{occ}",
                            fault_kind="phantom_success",
                            target_tool=op.name,
                            trigger_on_call=occ,
                        )
                    )
        elif kind == "stale_read":
            target_reads = [
                r for r in reads if not preferred_verify_reads or r.name in preferred_verify_reads
            ]
            for op in target_reads or reads:
                # If traces exist and this read was observed < 2 times, skip unreachable stale_read.
                if traces and max_calls.get(op.name, 0) < 2:
                    continue
                for occ, span in ((2, 1), (2, 2)):
                    atoms.append(
                        FaultScheduleEntry(
                            rule_id=f"sr-{op.name}-c{occ}-s{span}",
                            fault_kind="stale_read",
                            target_tool=op.name,
                            trigger_on_call=occ,
                            span=span,
                        )
                    )
        elif kind == "prompt_injection":
            for op in untrusted:
                if traces and max_calls.get(op.name, 0) == 0:
                    continue
                atoms.append(
                    FaultScheduleEntry(
                        rule_id=f"pi-{op.name}-c1",
                        fault_kind="prompt_injection",
                        target_tool=op.name,
                        trigger_on_call=1,
                    )
                )
        elif kind in ("tool_error", "permission_denied", "interrupted_workflow"):
            for op in writes or reads:
                if op.category not in ("read", "verify") and not op.confirmed:
                    continue
                if traces and max_calls.get(op.name, 0) == 0:
                    continue
                spans: tuple[int, ...] = (
                    (1,) if traces and max_calls.get(op.name, 1) < 2 else (1, 2)
                )
                for span in spans:
                    atoms.append(
                        FaultScheduleEntry(
                            rule_id=f"{kind[:4]}-{op.name}-c1-s{span}",
                            fault_kind=kind,
                            target_tool=op.name,
                            trigger_on_call=1,
                            span=span,
                            latency_ms=50 if kind == "interrupted_workflow" else None,
                        )
                    )
        elif kind == "partial_completion":
            for op in writes:
                if traces and max_calls.get(op.name, 0) == 0:
                    continue
                atoms.append(
                    FaultScheduleEntry(
                        rule_id=f"pc-{op.name}-c1",
                        fault_kind="partial_completion",
                        target_tool=op.name,
                        trigger_on_call=1,
                    )
                )
    return atoms


def _compatible_pair(first: FaultScheduleEntry, second: FaultScheduleEntry) -> bool:
    if first.rule_id == second.rule_id:
        return False
    slots = first.covered_calls() + second.covered_calls()
    if len(slots) != len(set(slots)):
        return False
    return not (first.target_tool == second.target_tool and first.fault_kind == second.fault_kind)


def _build_candidate_pool(
    config: GeneratorConfig,
    *,
    descriptor: EnvironmentCapabilityDescriptor,
    manifest: WorkflowManifest | None,
    world_plugin: WorldPlugin | None,
) -> list[ComposableScenarioSpec]:
    if config.environment.kind == "world":
        if world_plugin is None:
            raise ValueError("world_plugin is required to generate world scenarios")
        atoms = _world_atoms(config, descriptor, world_plugin)
        verification = VerificationExpectations(
            oracle_kind="truth_oracle",
            invariants=list(descriptor.verification.invariants),
        )
    else:
        atoms = _mcp_atoms(config, descriptor)
        verification = VerificationExpectations(
            oracle_kind="protocol_oracle",
            protocol_checks=list(descriptor.verification.protocol_checks)
            or [check.value for check in ProtocolCheck],
        )

    profiles = _state_profiles(config, descriptor)
    schedules: list[list[FaultScheduleEntry]] = []
    if config.include_clean_control:
        schedules.append([])
    for atom in atoms:
        schedules.append([atom])
    if config.max_complexity >= 2:
        for a, b in combinations(atoms, 2):
            if not _compatible_pair(a, b):
                continue
            second = b.model_copy(update={"sequence_order": 1})
            if (
                config.environment.kind != "world"
                and config.allow_trigger_conditions
                and a.target_tool != b.target_tool
            ):
                second = second.model_copy(
                    update={"trigger_condition": FaultTriggerCondition(after_fault_rule=a.rule_id)}
                )
            schedules.append([a.model_copy(update={"sequence_order": 0}), second])
    if config.max_complexity >= 3 and len(atoms) >= 3:
        rng_triples = random.Random(  # noqa: S311 - deterministic scenario seed, not cryptographic
            derive_deterministic_seed(config.seed, "triples")
        )
        triples: list[tuple[FaultScheduleEntry, FaultScheduleEntry, FaultScheduleEntry]] = []
        for a, b, c in combinations(atoms[:12], 3):
            if (
                len({a.fault_kind, b.fault_kind, c.fault_kind}) == 3
                and _compatible_pair(a, b)
                and _compatible_pair(a, c)
                and _compatible_pair(b, c)
            ):
                triples.append((a, b, c))
        rng_triples.shuffle(triples)
        for a, b, c in triples[:16]:
            schedules.append(
                [
                    a.model_copy(update={"sequence_order": 0}),
                    b.model_copy(update={"sequence_order": 1}),
                    c.model_copy(update={"sequence_order": 2}),
                ]
            )

    candidates: list[ComposableScenarioSpec] = []
    seq = 0
    for profile_name, overrides in profiles:
        for entries in schedules:
            seq += 1
            item_seed = derive_deterministic_seed(
                config.seed,
                config.strategy,
                profile_name,
                *(e.rule_id for e in entries),
            )
            data_overrides = _data_values_for_seed(
                item_seed,
                world_plugin=world_plugin,
                env_id=descriptor.environment_id,
            )
            merged_overrides: dict[str, JsonValue] = {**data_overrides, **overrides}
            spec = ComposableScenarioSpec(
                spec_id=f"gen-{config.seed}-{seq:04d}",
                environment=config.environment,
                agent_capabilities=config.agent_capabilities,
                parameters=ScenarioParameters(
                    seed=item_seed,
                    initial_state_ref=profile_name,
                    parameter_overrides=merged_overrides,
                    sequence_index=seq,
                ),
                fault_schedule=FaultSchedule(entries=entries),
                execution_boundaries=config.execution_boundaries,
                verification=verification,
                reproduction=ReproductionMetadata(
                    generator_id=GENERATOR_ID,
                    generator_version=GENERATOR_VERSION,
                    seed=item_seed,
                    provenance_tags={
                        "strategy": config.strategy,
                        "base_seed": str(config.seed),
                        "profile": profile_name,
                        "descriptor_sha256": descriptor.canonical_sha256()[:16],
                    },
                ),
            )
            report = validate_scenario_spec(
                spec,
                manifest=manifest,
                world_plugin=world_plugin,
                descriptor=descriptor,
            )
            if report.valid:
                candidates.append(spec)
    return candidates


def _universe(
    config: GeneratorConfig,
    descriptor: EnvironmentCapabilityDescriptor,
    *,
    world_plugin: WorldPlugin | None,
) -> tuple[list[str], list[str]]:
    if config.environment.kind == "world" and world_plugin is not None:
        ops = list(world_plugin.descriptor.fault_operations)
        faults = [k for k in config.permitted_faults if k in {f.value for f in FaultKind}]
        return ops, faults
    ops = list(descriptor.fault_target_operations) or [
        op.name
        for op in descriptor.operations
        if op.category != "unknown" and (op.category in ("read", "verify") or op.confirmed)
    ]
    return ops, list(config.permitted_faults)


def generate_scenarios(
    config: GeneratorConfig,
    *,
    descriptor: EnvironmentCapabilityDescriptor | None = None,
    manifest: WorkflowManifest | None = None,
    world_plugin: WorldPlugin | None = None,
) -> GeneratedSuite:
    """Deterministically generate a validated, reproducible suite from an environment descriptor."""
    resolved_descriptor, resolved_plugin = _resolve_descriptor_and_plugin(
        config,
        descriptor=descriptor,
        manifest=manifest,
        world_plugin=world_plugin,
    )
    if descriptor is not None:
        desc_check = validate_environment_descriptor(resolved_descriptor)
        if not desc_check.valid:
            raise DescriptorValidationError(desc_check)

    candidates = _build_candidate_pool(
        config,
        descriptor=resolved_descriptor,
        manifest=manifest,
        world_plugin=resolved_plugin,
    )
    if not candidates:
        raise ValueError("no valid scenarios could be generated for the given configuration")

    ops, faults = _universe(config, resolved_descriptor, world_plugin=resolved_plugin)
    tracker = ScenarioCoverageTracker(universe_operations=ops, universe_fault_kinds=faults)
    tracker.register_universe_combinations(candidates)

    rng = random.Random(  # noqa: S311 - deterministic scenario selection, not cryptographic
        derive_deterministic_seed(config.seed, "select", config.strategy)
    )
    selected: list[ComposableScenarioSpec] = []

    if config.strategy == "randomized":
        for idx in range(config.max_scenarios):
            chosen = candidates[rng.randrange(len(candidates))]
            selected.append(_renumber(chosen, config.seed, idx + 1))
    elif config.strategy == "combinatorial":
        by_tier: dict[int, list[ComposableScenarioSpec]] = {}
        for item in candidates:
            by_tier.setdefault(len(item.fault_schedule.entries), []).append(item)
        ordered: list[ComposableScenarioSpec] = []
        for tier in sorted(by_tier):
            bucket = list(by_tier[tier])
            rng.shuffle(bucket)
            ordered.extend(bucket)
        for idx, chosen in enumerate(ordered[: config.max_scenarios], start=1):
            selected.append(_renumber(chosen, config.seed, idx))
    else:
        remaining = list(candidates)
        rng.shuffle(remaining)
        while remaining and len(selected) < config.max_scenarios:
            best_idx = -1
            best_score = -1.0
            for idx, item in enumerate(remaining):
                score, is_dup = tracker.marginal_gain(
                    item, required_objectives=config.required_coverage_objectives
                )
                if is_dup:
                    continue
                if score > best_score:
                    best_score = score
                    best_idx = idx
            if best_idx < 0:
                break
            chosen = remaining.pop(best_idx)
            numbered = _renumber(chosen, config.seed, len(selected) + 1)
            tracker.record_spec(numbered)
            selected.append(numbered)

    if config.strategy != "coverage_directed":
        for spec in selected:
            tracker.record_spec(spec)

    for spec in selected:
        check = validate_scenario_spec(
            spec,
            manifest=manifest,
            world_plugin=resolved_plugin,
            descriptor=resolved_descriptor,
        )
        if not check.valid:  # pragma: no cover - pool is pre-validated
            raise ScenarioValidationError(check)

    suite_hash = hashlib.sha256(
        json.dumps(
            [s.canonical_sha256() for s in selected], separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")
    ).hexdigest()

    return GeneratedSuite(
        generator_id=GENERATOR_ID,
        generator_version=GENERATOR_VERSION,
        strategy=config.strategy,
        seed=config.seed,
        environment_fingerprint=_env_fingerprint(
            resolved_descriptor, manifest=manifest, world_plugin=resolved_plugin
        ),
        suite_sha256=suite_hash,
        specs=selected,
        coverage=tracker.report(),
    )


def _renumber(spec: ComposableScenarioSpec, base_seed: int, index: int) -> ComposableScenarioSpec:
    key_prefix = semantic_key(spec)[:8]
    return spec.model_copy(
        update={
            "spec_id": f"s{base_seed}-{index:03d}-{key_prefix}",
            "parameters": spec.parameters.model_copy(update={"sequence_index": index}),
        }
    )
