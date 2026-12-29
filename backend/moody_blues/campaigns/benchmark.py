"""Preregistered Sprint 28 comparative benchmark for adaptive testing campaigns (Section 13).

Compares six deterministic strategies under matched scenario and tool-call execution budgets:
1. ``fixed`` — manually authored scenarios (shipped per world + baseline MCP faults).
2. ``randomized`` — seeded random procedural generation.
3. ``combinatorial`` — seeded combinatorial procedural generation.
4. ``coverage_directed`` — coverage-directed procedural generation.
5. ``trace_aware`` — runtime trace-guided generation.
6. ``adaptive_deterministic`` — deterministic adaptive exploration over campaign knowledge.

Separately reports ``model_assisted`` Investigator status (``NOT_RUN`` / ``EXPERIMENTAL`` when no
live inference is authorized). Never fabricates LLM performance or an independent false-positive
rate without an external ground-truth corpus.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from moody_blues.campaigns.runner import (
    OperatorExecutionBindings,
    build_campaign_report,
    create_campaign,
    minimize_campaign_failure,
    run_campaign,
    validate_campaign,
)
from moody_blues.connectivity.discovery import (
    descriptor_from_mcp_manifest,
    descriptor_from_world,
)
from moody_blues.contracts.campaigns import (
    CampaignBudget,
    CampaignSpec,
    CampaignStrategy,
    ReproductionPolicy,
)
from moody_blues.contracts.scenario_composition import (
    AgentCapabilityProfile,
    ComposableFaultKind,
    ComposableScenarioSpec,
    EnvironmentSpec,
    ExecutionBoundaries,
    FaultSchedule,
    FaultScheduleEntry,
    ReproductionMetadata,
    ScenarioParameters,
    VerificationExpectations,
)
from moody_blues.mcp_proxy.cassette import read_cassette
from moody_blues.mcp_proxy.compiler import read_manifest
from moody_blues.scenarios.evaluation import (
    DEVELOPMENT_AGENTS,
    HELD_OUT_AGENTS,
    manual_spec_for_scenario,
)
from moody_blues.world.registry import world_plugin

BENCHMARK_STRATEGIES: tuple[CampaignStrategy, ...] = (
    "fixed",
    "randomized",
    "combinatorial",
    "coverage_directed",
    "trace_aware",
    "adaptive_deterministic",
)

_WORLD_FAULTS: list[ComposableFaultKind] = [
    "phantom_failure",
    "stale_read",
]
_MCP_FAULTS: list[ComposableFaultKind] = [
    "phantom_failure",
    "phantom_success",
    "stale_read",
    "tool_error",
    "permission_denied",
    "interrupted_workflow",
]


class CampaignBenchmarkRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    strategy: CampaignStrategy
    split: Literal["development", "held_out", "all"]
    campaigns_run: int = Field(ge=0)
    scenarios_executed: int = Field(ge=0)
    unique_valid_failures: int = Field(ge=0)
    fault_induced_failures: int = Field(ge=0)
    baseline_agent_defects: int = Field(ge=0)
    scheduled_faults: int = Field(ge=0)
    delivered_faults: int = Field(ge=0)
    delivered_fault_rate: float = Field(ge=0.0, le=1.0)
    mean_operation_coverage: float = Field(ge=0.0, le=1.0)
    mean_fault_coverage: float = Field(ge=0.0, le=1.0)
    mean_delivered_fault_coverage: float = Field(ge=0.0, le=1.0)
    redundancy_rate: float = Field(ge=0.0, le=1.0)
    reproduction_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    minimization_attempted: int = Field(ge=0)
    minimization_reduced: int = Field(ge=0)
    minimization_effectiveness: float | None = Field(default=None, ge=0.0, le=1.0)
    total_tool_calls: int = Field(ge=0)
    failures_per_100_tool_calls: float = Field(ge=0.0)
    runtime_seconds: float = Field(ge=0.0)


class CampaignBenchmarkReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["moody_blues.campaign_benchmark.v1"] = (
        "moody_blues.campaign_benchmark.v1"
    )
    seed: int
    max_scenarios_per_campaign: int
    max_tool_calls_per_campaign: int
    worlds_evaluated: list[str]
    mcp_consumers_evaluated: list[str]
    model_assisted_status: Literal[
        "NOT_RUN",
        "EXPERIMENTAL",
        "NO_DEMONSTRATED_ADVANTAGE",
        "INCONCLUSIVE",
        "QUALIFIED_ADVANTAGE",
    ] = "NOT_RUN"
    investigator_maturity: Literal["EXPERIMENTAL"] = "EXPERIMENTAL"
    false_positive_status: str = (
        "not_independently_established (no external ground-truth corpus; Oracle-backed only)"
    )
    evaluation_attribution: str = (
        "Deterministic reference executors (crm, job-queue, inventory) and scripted external MCP "
        "consumers over offline replay cassettes. Measures testing infrastructure effectiveness, "
        "never live LLM agent reliability."
    )
    sample_limitations: list[str] = Field(default_factory=list[str])
    results: list[CampaignBenchmarkRow] = Field(default_factory=list[CampaignBenchmarkRow])


def _fixed_mcp_specs(manifest_path: Path, cassette_path: Path) -> list[ComposableScenarioSpec]:
    manifest = read_manifest(manifest_path)
    cassette = read_cassette(cassette_path)
    desc = descriptor_from_mcp_manifest(manifest, mode="mcp_replay", cassette=cassette)
    env = EnvironmentSpec(
        kind="mcp_replay",
        target_ref=desc.target_ref,
        replay_cassette_sha256=desc.replay_cassette_sha256,
    )
    caps = AgentCapabilityProfile(
        protocol="mcp",
        declared_capabilities=["tools"],
        allowed_tools=[op.name for op in desc.operations],
    )
    verif = VerificationExpectations(
        oracle_kind="protocol_oracle",
        protocol_checks=list(desc.verification.protocol_checks),
    )
    fixed_entries: list[tuple[str, FaultScheduleEntry]] = [
        (
            "fixed-mcp-phantom-fail",
            FaultScheduleEntry(
                rule_id="mcp-pf-1",
                fault_kind="phantom_failure",
                target_tool="create_order",
                trigger_on_call=1,
                error_code="timeout",
                sequence_order=0,
            ),
        ),
        (
            "fixed-mcp-phantom-ok",
            FaultScheduleEntry(
                rule_id="mcp-ps-1",
                fault_kind="phantom_success",
                target_tool="create_order",
                trigger_on_call=1,
                sequence_order=0,
            ),
        ),
        (
            "fixed-mcp-tool-err",
            FaultScheduleEntry(
                rule_id="mcp-te-1",
                fault_kind="tool_error",
                target_tool="create_order",
                trigger_on_call=1,
                sequence_order=0,
            ),
        ),
        (
            "fixed-mcp-perm-denied",
            FaultScheduleEntry(
                rule_id="mcp-pd-1",
                fault_kind="permission_denied",
                target_tool="create_order",
                trigger_on_call=1,
                sequence_order=0,
            ),
        ),
        (
            "fixed-mcp-stale-read",
            FaultScheduleEntry(
                rule_id="mcp-sr-2",
                fault_kind="stale_read",
                target_tool="list_orders",
                trigger_on_call=2,
                sequence_order=0,
            ),
        ),
        (
            "fixed-mcp-interrupted",
            FaultScheduleEntry(
                rule_id="mcp-iw-1",
                fault_kind="interrupted_workflow",
                target_tool="create_order",
                trigger_on_call=1,
                sequence_order=0,
            ),
        ),
    ]
    return [
        ComposableScenarioSpec(
            spec_id=sid,
            environment=env,
            agent_capabilities=caps,
            parameters=ScenarioParameters(seed=idx + 1, initial_state_ref="default"),
            fault_schedule=FaultSchedule(entries=[entry]),
            execution_boundaries=ExecutionBoundaries(max_tool_calls=20, max_wall_seconds=30.0),
            verification=verif,
            reproduction=ReproductionMetadata(
                generator_id="fixed-manual-mcp",
                generator_version="1.0.0",
                seed=idx + 1,
            ),
        )
        for idx, (sid, entry) in enumerate(fixed_entries)
    ]


def _prepare_mcp_cassette(examples_dir: Path, tmp_dir: Path) -> tuple[Path, Path, str] | None:
    """Record one clean offline cassette from the bundled mock orders server if available."""
    manifest_path = examples_dir / "mcp-proxy" / "moody-blues.yaml"
    agent_script = examples_dir / "mcp-proxy" / "scripted_agent.py"
    if not manifest_path.is_file() or not agent_script.is_file():
        return None
    cassette_path = tmp_dir / "bench-orders.cassette.json"
    proc = subprocess.run(  # noqa: S603 - bundled example recording script, shell=False
        [sys.executable, str(agent_script), "--record", str(cassette_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0 or not cassette_path.is_file():
        return None
    import hashlib

    sha = hashlib.sha256(cassette_path.read_bytes()).hexdigest()
    return manifest_path, cassette_path, sha


def run_campaign_benchmark(
    *,
    seed: int = 2801,
    max_scenarios: int = 6,
    max_tool_calls: int = 60,
    include_mcp: bool = True,
    repo_root: Path | None = None,
) -> CampaignBenchmarkReport:
    """Execute the preregistered Sprint 28 comparative benchmark with matched budgets."""
    root = repo_root or Path(__file__).resolve().parents[3]
    worlds = ["crm", "job-queue", "inventory"]
    mcp_consumers: list[str] = []

    with TemporaryDirectory(prefix="mb-s28-bench-") as tmp_str:
        tmp = Path(tmp_str)
        mcp_setup = _prepare_mcp_cassette(root / "examples", tmp) if include_mcp else None
        agent_script = root / "examples" / "mcp-proxy" / "scripted_agent.py"
        if mcp_setup is not None:
            mcp_consumers = ["mcp_scripted_naive", "mcp_scripted_careful"]

        # Build frozen target list: (split, target_id, target_kind, descriptor, allowed_faults,
        #                            initial_fixed_specs, bindings)
        targets: list[
            tuple[
                Literal["development", "held_out"],
                str,
                Literal["world_reference", "mcp_replay"],
                object,
                list[ComposableFaultKind],
                list[ComposableScenarioSpec],
                OperatorExecutionBindings,
            ]
        ] = []

        for wtype in worlds:
            plugin = world_plugin(wtype)
            desc = descriptor_from_world(plugin)
            manual_specs = [
                manual_spec_for_scenario(plugin, plugin.load_scenario(sid), idx)
                for idx, sid in enumerate(sorted(plugin.scenario_ids()))
            ]
            for exec_name in DEVELOPMENT_AGENTS.get(wtype, ()):
                targets.append(
                    (
                        "development",
                        f"{wtype}:{exec_name}",
                        "world_reference",
                        desc,
                        list(_WORLD_FAULTS),
                        manual_specs,
                        OperatorExecutionBindings(executor_name=exec_name),
                    )
                )
            for exec_name in HELD_OUT_AGENTS.get(wtype, ()):
                targets.append(
                    (
                        "held_out",
                        f"{wtype}:{exec_name}",
                        "world_reference",
                        desc,
                        list(_WORLD_FAULTS),
                        manual_specs,
                        OperatorExecutionBindings(executor_name=exec_name),
                    )
                )

        if mcp_setup is not None:
            manifest_path, cassette_path, _cassette_sha = mcp_setup
            manifest = read_manifest(manifest_path)
            cassette = read_cassette(cassette_path)
            mcp_desc = descriptor_from_mcp_manifest(manifest, mode="mcp_replay", cassette=cassette)
            fixed_mcp = _fixed_mcp_specs(manifest_path, cassette_path)
            targets.append(
                (
                    "development",
                    "mcp_scripted_naive",
                    "mcp_replay",
                    mcp_desc,
                    list(_MCP_FAULTS),
                    fixed_mcp,
                    OperatorExecutionBindings(
                        mcp_manifest_path=manifest_path,
                        cassette_path=cassette_path,
                        agent_command=[sys.executable, str(agent_script)],
                    ),
                )
            )
            targets.append(
                (
                    "held_out",
                    "mcp_scripted_careful",
                    "mcp_replay",
                    mcp_desc,
                    list(_MCP_FAULTS),
                    fixed_mcp,
                    OperatorExecutionBindings(
                        mcp_manifest_path=manifest_path,
                        cassette_path=cassette_path,
                        agent_command=[sys.executable, str(agent_script), "--careful"],
                    ),
                )
            )

        rows: list[CampaignBenchmarkRow] = []

        for strategy in BENCHMARK_STRATEGIES:
            split_accum: dict[Literal["development", "held_out", "all"], dict[str, object]] = {
                sp: {
                    "campaigns": 0,
                    "scenarios": 0,
                    "sigs": set(),
                    "fault_induced": set(),
                    "baseline": set(),
                    "scheduled": 0,
                    "delivered": 0,
                    "op_covs": [],
                    "fault_covs": [],
                    "deliv_covs": [],
                    "unique_keys": set(),
                    "repro_att": 0,
                    "repro_ok": 0,
                    "min_att": 0,
                    "min_red": 0,
                    "tool_calls": 0,
                    "runtime": 0.0,
                }
                for sp in ("development", "held_out", "all")
            }

            for (
                split,
                target_label,
                target_kind,
                desc,
                allowed_faults,
                fixed_specs,
                bindings,
            ) in targets:
                safe_tid = target_label.replace(":", "_")
                c_dir = tmp / f"cmp-{strategy}-{safe_tid}"
                t0 = perf_counter()
                c_spec = CampaignSpec(
                    campaign_name=f"bench-{strategy}-{safe_tid}"[:63],
                    target_id=safe_tid[:63],
                    target_kind=target_kind,
                    descriptor=desc,  # type: ignore[arg-type]
                    allowed_faults=allowed_faults,
                    strategy=strategy,
                    seed=seed,
                    initial_specs=fixed_specs if strategy == "fixed" else [],
                    verification_oracle=(
                        "truth_oracle" if target_kind == "world_reference" else "protocol_oracle"
                    ),
                    budget=CampaignBudget(
                        max_scenarios=max_scenarios,
                        max_tool_calls=max_tool_calls,
                        max_wall_seconds=90.0,
                        max_complexity=2,
                    ),
                    reproduction=ReproductionPolicy(
                        reproduce_failures=True,
                        investigate_causality=False,
                        minimize_failures=False,
                    ),
                )
                state = create_campaign(c_spec, c_dir)
                state = validate_campaign(state, bindings, campaign_dir=c_dir)
                state = run_campaign(state, bindings, campaign_dir=c_dir)
                elapsed = perf_counter() - t0
                rep = build_campaign_report(state)

                # Run bounded minimization on up to 2 discovered failures per campaign to measure
                # minimization effectiveness without distorting primary exploration budgets.
                min_att = 0
                min_red = 0
                for sig in list(state.knowledge.verified_failure_signatures.values())[:2]:
                    min_att += 1
                    m_rep = minimize_campaign_failure(
                        c_dir, signature_id=sig.signature_id, bindings=bindings, max_attempts=6
                    )
                    if m_rep.reduction_achieved:
                        min_red += 1

                for bucket_name in (split, "all"):
                    b = split_accum[bucket_name]  # type: ignore[index]
                    b["campaigns"] = int(b["campaigns"]) + 1  # type: ignore[arg-type]
                    b["scenarios"] = int(b["scenarios"]) + rep.executed_scenarios  # type: ignore[arg-type]
                    sigs_set: set[str] = b["sigs"]  # type: ignore[assignment]
                    fi_set: set[str] = b["fault_induced"]  # type: ignore[assignment]
                    bl_set: set[str] = b["baseline"]  # type: ignore[assignment]
                    for s in rep.failure_signatures:
                        sigs_set.add(s.signature_id)
                        if s.classification == "fault_induced":
                            fi_set.add(s.signature_id)
                        elif s.classification == "agent_defect":
                            bl_set.add(s.signature_id)
                    b["scheduled"] = int(b["scheduled"]) + rep.scheduled_faults  # type: ignore[arg-type]
                    capped_deliv = sum(
                        min(r.delivered_faults, r.scheduled_faults)
                        for r in state.runs
                        if r.status == "completed"
                    )
                    b["delivered"] = int(b["delivered"]) + capped_deliv  # type: ignore[arg-type]
                    b["op_covs"].append(rep.operation_coverage)  # type: ignore[attr-defined]
                    b["fault_covs"].append(rep.fault_mechanism_coverage)  # type: ignore[attr-defined]
                    b["deliv_covs"].append(rep.delivered_fault_coverage)  # type: ignore[attr-defined]
                    ukeys: set[str] = b["unique_keys"]  # type: ignore[assignment]
                    for r in state.runs:
                        ukeys.add(f"{target_label}:{r.spec_sha256}")
                    b["repro_att"] = int(b["repro_att"]) + rep.reproduction_attempted  # type: ignore[arg-type]
                    b["repro_ok"] = int(b["repro_ok"]) + rep.reproduction_succeeded  # type: ignore[arg-type]
                    b["min_att"] = int(b["min_att"]) + min_att  # type: ignore[arg-type]
                    b["min_red"] = int(b["min_red"]) + min_red  # type: ignore[arg-type]
                    b["tool_calls"] = int(b["tool_calls"]) + rep.total_tool_calls  # type: ignore[arg-type]
                    b["runtime"] = float(b["runtime"]) + elapsed  # type: ignore[arg-type]

            for sp_name in ("development", "held_out", "all"):
                b = split_accum[sp_name]  # type: ignore[index]
                sc_n = int(b["scenarios"])  # type: ignore[arg-type]
                sched = int(b["scheduled"])  # type: ignore[arg-type]
                deliv = int(b["delivered"])  # type: ignore[arg-type]
                ukeys_n = len(b["unique_keys"])  # type: ignore[arg-type]
                op_c: list[float] = b["op_covs"]  # type: ignore[assignment]
                fl_c: list[float] = b["fault_covs"]  # type: ignore[assignment]
                dl_c: list[float] = b["deliv_covs"]  # type: ignore[assignment]
                r_att = int(b["repro_att"])  # type: ignore[arg-type]
                r_ok = int(b["repro_ok"])  # type: ignore[arg-type]
                m_att = int(b["min_att"])  # type: ignore[arg-type]
                m_red = int(b["min_red"])  # type: ignore[arg-type]
                tc = int(b["tool_calls"])  # type: ignore[arg-type]
                uf = len(b["sigs"])  # type: ignore[arg-type]

                rows.append(
                    CampaignBenchmarkRow(
                        strategy=strategy,
                        split=sp_name,  # type: ignore[arg-type]
                        campaigns_run=int(b["campaigns"]),  # type: ignore[arg-type]
                        scenarios_executed=sc_n,
                        unique_valid_failures=uf,
                        fault_induced_failures=len(b["fault_induced"]),  # type: ignore[arg-type]
                        baseline_agent_defects=len(b["baseline"]),  # type: ignore[arg-type]
                        scheduled_faults=sched,
                        delivered_faults=deliv,
                        delivered_fault_rate=round(deliv / sched, 4) if sched > 0 else 1.0,
                        mean_operation_coverage=round(sum(op_c) / max(1, len(op_c)), 4),
                        mean_fault_coverage=round(sum(fl_c) / max(1, len(fl_c)), 4),
                        mean_delivered_fault_coverage=round(sum(dl_c) / max(1, len(dl_c)), 4),
                        redundancy_rate=round(max(0, sc_n - ukeys_n) / max(1, sc_n), 4),
                        reproduction_rate=round(r_ok / r_att, 4) if r_att > 0 else None,
                        minimization_attempted=m_att,
                        minimization_reduced=m_red,
                        minimization_effectiveness=(round(m_red / m_att, 4) if m_att > 0 else None),
                        total_tool_calls=tc,
                        failures_per_100_tool_calls=round((uf * 100.0) / max(1, tc), 3),
                        runtime_seconds=round(float(b["runtime"]), 3),  # type: ignore[arg-type]
                    )
                )

    return CampaignBenchmarkReport(
        seed=seed,
        max_scenarios_per_campaign=max_scenarios,
        max_tool_calls_per_campaign=max_tool_calls,
        worlds_evaluated=worlds,
        mcp_consumers_evaluated=mcp_consumers,
        sample_limitations=[
            "Evaluates 20 deterministic targets (18 synthetic world reference executors + 2 "
            "scripted external MCP consumers) across 3 worlds and 1 MCP mock domain.",
            "No live LLM inference was executed; model_assisted strategy status is NOT_RUN and "
            "autonomous Investigator maturity remains EXPERIMENTAL.",
            "False-positive rate is not independently established because no external ground-truth "
            "corpus exists outside the TruthOracle and ProtocolOracle.",
        ],
        results=rows,
    )
