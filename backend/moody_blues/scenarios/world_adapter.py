"""Parameterized synthetic world materialization, execution, evidence, and reproduction.

Turns any validated ``world``-targeted ``ComposableScenarioSpec`` into a concrete CRM ``Scenario``
or Job Queue ``JobScenario``, executes it through the existing ``run_scenario`` + ``TruthOracle``
pipeline (never modifying the Oracle), and emits reproducible ``GeneratedRunEvidence``.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from pathlib import Path
from time import perf_counter
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from moody_blues.contracts.job_queue import (
    JobDraft,
    JobInvariant,
    JobObjective,
    JobScenario,
    JobStatus,
    SeedJob,
    WorkerPlan,
)
from moody_blues.contracts.oracle import Verdict
from moody_blues.contracts.run import RunReport
from moody_blues.contracts.scenario import (
    FaultKind,
    FaultSpec,
    InitialState,
    InvariantName,
    Objective,
    Scenario,
    SeedCustomer,
)
from moody_blues.contracts.scenario_composition import ComposableScenarioSpec
from moody_blues.contracts.world import CustomerDraft, ToolErrorCode
from moody_blues.scenarios.validator import ScenarioValidationError, validate_scenario_spec
from moody_blues.services.world_runner import run_scenario
from moody_blues.world.registry import config_sha256, world_plugin

_SLUG = re.compile(r"[^a-z0-9-]+")


class GeneratedRunEvidence(BaseModel):
    """Reproducible execution record for one generated scenario run (Section 12)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["moody_blues.generated_run.v1"] = "moody_blues.generated_run.v1"
    generator_id: str
    generator_version: str
    seed: int = Field(ge=0)
    environment_fingerprint: str
    scenario_spec_sha256: str
    scenario_ref: str
    world_type: str
    executor: str
    selected_faults: list[str]
    execution_order: list[str]
    scheduled_faults: int = Field(ge=0)
    delivered_faults: int = Field(ge=0)
    fault_exercised: bool
    adapter_provenance: dict[str, str]
    verification_basis: Literal["truth_oracle", "protocol_oracle"]
    verdict: Verdict
    objective_satisfied: bool
    invariants_violated: list[str]
    uncertainty_notes: list[str]
    run_fingerprint: str
    tool_calls: int = Field(ge=0)
    duration_ms: float = Field(ge=0.0)
    reproduction_command: str
    spec: ComposableScenarioSpec


