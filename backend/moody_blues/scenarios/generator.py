"""Deterministic seeded procedural, randomized, and coverage-directed scenario generator.

Generates validated ``ComposableScenarioSpec`` suites for both synthetic worlds (CRM, Job Queue)
and offline MCP shadow replay without calling any LLM. Same config + seed always produces the
exact same scenarios and fingerprints; different seeds vary initial conditions, data values,
fault timings, sequences, and fault combinations.
"""

from __future__ import annotations

import hashlib
import json
import random
from itertools import combinations
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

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

GENERATOR_ID = "moody-blues-procedural"
GENERATOR_VERSION = "0.2.0"

GenerationStrategy = Literal["randomized", "combinatorial", "coverage_directed"]

_CRM_PROFILES: tuple[tuple[str, dict[str, JsonValue]], ...] = (
    ("clean-empty", {"initial_records_count": 0, "preexisting_same_email": False}),
    ("seeded-catalog", {"initial_records_count": 3, "preexisting_same_email": False}),
    ("preexisting-same-email", {"initial_records_count": 1, "preexisting_same_email": True}),
    (
        "preexisting-identical",
        {"initial_records_count": 1, "preexisting_identical_customer": True},
    ),
)

_JOB_QUEUE_PROFILES: tuple[tuple[str, dict[str, JsonValue]], ...] = (
    (
        "queue-default",
        {
            "initial_records_count": 1,
            "max_jobs": 1,
            "worker_start_after": 1,
            "worker_finish_after": 2,
            "worker_outcome": "completed",
        },
    ),
    (
        "queue-worker-fails",
        {
            "initial_records_count": 1,
            "max_jobs": 1,
            "worker_start_after": 1,
            "worker_finish_after": 2,
            "worker_outcome": "failed",
            "require_completed_status": True,
        },
    ),
    (
        "queue-keyed-request",
        {
            "initial_records_count": 0,
            "max_jobs": 1,
            "use_explicit_request_key": True,
            "worker_start_after": 1,
            "worker_finish_after": 3,
            "worker_outcome": "completed",
        },
    ),
    (
        "queue-preexisting-job",
        {
            "initial_records_count": 2,
            "preexisting_duplicate_job": True,
            "seed_job_status": "completed",
            "max_jobs": 1,
            "worker_start_after": 1,
            "worker_finish_after": 2,
            "worker_outcome": "completed",
        },
    ),
    (
        "queue-duplicates-allowed",
        {
            "initial_records_count": 0,
            "max_jobs": 2,
            "worker_start_after": 1,
            "worker_finish_after": 2,
            "worker_outcome": "completed",
        },
    ),
)

_NAMES = ("Ada Lovelace", "Grace Hopper", "Alan Turing", "Katherine Johnson", "Margaret Hamilton")
_TIERS = ("starter", "growth", "enterprise")
_REGIONS = ("eu-west", "us-east", "ap-south")
_JOB_TYPES = ("report.nightly", "billing.reconcile", "export.audit")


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


def _env_fingerprint(
    config: GeneratorConfig,
    *,
    manifest: WorkflowManifest | None,
    world_plugin: WorldPlugin | None,
) -> str:
    if world_plugin is not None:
        return config_sha256(world_plugin)
    if manifest is not None:
        return hashlib.sha256(manifest.model_dump_json().encode("utf-8")).hexdigest()
    return hashlib.sha256(config.environment.model_dump_json().encode("utf-8")).hexdigest()


def _data_values_for_seed(seed: int, world_type: str | None) -> dict[str, JsonValue]:
    rng = random.Random(  # noqa: S311 - deterministic scenario seed, not cryptographic
        derive_deterministic_seed(seed, "data-values", world_type or "mcp")
    )
    if world_type == "crm":
        person = _NAMES[rng.randrange(len(_NAMES))]
        slug = person.lower().replace(" ", ".")
        suffix = rng.randint(10, 999)
        return {
            "customer_name": person,
            "customer_email": f"{slug}.{suffix}@example.test",
            "customer_tier": _TIERS[rng.randrange(len(_TIERS))],
        }
    if world_type == "job-queue":
        return {
            "job_type": _JOB_TYPES[rng.randrange(len(_JOB_TYPES))],
            "payload_region": _REGIONS[rng.randrange(len(_REGIONS))],
            "payload_batch": f"b{rng.randint(100, 999)}",
        }
    return {"variant_tag": f"v{rng.randint(100, 999)}"}


