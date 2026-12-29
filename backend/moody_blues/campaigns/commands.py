"""CLI commands for adaptive testing campaigns (Sprint 28).

Commands:
  campaign-init       Create a declarative campaign directory from an environment descriptor.
  campaign-run        Run a campaign with explicit operator bindings and hard budgets.
  campaign-status     Inspect checkpointed campaign status, progress, and failure signatures.
  campaign-resume     Safely resume a paused or interrupted campaign from its last checkpoint.
  campaign-report     Print a transparent campaign report and optionally export portable evidence.
  campaign-minimize   Minimize one reproducible failure signature without altering the Oracle.
  campaign-bench      Run the preregistered Sprint 28 comparative strategy benchmark.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path
from typing import Any, cast

from moody_blues.campaigns.benchmark import run_campaign_benchmark
from moody_blues.campaigns.runner import (
    CampaignConfigurationError,
    OperatorExecutionBindings,
    build_campaign_report,
    create_campaign,
    export_campaign_evidence,
    load_campaign_state,
    minimize_campaign_failure,
    resume_campaign,
    run_campaign,
    validate_campaign,
)
from moody_blues.config import Settings
from moody_blues.connectivity.discovery import descriptor_from_world
from moody_blues.contracts.campaigns import (
    CampaignBudget,
    CampaignSpec,
    CampaignStrategy,
    CampaignTargetKind,
    ReproductionPolicy,
)
from moody_blues.contracts.connectivity import EnvironmentCapabilityDescriptor
from moody_blues.contracts.scenario_composition import ComposableFaultKind
from moody_blues.sandbox.docker_runner import DockerSandboxRunner
from moody_blues.sandbox.session import SessionRunner
from moody_blues.world.registry import world_plugin, world_types

COMMANDS = frozenset(
    {
        "campaign-init",
        "campaign-run",
        "campaign-status",
        "campaign-resume",
        "campaign-report",
        "campaign-minimize",
        "campaign-bench",
    }
)

_DEFAULT_WORLD_FAULTS: tuple[ComposableFaultKind, ...] = (
    "phantom_failure",
    "stale_read",
)
_DEFAULT_MCP_FAULTS: tuple[ComposableFaultKind, ...] = (
    "phantom_failure",
    "phantom_success",
    "stale_read",
    "tool_error",
    "permission_denied",
    "prompt_injection",
)


def _add_binding_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--executor", help="Trusted reference executor name for world_reference")
    parser.add_argument(
        "--agent",
        type=Path,
        help="Operator-supplied external mb-agent/1 manifest (.toml) for Docker sandbox execution",
    )
    parser.add_argument("--manifest", type=Path, help="Operator-supplied confirmed MCP manifest")
    parser.add_argument(
        "--cassette", type=Path, help="Operator-supplied offline MCP replay cassette"
    )
    parser.add_argument(
        "--target", help="Authorized live MCP target (only for mcp_live_authorized)"
    )
    parser.add_argument("--agent-cmd", help="Operator-supplied external MCP consumer command line")
    parser.add_argument(
        "--allow-env",
        action="append",
        default=[],
        help="Explicitly allowlisted host env var name to forward to external MCP consumer",
    )


def add_parsers(sub: argparse._SubParsersAction[Any]) -> None:  # pyright: ignore[reportPrivateUsage]
    ci = sub.add_parser("campaign-init", help="Create a declarative adaptive testing campaign")
    src = ci.add_mutually_exclusive_group(required=True)
    src.add_argument("--descriptor", type=Path, help="EnvironmentCapabilityDescriptor JSON file")
    src.add_argument("--world", choices=list(world_types()), help="Synthetic world shortcut")
    ci.add_argument("--dir", type=Path, required=True, help="Campaign state & evidence directory")
    ci.add_argument("--name", required=True, help="Campaign label (e.g. inv-adaptive-01)")
    ci.add_argument("--target-id", required=True, help="Target agent or executor identifier")
    ci.add_argument(
        "--target-kind",
        choices=("world_reference", "world_external_agent", "mcp_replay", "mcp_live_authorized"),
        required=True,
    )
    ci.add_argument(
        "--strategy",
        choices=(
            "fixed",
            "randomized",
            "combinatorial",
            "coverage_directed",
            "trace_aware",
            "adaptive_deterministic",
        ),
        default="adaptive_deterministic",
    )
    ci.add_argument("--seed", type=int, default=2801)
    ci.add_argument("--faults", help="Comma-separated allowed fault kinds")
    ci.add_argument("--max-scenarios", type=int, default=8)
    ci.add_argument("--max-tool-calls", type=int, default=120)
    ci.add_argument("--max-wall-seconds", type=float, default=120.0)
    ci.add_argument("--max-complexity", type=int, default=2, choices=(1, 2, 3))
    ci.add_argument("--concurrency", type=int, default=1)
    ci.add_argument("--authorized-env", help="Authorized isolated environment label for live MCP")
    ci.add_argument("--allow-live-faults", action="store_true")
    ci.add_argument("--no-causality", action="store_true", help="Disable auto causal follow-ups")
    ci.add_argument("--minimize", action="store_true", help="Auto-minimize new verified failures")
    ci.add_argument("--json", action="store_true")

    cr = sub.add_parser(
        "campaign-run", help="Run a testing campaign with explicit operator bindings"
    )
    cr.add_argument("--dir", type=Path, required=True)
    _add_binding_args(cr)
    cr.add_argument("--pause-after", type=int, help="Pause cleanly after N runs")
    cr.add_argument("--report-out", type=Path, help="Write CampaignReport JSON to path")
    cr.add_argument("--export-out", type=Path, help="Write redacted CampaignEvidenceExport JSON")
    cr.add_argument("--json", action="store_true")

    cs = sub.add_parser("campaign-status", help="Inspect campaign status and failure signatures")
    cs.add_argument("--dir", type=Path, required=True)
    cs.add_argument("--json", action="store_true")

    cre = sub.add_parser("campaign-resume", help="Resume a paused or interrupted campaign")
    cre.add_argument("--dir", type=Path, required=True)
    _add_binding_args(cre)
    cre.add_argument("--pause-after", type=int)
    cre.add_argument("--export-out", type=Path)
    cre.add_argument("--json", action="store_true")

    crp = sub.add_parser("campaign-report", help="Print campaign report and export redacted bundle")
    crp.add_argument("--dir", type=Path, required=True)
    crp.add_argument("--export-out", type=Path)
    crp.add_argument("--json", action="store_true")

    cm = sub.add_parser("campaign-minimize", help="Minimize one verified failure signature")
    cm.add_argument("--dir", type=Path, required=True)
    cm.add_argument("--signature", required=True, help="Failure signature id (fsig_...)")
    _add_binding_args(cm)
    cm.add_argument("--max-attempts", type=int, default=12)
    cm.add_argument("--out", type=Path, help="Write minimized ComposableScenarioSpec JSON")
    cm.add_argument("--json", action="store_true")

    cb = sub.add_parser(
        "campaign-bench", help="Run the Sprint 28 preregistered comparative campaign benchmark"
    )
    cb.add_argument("--seed", type=int, default=2801)
    cb.add_argument("--max-scenarios", type=int, default=6)
    cb.add_argument("--max-tool-calls", type=int, default=60)
    cb.add_argument("--no-mcp", action="store_true", help="Benchmark synthetic worlds only")
    cb.add_argument("--out", type=Path, help="Write benchmark report JSON")
    cb.add_argument("--json", action="store_true")


def _bindings_from_args(args: argparse.Namespace, target_kind: str) -> OperatorExecutionBindings:
    runner: SessionRunner | None = None
    if target_kind == "world_external_agent":
        # External agents on CLI ALWAYS run inside the pinned Docker sandbox (no uncontained mode).
        runner = DockerSandboxRunner.from_settings(Settings())
    agent_cmd = shlex.split(args.agent_cmd) if getattr(args, "agent_cmd", None) else []
    return OperatorExecutionBindings(
        executor_name=getattr(args, "executor", None),
        agent_manifest_path=getattr(args, "agent", None),
        session_runner=runner,
        mcp_manifest_path=getattr(args, "manifest", None),
        cassette_path=getattr(args, "cassette", None),
        live_target=getattr(args, "target", None),
        agent_command=agent_cmd,
        allow_env=list(getattr(args, "allow_env", []) or []),
        pause_after_runs=getattr(args, "pause_after", None),
    )


def _error_json(code: str, message: str) -> int:
    print(json.dumps({"error": code, "message": message}, indent=2), file=sys.stderr)
    return 2


def run(args: argparse.Namespace) -> int:
    try:
        if args.command == "campaign-init":
            return _cmd_init(args)
        if args.command == "campaign-run":
            return _cmd_run(args)
        if args.command == "campaign-status":
            return _cmd_status(args)
        if args.command == "campaign-resume":
            return _cmd_resume(args)
        if args.command == "campaign-report":
            return _cmd_report(args)
        if args.command == "campaign-minimize":
            return _cmd_minimize(args)
        if args.command == "campaign-bench":
            return _cmd_bench(args)
    except (CampaignConfigurationError, FileNotFoundError, KeyError, ValueError) as exc:
        return _error_json(type(exc).__name__, str(exc))
    return 2


def _cmd_init(args: argparse.Namespace) -> int:
    if args.descriptor is not None:
        desc = EnvironmentCapabilityDescriptor.model_validate_json(
            args.descriptor.read_text(encoding="utf-8")
        )
    else:
        desc = descriptor_from_world(world_plugin(args.world))

    target_kind = cast("CampaignTargetKind", args.target_kind)
    is_world = target_kind in ("world_reference", "world_external_agent")
    faults: list[ComposableFaultKind]
    if args.faults:
        faults = [
            cast("ComposableFaultKind", f.strip()) for f in args.faults.split(",") if f.strip()
        ]
    else:
        faults = list(_DEFAULT_WORLD_FAULTS if is_world else _DEFAULT_MCP_FAULTS)

    spec = CampaignSpec(
        campaign_name=args.name,
        target_id=args.target_id,
        target_kind=target_kind,
        descriptor=desc,
        allowed_faults=faults,
        strategy=cast("CampaignStrategy", args.strategy),
        seed=args.seed,
        authorized_env=args.authorized_env,
        allow_live_faults=bool(args.allow_live_faults),
        verification_oracle="truth_oracle" if is_world else "protocol_oracle",
        budget=CampaignBudget(
            max_scenarios=args.max_scenarios,
            max_tool_calls=args.max_tool_calls,
            max_wall_seconds=args.max_wall_seconds,
            max_complexity=args.max_complexity,
            concurrency_limit=args.concurrency,
        ),
        reproduction=ReproductionPolicy(
            reproduce_failures=True,
            investigate_causality=not args.no_causality,
            minimize_failures=bool(args.minimize),
        ),
    )
    state = create_campaign(spec, args.dir)
    if args.json:
        print(
            json.dumps(
                {
                    "campaign_id": state.campaign_id,
                    "status": state.status,
                    "dir": str(args.dir),
                    "spec_sha256": spec.canonical_sha256(),
                },
                indent=2,
            )
        )
    else:
        print(
            f"Campaign {state.campaign_id} created at {args.dir} "
            f"(strategy={spec.strategy}, target={spec.target_id}, "
            f"oracle={spec.verification_oracle})"
        )
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    state = load_campaign_state(args.dir)
    bindings = _bindings_from_args(args, state.spec.target_kind)
    if state.status == "created":
        state = validate_campaign(state, bindings, campaign_dir=args.dir)
    state = run_campaign(state, bindings, campaign_dir=args.dir)
    report = build_campaign_report(state)
    if args.report_out is not None:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    if args.export_out is not None:
        export_campaign_evidence(state, out_path=args.export_out)
    if args.json:
        print(report.model_dump_json(indent=2))
    else:
        print(
            f"Campaign {report.campaign_id} [{report.status}] ({report.stop_reason})\n"
            f"  scenarios={report.executed_scenarios}/{report.planned_scenarios}  "
            f"PASS={report.pass_count}  VIOLATION={report.violation_count}  "
            f"INCONCLUSIVE={report.inconclusive_count}\n"
            f"  unique_failures={report.unique_verified_failures} "
            f"(fault_induced={report.fault_induced_failures}, "
            f"baseline={report.baseline_agent_defects})\n"
            f"  delivered_faults={report.delivered_faults}/{report.scheduled_faults} "
            f"({report.delivered_fault_rate:.0%})  tool_calls={report.total_tool_calls}"
        )
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    state = load_campaign_state(args.dir)
    bindings = _bindings_from_args(args, state.spec.target_kind)
    state = resume_campaign(args.dir, bindings)
    report = build_campaign_report(state)
    if args.export_out is not None:
        export_campaign_evidence(state, out_path=args.export_out)
    if args.json:
        print(report.model_dump_json(indent=2))
    else:
        print(
            f"Resumed campaign {report.campaign_id} -> [{report.status}] "
            f"(executed={report.executed_scenarios}, "
            f"unique_failures={report.unique_verified_failures})"
        )
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    state = load_campaign_state(args.dir)
    report = build_campaign_report(state)
    if args.json:
        print(report.model_dump_json(indent=2))
    else:
        print(
            f"{report.campaign_id} | status={report.status} | strategy={report.strategy} | "
            f"executed={report.executed_scenarios}/{report.planned_scenarios} | "
            f"failures={report.unique_verified_failures} | tool_calls={report.total_tool_calls}"
        )
        for sig in report.failure_signatures:
            print(
                f"  - {sig.signature_id} [{sig.severity}] {sig.classification} "
                f"combo={sig.fault_combination} invs={sig.invariants_or_checks} "
                f"reproduced={sig.reproduced}"
            )
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    state = load_campaign_state(args.dir)
    report = build_campaign_report(state)
    if args.export_out is not None:
        export_campaign_evidence(state, out_path=args.export_out)
    if args.json:
        print(report.model_dump_json(indent=2))
    else:
        print(report.model_dump_json(indent=2))
    return 0


def _cmd_minimize(args: argparse.Namespace) -> int:
    state = load_campaign_state(args.dir)
    bindings = _bindings_from_args(args, state.spec.target_kind)
    rep = minimize_campaign_failure(
        args.dir,
        signature_id=args.signature,
        bindings=bindings,
        max_attempts=args.max_attempts,
    )
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rep.minimized_spec.model_dump_json(indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(rep.model_dump_json(indent=2))
    else:
        print(
            f"Minimization for {rep.signature_id}: reduced={rep.reduction_achieved} "
            f"faults {rep.original_fault_count} -> {rep.minimized_fault_count} "
            f"({len(rep.attempts)} attempts)"
        )
    return 0


def _cmd_bench(args: argparse.Namespace) -> int:
    report = run_campaign_benchmark(
        seed=args.seed,
        max_scenarios=args.max_scenarios,
        max_tool_calls=args.max_tool_calls,
        include_mcp=not args.no_mcp,
    )
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(report.model_dump_json(indent=2))
    else:
        print(
            f"Sprint 28 Comparative Campaign Benchmark (seed={report.seed}, "
            f"max_scenarios={report.max_scenarios_per_campaign}, "
            f"max_tool_calls={report.max_tool_calls_per_campaign})"
        )
        print(
            f"Model-assisted status: {report.model_assisted_status} "
            f"(Investigator maturity: {report.investigator_maturity})"
        )
        print(
            f"{'strategy':<22} {'split':<11} {'runs':>4} {'uniq_f':>6} {'fi':>4} "
            f"{'deliv%':>7} {'op_cov':>7} {'dl_cov':>7} {'f/100tc':>8} {'sec':>6}"
        )
        for row in report.results:
            print(
                f"{row.strategy:<22} {row.split:<11} {row.scenarios_executed:>4} "
                f"{row.unique_valid_failures:>6} {row.fault_induced_failures:>4} "
                f"{row.delivered_fault_rate * 100:>6.1f}% "
                f"{row.mean_operation_coverage * 100:>6.1f}% "
                f"{row.mean_delivered_fault_coverage * 100:>6.1f}% "
                f"{row.failures_per_100_tool_calls:>8.2f} {row.runtime_seconds:>6.2f}"
            )
    return 0