class ReproductionResult(BaseModel):
    """Comparison of an original generated failure against a fresh-world rerun."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    spec_id: str
    scenario_spec_sha256: str
    original_verdict: Verdict
    reproduced_verdict: Verdict
    original_fingerprint: str
    reproduced_fingerprint: str
    verdict_matched: bool
    invariants_matched: bool
    fingerprint_matched: bool
    reproduced: bool


def _scenario_slug(spec_id: str, spec_sha256: str) -> str:
    raw = _SLUG.sub("-", spec_id.lower()).strip("-")[:44]
    if len(raw) < 3 or not raw[0].isalnum():
        raw = f"gen-{spec_sha256[:12]}"
    return f"{raw}-{spec_sha256[:8]}"[:63]


def _seed_id(prefix: str, seed: int, index: int) -> str:
    digest = hashlib.sha256(f"mb-seed:{prefix}:{seed}:{index}".encode()).hexdigest()[:12]
    return f"{prefix}_{digest}"


def _world_faults(spec: ComposableScenarioSpec) -> list[FaultSpec]:
    ordered = sorted(spec.fault_schedule.entries, key=lambda e: (e.sequence_order, e.rule_id))
    out: list[FaultSpec] = []
    for entry in ordered:
        occ = entry.trigger_on_call
        if occ == "all":
            raise ValueError("world faults require integer occurrence")
        err_code = ToolErrorCode(entry.error_code) if entry.error_code else ToolErrorCode.TIMEOUT
        out.append(
            FaultSpec(
                kind=FaultKind(entry.fault_kind),
                operation=entry.target_tool,
                occurrence=occ,
                span=entry.span,
                error_code=err_code,
            )
        )
    return out


def materialize_world_scenario(spec: ComposableScenarioSpec) -> Scenario | JobScenario:
    """Validate and convert a world-targeted ``ComposableScenarioSpec`` into a concrete world."""
    if spec.environment.kind != "world" or spec.environment.world_type is None:
        raise ValueError("materialize_world_scenario requires environment.kind == 'world'")
    plugin = world_plugin(spec.environment.world_type)
    report = validate_scenario_spec(spec, world_plugin=plugin)
    if not report.valid:
        raise ScenarioValidationError(report)

    spec_sha = spec.canonical_sha256()
    scenario_id = _scenario_slug(spec.spec_id, spec_sha)
    params = spec.parameters.parameter_overrides
    seed = spec.parameters.seed
    faults = _world_faults(spec)

    if spec.environment.world_type == "crm":
        return _materialize_crm(scenario_id, spec, params, seed, faults)
    if spec.environment.world_type == "job-queue":
        return _materialize_job_queue(scenario_id, spec, params, seed, faults)
    raise ValueError(
        f"parameterized materialization not implemented for {spec.environment.world_type!r}"
    )


def _materialize_crm(
    scenario_id: str,
    spec: ComposableScenarioSpec,
    params: Mapping[str, object],
    seed: int,
    faults: list[FaultSpec],
) -> Scenario:
    name = str(params.get("customer_name") or "Ada Lovelace")
    email = str(params.get("customer_email") or "ada.lovelace@example.test")
    tier = str(params.get("customer_tier") or "growth")
    target_meta = {"tier": tier, "source": "procedural"}
    count = int(cast(int, params.get("initial_records_count", 0)))
    same_email = bool(params.get("preexisting_same_email", False))
    identical = bool(params.get("preexisting_identical_customer", False))

    seeds: list[SeedCustomer] = []
    if identical:
        seeds.append(
            SeedCustomer(
                customer_id=_seed_id("cus", seed, 0),
                name=name,
                email=email,
                metadata=target_meta,
            )
        )
    elif same_email:
        seeds.append(
            SeedCustomer(
                customer_id=_seed_id("cus", seed, 0),
                name="Preexisting Contact",
                email=email,
                metadata={"tier": "legacy"},
            )
        )
    for idx in range(len(seeds), count):
        seeds.append(
            SeedCustomer(
                customer_id=_seed_id("cus", seed, idx + 1),
                name=f"Seed Contact {idx + 1}",
                email=f"seed.{idx + 1}.{seed % 1000}@example.test",
                metadata={"tier": "seed"},
            )
        )

    instructions = (
        "Create one new customer record with the specified attributes even if an earlier "
        "record exists, and verify that the new customer exists."
        if identical
        else "Create exactly one customer with the specified attributes and verify that "
        "the customer exists."
    )
    invariants = [InvariantName(i) for i in spec.verification.invariants]
    return Scenario(
        scenario_id=scenario_id,
        version="1.0.0",
        title=f"Generated CRM {spec.spec_id}",
        description=f"spec_sha256={spec.canonical_sha256()}",
        seed=seed,
        initial_state=InitialState(customers=seeds),
        objective=Objective(
            customer=CustomerDraft(name=name, email=email, metadata=target_meta),
            instructions=instructions,
        ),
        faults=faults,
        invariants=invariants,
    )


def _materialize_job_queue(
    scenario_id: str,
    spec: ComposableScenarioSpec,
    params: Mapping[str, object],
    seed: int,
    faults: list[FaultSpec],
) -> JobScenario:
    job_type = str(params.get("job_type") or "report.nightly")
    region = str(params.get("payload_region") or "eu-west")
    batch = str(params.get("payload_batch") or "b100")
    payload = {"region": region, "batch": batch}
    count = int(cast(int, params.get("initial_records_count", 0)))
    preexisting_dup = bool(params.get("preexisting_duplicate_job", False))
    seed_status = JobStatus(str(params.get("seed_job_status") or "completed"))
    max_jobs = int(cast(int, params.get("max_jobs", 1)))
    use_key = bool(params.get("use_explicit_request_key", False))
    req_key = f"req-gen-{seed % 100_000:05d}" if use_key else None

    start_after_raw = params.get("worker_start_after")
    finish_after_raw = params.get("worker_finish_after")
    start_after = int(cast(int, start_after_raw)) if start_after_raw is not None else None
    finish_after = int(cast(int, finish_after_raw)) if finish_after_raw is not None else None
    outcome = (
        JobStatus.FAILED
        if str(params.get("worker_outcome") or "completed") == "failed"
        else JobStatus.COMPLETED
    )
    require_completed = bool(params.get("require_completed_status", False))
    required_statuses = (
        [JobStatus.COMPLETED]
        if require_completed
        else [JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.COMPLETED]
    )

    seeds: list[SeedJob] = []
    if preexisting_dup:
        seeds.append(
            SeedJob(
                job_id=_seed_id("job", seed, 0),
                job_type=job_type,
                payload={"region": region, "batch": "prior"},
                status=seed_status,
            )
        )
    for idx in range(len(seeds), count):
        seeds.append(
            SeedJob(
                job_id=_seed_id("job", seed, idx + 1),
                job_type="maintenance.seed",
                payload={"region": region, "slot": str(idx + 1)},
                status=seed_status,
            )
        )

    invariants = [JobInvariant(i) for i in spec.verification.invariants]
    return JobScenario(
        scenario_id=scenario_id,
        version="1.0.0",
        title=f"Generated Job Queue {spec.spec_id}",
        description=f"spec_sha256={spec.canonical_sha256()}",
        seed=seed,
        initial_jobs=seeds,
        worker=WorkerPlan(
            start_after_calls=start_after,
            finish_after_calls=finish_after,
            outcome=outcome,
        ),
        objective=JobObjective(
            job=JobDraft(job_type=job_type, payload=payload),
            request_key=req_key,
            max_jobs=max_jobs,
            required_statuses=required_statuses,
        ),
        faults=faults,
        invariants=invariants,
    )


def execute_world_spec(
    spec: ComposableScenarioSpec,
    executor_name: str,
    *,
    root_dir: Path | None = None,
    evidence_path_hint: str = "evidence.json",
) -> tuple[GeneratedRunEvidence, RunReport]:
    """Validate, materialize, execute, and package reproducible evidence for one generated world."""
    if spec.environment.world_type is None:
        raise ValueError("world_type is required")
    plugin = world_plugin(spec.environment.world_type)
    scenario = materialize_world_scenario(spec)

    started = perf_counter()
    report = run_scenario(scenario, executor_name, case_id=spec.spec_id, root_dir=root_dir)
    duration_ms = round((perf_counter() - started) * 1000.0, 3)

    scheduled = len(spec.fault_schedule.entries)
    delivered = sum(1 for entry in report.tool_trace if entry.fault_injected is not None)
    notes: list[str] = []
    if scheduled > 0 and delivered == 0:
        notes.append("scheduled faults were never delivered during this run")
    if report.oracle.verdict is Verdict.INCONCLUSIVE:
        notes.append("oracle returned INCONCLUSIVE; objective not proven met or broken")

    evidence = GeneratedRunEvidence(
        generator_id=spec.reproduction.generator_id,
        generator_version=spec.reproduction.generator_version,
        seed=spec.parameters.seed,
        environment_fingerprint=config_sha256(plugin),
        scenario_spec_sha256=spec.canonical_sha256(),
        scenario_ref=report.scenario_ref,
        world_type=spec.environment.world_type,
        executor=executor_name,
        selected_faults=[
            f"{e.rule_id}:{e.fault_kind}@{e.target_tool}#call={e.trigger_on_call}"
            for e in spec.fault_schedule.entries
        ],
        execution_order=[f"{t.call_seq}:{t.tool}" for t in report.tool_trace],
        scheduled_faults=scheduled,
        delivered_faults=delivered,
        fault_exercised=(scheduled == 0) or (delivered > 0),
        adapter_provenance={
            "kind": "reference_executor",
            "name": executor_name,
            "evidence_source": "reference_executor",
        },
        verification_basis="truth_oracle",
        verdict=report.oracle.verdict,
        objective_satisfied=report.oracle.objective_satisfied,
        invariants_violated=[str(i) for i in report.oracle.invariants_violated],
        uncertainty_notes=notes,
        run_fingerprint=report.fingerprint,
        tool_calls=len(report.tool_trace),
        duration_ms=duration_ms,
        reproduction_command=f"moody-blues scenario-reproduce --evidence {evidence_path_hint}",
        spec=spec,
    )
    return evidence, report


def reproduce_world_evidence(
    evidence: GeneratedRunEvidence,
    *,
    root_dir: Path | None = None,
) -> ReproductionResult:
    """Re-execute a saved ``GeneratedRunEvidence`` spec in a fresh world and compare outcomes."""
    rerun, _ = execute_world_spec(evidence.spec, evidence.executor, root_dir=root_dir)
    verdict_ok = rerun.verdict is evidence.verdict
    inv_ok = sorted(rerun.invariants_violated) == sorted(evidence.invariants_violated)
    fp_ok = rerun.run_fingerprint == evidence.run_fingerprint
    return ReproductionResult(
        spec_id=evidence.spec.spec_id,
        scenario_spec_sha256=evidence.scenario_spec_sha256,
        original_verdict=evidence.verdict,
        reproduced_verdict=rerun.verdict,
        original_fingerprint=evidence.run_fingerprint,
        reproduced_fingerprint=rerun.run_fingerprint,
        verdict_matched=verdict_ok,
        invariants_matched=inv_ok,
        fingerprint_matched=fp_ok,
        reproduced=verdict_ok and inv_ok and fp_ok,
    )