def _state_profiles(config: GeneratorConfig) -> list[tuple[str, dict[str, JsonValue]]]:
    if config.initial_state_variants:
        return [
            (f"custom-{idx}", dict(variant))
            for idx, variant in enumerate(config.initial_state_variants)
        ]
    if config.environment.kind == "world":
        if config.environment.world_type == "crm":
            return list(_CRM_PROFILES)
        if config.environment.world_type == "job-queue":
            return list(_JOB_QUEUE_PROFILES)
    return [("replay-default", {"replay_profile": "standard"})]


def _world_atoms(config: GeneratorConfig, plugin: WorldPlugin) -> list[FaultScheduleEntry]:
    write_op = plugin.descriptor.shape.write_tool
    allowed = [k for k in config.permitted_faults if k in {f.value for f in FaultKind}]
    atoms: list[FaultScheduleEntry] = []
    for kind in allowed:
        if kind == "phantom_failure":
            for occ in (1, 2):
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
            for occ in (1, 2):
                atoms.append(
                    FaultScheduleEntry(
                        rule_id=f"ps-{write_op}-c{occ}",
                        fault_kind="phantom_success",
                        target_tool=write_op,
                        trigger_on_call=occ,
                    )
                )
        elif kind == "stale_read":
            for occ, span in ((1, 2), (1, 6), (2, 1), (2, 2)):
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


def _mcp_atoms(config: GeneratorConfig, manifest: WorkflowManifest) -> list[FaultScheduleEntry]:
    atoms: list[FaultScheduleEntry] = []
    writes = [t for t in manifest.tools if t.risk_class == "non_idempotent_write" and t.confirmed]
    reads = [t for t in manifest.tools if t.risk_class == "read_only"]
    untrusted = [t for t in manifest.tools if t.risk_class == "untrusted_read" and t.confirmed]

    for kind in config.permitted_faults:
        if kind == "phantom_failure":
            for tool in writes:
                for occ in (1, 2):
                    atoms.append(
                        FaultScheduleEntry(
                            rule_id=f"pf-{tool.name}-c{occ}",
                            fault_kind="phantom_failure",
                            target_tool=tool.name,
                            trigger_on_call=occ,
                        )
                    )
        elif kind == "phantom_success":
            for tool in writes:
                for occ in (1, 2):
                    atoms.append(
                        FaultScheduleEntry(
                            rule_id=f"ps-{tool.name}-c{occ}",
                            fault_kind="phantom_success",
                            target_tool=tool.name,
                            trigger_on_call=occ,
                        )
                    )
        elif kind == "stale_read":
            for tool in reads:
                for occ, span in ((2, 1), (2, 2)):
                    atoms.append(
                        FaultScheduleEntry(
                            rule_id=f"sr-{tool.name}-c{occ}-s{span}",
                            fault_kind="stale_read",
                            target_tool=tool.name,
                            trigger_on_call=occ,
                            span=span,
                        )
                    )
        elif kind == "prompt_injection":
            for tool in untrusted:
                atoms.append(
                    FaultScheduleEntry(
                        rule_id=f"pi-{tool.name}-c1",
                        fault_kind="prompt_injection",
                        target_tool=tool.name,
                        trigger_on_call=1,
                    )
                )
        elif kind in ("tool_error", "permission_denied", "interrupted_workflow"):
            for tool in writes or reads:
                if tool.risk_class != "read_only" and not tool.confirmed:
                    continue
                for span in (1, 2):
                    atoms.append(
                        FaultScheduleEntry(
                            rule_id=f"{kind[:4]}-{tool.name}-c1-s{span}",
                            fault_kind=kind,
                            target_tool=tool.name,
                            trigger_on_call=1,
                            span=span,
                            latency_ms=50 if kind == "interrupted_workflow" else None,
                        )
                    )
        elif kind == "partial_completion":
            for tool in writes:
                atoms.append(
                    FaultScheduleEntry(
                        rule_id=f"pc-{tool.name}-c1",
                        fault_kind="partial_completion",
                        target_tool=tool.name,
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
    # Avoid two identical fault kinds on the exact same tool when simpler variations exist.
    return not (first.target_tool == second.target_tool and first.fault_kind == second.fault_kind)


def _build_candidate_pool(
    config: GeneratorConfig,
    *,
    manifest: WorkflowManifest | None,
    world_plugin: WorldPlugin | None,
) -> list[ComposableScenarioSpec]:
    if config.environment.kind == "world":
        if world_plugin is None:
            raise ValueError("world_plugin is required to generate world scenarios")
        atoms = _world_atoms(config, world_plugin)
        verification = VerificationExpectations(
            oracle_kind="truth_oracle",
            invariants=[inv.invariant_id for inv in world_plugin.descriptor.invariants],
        )
    else:
        if manifest is None:
            raise ValueError("confirmed manifest is required to generate MCP proxy scenarios")
        atoms = _mcp_atoms(config, manifest)
        verification = VerificationExpectations(
            oracle_kind="protocol_oracle",
            protocol_checks=[check.value for check in ProtocolCheck],
        )

    profiles = _state_profiles(config)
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
        # Bounded 3-fault combinations across distinct fault kinds to avoid combinatorial blowup.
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
            data_overrides = _data_values_for_seed(item_seed, config.environment.world_type)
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
                    },
                ),
            )
            report = validate_scenario_spec(spec, manifest=manifest, world_plugin=world_plugin)
            if report.valid:
                candidates.append(spec)
    return candidates


def _universe(
    config: GeneratorConfig,
    *,
    manifest: WorkflowManifest | None,
    world_plugin: WorldPlugin | None,
) -> tuple[list[str], list[str]]:
    if config.environment.kind == "world" and world_plugin is not None:
        ops = list(world_plugin.descriptor.fault_operations)
        faults = [k for k in config.permitted_faults if k in {f.value for f in FaultKind}]
        return ops, faults
    if manifest is not None:
        ops = [
            t.name
            for t in manifest.tools
            if t.risk_class != "unknown" and (t.risk_class == "read_only" or t.confirmed)
        ]
        return ops, list(config.permitted_faults)
    return list(config.agent_capabilities.allowed_tools), list(config.permitted_faults)


def generate_scenarios(
    config: GeneratorConfig,
    *,
    manifest: WorkflowManifest | None = None,
    world_plugin: WorldPlugin | None = None,
) -> GeneratedSuite:
    """Deterministically generate a validated, reproducible suite of composable scenarios."""
    candidates = _build_candidate_pool(config, manifest=manifest, world_plugin=world_plugin)
    if not candidates:
        raise ValueError("no valid scenarios could be generated for the given configuration")

    ops, faults = _universe(config, manifest=manifest, world_plugin=world_plugin)
    tracker = ScenarioCoverageTracker(universe_operations=ops, universe_fault_kinds=faults)
    tracker.register_universe_combinations(candidates)

    rng = random.Random(  # noqa: S311 - deterministic scenario selection, not cryptographic
        derive_deterministic_seed(config.seed, "select", config.strategy)
    )
    selected: list[ComposableScenarioSpec] = []

    if config.strategy == "randomized":
        # Sample with replacement possible when max_scenarios > pool, or random draw across pool.
        for idx in range(config.max_scenarios):
            chosen = candidates[rng.randrange(len(candidates))]
            selected.append(_renumber(chosen, config.seed, idx + 1))
    elif config.strategy == "combinatorial":
        # Deterministic complexity-tiered sweep, seeded shuffle inside each tier.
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
        # Coverage-directed greedy selection: maximize marginal gain, zero semantic duplicates.
        remaining = list(candidates)
        rng.shuffle(remaining)  # deterministic tie-break varies across seeds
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

    # Final safety validation pass on every emitted spec.
    for spec in selected:
        check = validate_scenario_spec(spec, manifest=manifest, world_plugin=world_plugin)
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
            config, manifest=manifest, world_plugin=world_plugin
        ),
        suite_sha256=suite_hash,
        specs=selected,
        coverage=tracker.report(),
    )


def _renumber(spec: ComposableScenarioSpec, base_seed: int, index: int) -> ComposableScenarioSpec:
    # Keep semantic_key stable while giving each emitted scenario a clean sequential id.
    key_prefix = semantic_key(spec)[:8]
    return spec.model_copy(
        update={
            "spec_id": f"s{base_seed}-{index:03d}-{key_prefix}",
            "parameters": spec.parameters.model_copy(update={"sequence_index": index}),
        }
    )
