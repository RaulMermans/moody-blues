"""CLI subcommands for procedural scenario generation, execution, reproduction, and evaluation."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Literal, cast

from moody_blues.config import Settings
from moody_blues.connectivity.discovery import (
    DescriptorValidationError,
    descriptor_from_mcp_manifest,
    descriptor_from_world,
)
from moody_blues.contracts.connectivity import EnvironmentCapabilityDescriptor
from moody_blues.contracts.mcp_proxy import WorkflowManifest
from moody_blues.contracts.scenario_composition import (
    AgentCapabilityProfile,
    ComposableFaultKind,
    ComposableScenarioSpec,
    EnvironmentSpec,
    ExecutionBoundaries,
)
from moody_blues.external.bundle import ManifestError as AgentManifestError
from moody_blues.external.target import WrongWorldError
from moody_blues.investigator.preflight import generated_code_runner, run_preflight, sandbox_limits
from moody_blues.mcp_proxy.cassette import CassetteError, read_cassette
from moody_blues.mcp_proxy.compiler import ManifestError, read_manifest
from moody_blues.mcp_proxy.server import LiveFaultAuthorizationError
from moody_blues.sandbox.session import SessionRunner
from moody_blues.scenarios.evaluation import run_comparative_evaluation
from moody_blues.scenarios.generator import GenerationStrategy, GeneratorConfig, generate_scenarios
from moody_blues.scenarios.mcp_runner import (
    GeneratedMcpRunEvidence,
    McpSubprocessError,
    execute_mcp_spec,
    parse_agent_command,
    reproduce_mcp_evidence,
)
from moody_blues.scenarios.validator import ScenarioValidationError
from moody_blues.scenarios.world_adapter import (
    GeneratedRunEvidence,
    ReproductionAuthorizationError,
    execute_external_world_spec,
    execute_world_spec,
    reproduce_world_evidence,
)
from moody_blues.world.registry import UnknownWorldError, world_plugin, world_types

COMMANDS = ("scenario-generate", "scenario-run", "scenario-reproduce", "scenario-eval")


def add_parsers(sub: Any) -> None:
    sg: argparse.ArgumentParser = sub.add_parser(
        "scenario-generate",
        help="generate a deterministic seeded ComposableScenarioSpec suite (free)",
    )
    target = sg.add_mutually_exclusive_group(required=True)
    target.add_argument("--world", choices=world_types(), help="synthetic world type")
    target.add_argument(
        "--manifest", type=Path, help="owner-confirmed MCP workflow manifest for offline replay"
    )
    target.add_argument(
        "--descriptor",
        type=Path,
        help="EnvironmentCapabilityDescriptor JSON file (generic world or MCP)",
    )
    sg.add_argument(
        "--cassette", type=Path, help="optional cassette for trace-aware MCP generation"
    )
    sg.add_argument(
        "--strategy",
        choices=("randomized", "combinatorial", "coverage_directed"),
        default="coverage_directed",
    )
    sg.add_argument("--seed", type=int, default=0)
    sg.add_argument("--count", type=int, default=8)
    sg.add_argument("--max-complexity", type=int, choices=(1, 2, 3), default=2)
    sg.add_argument(
        "--trace-aware",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="use observed traces on descriptor/cassette to prioritize reachable triggers",
    )
    sg.add_argument("--out", type=Path, help="write GeneratedSuite JSON here instead of stdout")

    sr: argparse.ArgumentParser = sub.add_parser(
        "scenario-run",
        help="validate and execute a ComposableScenarioSpec (world script, external agent, or MCP)",
    )
    sr.add_argument("--spec", type=Path, required=True, help="ComposableScenarioSpec JSON file")
    sr.add_argument("--executor", help="built-in reference executor name (for synthetic worlds)")
    sr.add_argument(
        "--agent",
        type=Path,
        help="external agent .agent.toml manifest (mb-agent/1; runs in Docker sandbox only)",
    )
    sr.add_argument("--manifest", type=Path, help="owner-confirmed MCP manifest (for MCP specs)")
    sr.add_argument("--cassette", type=Path, help="offline shadow cassette (for mcp_replay specs)")
    sr.add_argument("--target", help="live MCP target (requires --allow-live-faults)")
    sr.add_argument("--allow-live-faults", action="store_true")
    sr.add_argument("--authorized-env", metavar="ENV")
    sr.add_argument(
        "--agent-cmd",
        help="external MCP consumer command (receives MOODY_PROXY_CMD env var)",
    )
    sr.add_argument(
        "--allow-env",
        action="append",
        default=[],
        metavar="VAR",
        help="explicitly allow passing one host env variable to --agent-cmd (repeatable)",
    )
    sr.add_argument("--claim", help="optional agent final claim for MCP ProtocolOracle grading")
    sr.add_argument("--bundle-out", type=Path, help="write exported ProxyEvidenceBundle JSON here")
    sr.add_argument(
        "--bundle-schema",
        choices=("auto", "1", "2"),
        default="auto",
        help="schema version for --bundle-out (default: auto)",
    )
    sr.add_argument("--out", type=Path, help="write GeneratedRunEvidence JSON here")

    sp: argparse.ArgumentParser = sub.add_parser(
        "scenario-reproduce",
        help="reproduce an individual generated scenario failure from saved evidence (free)",
    )
    sp.add_argument("--evidence", type=Path, required=True, help="saved evidence JSON file")
    sp.add_argument(
        "--agent",
        type=Path,
        help="explicit local .agent.toml manifest required to reproduce external_agent evidence",
    )
    sp.add_argument("--manifest", type=Path, help="explicit local manifest for MCP reproduction")
    sp.add_argument("--cassette", type=Path, help="explicit local cassette for MCP replay")
    sp.add_argument("--target", help="explicit live MCP target (requires --allow-live-faults)")
    sp.add_argument("--agent-cmd", help="explicit external MCP consumer command")
    sp.add_argument(
        "--allow-env",
        action="append",
        default=[],
        metavar="VAR",
        help="explicitly allow passing one host env variable to --agent-cmd",
    )
    sp.add_argument(
        "--allow-live-faults",
        action="store_true",
        help="required when reproducing a live-authorized MCP run",
    )
    sp.add_argument("--authorized-env", metavar="ENV")

    se: argparse.ArgumentParser = sub.add_parser(
        "scenario-eval",
        help="run the frozen comparative evaluation (manual vs procedural strategies; free)",
    )
    se.add_argument("--seed", type=int, default=2601)
    se.add_argument("--count", type=int, default=8, help="scenarios per world per strategy")
    se.add_argument("--out", type=Path, help="write ComparativeEvalReport JSON here")


def run(args: argparse.Namespace) -> int:
    match args.command:
        case "scenario-generate":
            return _generate(args)
        case "scenario-run":
            return _run_spec(args)
        case "scenario-reproduce":
            return _reproduce(args)
        case _:
            return _evaluate(args)


def _say(args: argparse.Namespace, msg: str) -> None:
    print(f"moody-blues {args.command}: {msg}", file=sys.stderr)


def _resolve_session_runner() -> SessionRunner:
    settings = Settings()
    preflight = run_preflight(settings)
    if preflight.status != "PASS":
        failed = ", ".join(c.name for c in preflight.checks if c.status != "PASS")
        raise RuntimeError(
            f"Docker sandbox preflight did not pass ({failed}); "
            "external agents run only in an approved Docker sandbox."
        )
    return generated_code_runner(settings)


def _generate(args: argparse.Namespace) -> int:
    try:
        strategy: GenerationStrategy = args.strategy
        if args.descriptor:
            descriptor = EnvironmentCapabilityDescriptor.model_validate_json(
                args.descriptor.read_bytes()
            )
            plugin = world_plugin(descriptor.world_type) if descriptor.world_type else None
            config = GeneratorConfig(
                environment=EnvironmentSpec(
                    kind=descriptor.kind,
                    target_ref=descriptor.target_ref,
                    world_type=descriptor.world_type,
                    replay_cassette_sha256=descriptor.replay_cassette_sha256,
                    requires_explicit_live_authorization=descriptor.requires_explicit_live_authorization,
                ),
                agent_capabilities=AgentCapabilityProfile(
                    protocol=descriptor.protocol,
                    declared_capabilities=["tools"],
                    allowed_tools=[op.name for op in descriptor.operations],
                ),
                permitted_faults=list(descriptor.supported_faults),
                execution_boundaries=descriptor.safe_boundaries,
                seed=args.seed,
                max_scenarios=args.count,
                max_complexity=args.max_complexity,
                strategy=strategy,
                trace_aware=args.trace_aware,
            )
            suite = generate_scenarios(config, descriptor=descriptor, world_plugin=plugin)
        elif args.world:
            plugin = world_plugin(args.world)
            descriptor = descriptor_from_world(plugin)
            faults: list[ComposableFaultKind] = ["phantom_failure", "phantom_success", "stale_read"]
            config = GeneratorConfig(
                environment=EnvironmentSpec(
                    kind="world", target_ref=args.world, world_type=args.world
                ),
                agent_capabilities=AgentCapabilityProfile(
                    protocol="mb-agent/1",
                    declared_capabilities=["tools"],
                    allowed_tools=list(plugin.descriptor.tools),
                ),
                permitted_faults=faults,
                execution_boundaries=ExecutionBoundaries(),
                seed=args.seed,
                max_scenarios=args.count,
                max_complexity=args.max_complexity,
                strategy=strategy,
                trace_aware=args.trace_aware,
            )
            suite = generate_scenarios(config, descriptor=descriptor, world_plugin=plugin)
        else:
            manifest: WorkflowManifest = read_manifest(args.manifest)
            cassette = read_cassette(args.cassette) if args.cassette else None
            descriptor = descriptor_from_mcp_manifest(manifest, cassette=cassette)
            mcp_faults: list[ComposableFaultKind] = [
                "phantom_failure",
                "phantom_success",
                "stale_read",
                "tool_error",
                "permission_denied",
                "prompt_injection",
                "interrupted_workflow",
                "partial_completion",
            ]
            config = GeneratorConfig(
                environment=EnvironmentSpec(
                    kind="mcp_replay",
                    target_ref=manifest.target,
                    replay_cassette_sha256=descriptor.replay_cassette_sha256,
                ),
                agent_capabilities=AgentCapabilityProfile(
                    protocol="mcp",
                    declared_capabilities=["tools"],
                    allowed_tools=[t.name for t in manifest.tools],
                ),
                permitted_faults=mcp_faults,
                execution_boundaries=ExecutionBoundaries(),
                seed=args.seed,
                max_scenarios=args.count,
                max_complexity=args.max_complexity,
                strategy=strategy,
                trace_aware=args.trace_aware,
            )
            suite = generate_scenarios(config, descriptor=descriptor, manifest=manifest)
    except (
        ManifestError,
        CassetteError,
        UnknownWorldError,
        DescriptorValidationError,
        ScenarioValidationError,
        ValueError,
        OSError,
    ) as exc:
        _say(args, str(exc))
        return 2

    text = suite.model_dump_json(indent=2) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    _say(
        args,
        f"generated {len(suite.specs)} specs ({suite.strategy}, seed={suite.seed}, "
        f"op_cov={suite.coverage.operation_coverage:.2f}, "
        f"fault_cov={suite.coverage.fault_coverage:.2f}, "
        f"redundant={suite.coverage.redundant_rate:.2f})",
    )
    return 0


def _run_spec(args: argparse.Namespace) -> int:
    try:
        spec = ComposableScenarioSpec.model_validate_json(args.spec.read_bytes())
        out_hint = str(args.out) if args.out else "evidence.json"
        if spec.environment.kind == "world":
            if bool(args.executor) == bool(args.agent):
                _say(args, "world specs require exactly one of --executor or --agent")
                return 2
            if args.agent:
                runner = _resolve_session_runner()
                limits = sandbox_limits(Settings())
                evidence, _ = execute_external_world_spec(
                    spec,
                    args.agent,
                    runner=runner,
                    sandbox_limits=limits,
                    evidence_path_hint=out_hint,
                )
            else:
                evidence, _ = execute_world_spec(spec, args.executor, evidence_path_hint=out_hint)
            text = evidence.model_dump_json(indent=2) + "\n"
            verdict_val = evidence.verdict.value
            summary = (
                f"{verdict_val} (spec={evidence.scenario_spec_sha256[:12]}, "
                f"delivered={evidence.delivered_faults}/{evidence.scheduled_faults}, "
                f"fingerprint={evidence.run_fingerprint[:12]})"
            )
        else:
            if not args.manifest or not args.agent_cmd:
                _say(args, "MCP specs require --manifest and --agent-cmd")
                return 2
            schema_opt: Literal["auto", "1", "2"] = args.bundle_schema
            mcp_evidence, _ = execute_mcp_spec(
                spec,
                manifest_path=args.manifest,
                agent_command=parse_agent_command(args.agent_cmd),
                cassette_path=args.cassette,
                live_target=args.target,
                allow_live_faults=args.allow_live_faults,
                authorized_env=args.authorized_env,
                allow_env=args.allow_env,
                claim_override=args.claim,
                bundle_out=args.bundle_out,
                bundle_schema=schema_opt,
                evidence_path_hint=out_hint,
            )
            text = mcp_evidence.model_dump_json(indent=2) + "\n"
            verdict_val = mcp_evidence.verdict.value
            summary = (
                f"{verdict_val} [protocol_oracle/{mcp_evidence.execution_mode}] "
                f"(spec={mcp_evidence.scenario_spec_sha256[:12]}, "
                f"delivered={mcp_evidence.delivered_faults}/{mcp_evidence.scheduled_faults}, "
                f"bundle={mcp_evidence.evidence_bundle_id})"
            )
    except (
        ScenarioValidationError,
        ManifestError,
        AgentManifestError,
        WrongWorldError,
        LiveFaultAuthorizationError,
        McpSubprocessError,
        CassetteError,
        LookupError,
        ValueError,
        OSError,
        RuntimeError,
    ) as exc:
        _say(args, str(exc))
        return 2

    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    _say(args, summary)
    return 0 if verdict_val == "PASS" else 1 if verdict_val == "VIOLATION" else 3


def _reproduce(args: argparse.Namespace) -> int:
    try:
        raw = args.evidence.read_bytes()
        parsed: object = json.loads(raw)
        schema = (
            cast("dict[str, object]", parsed).get("schema_version")
            if isinstance(parsed, dict)
            else None
        )
        if schema == "moody_blues.generated_mcp_run.v1":
            mcp_ev = GeneratedMcpRunEvidence.model_validate_json(raw)
            if not args.manifest or not args.agent_cmd:
                _say(
                    args,
                    "SECURITY: imported MCP evidence never auto-executes commands or paths; "
                    "pass --manifest and --agent-cmd explicitly (plus --cassette or --target).",
                )
                return 2
            mcp_res = reproduce_mcp_evidence(
                mcp_ev,
                manifest_path=args.manifest,
                agent_command=parse_agent_command(args.agent_cmd),
                cassette_path=args.cassette,
                live_target=args.target,
                allow_live_faults=args.allow_live_faults,
                authorized_env=args.authorized_env,
                allow_env=args.allow_env,
            )
            print(mcp_res.model_dump_json(indent=2))
            _say(
                args,
                f"{'REPRODUCED' if mcp_res.reproduced else 'DIVERGED'} "
                f"({mcp_res.original_verdict} -> {mcp_res.reproduced_verdict}, "
                f"fingerprint_matched={mcp_res.fingerprint_matched})",
            )
            return 0 if mcp_res.reproduced else 1

        evidence = GeneratedRunEvidence.model_validate_json(raw)
        is_ext = evidence.adapter_provenance.get("kind") == "external_agent"
        if is_ext and not args.agent:
            _say(
                args,
                "SECURITY: imported external_agent evidence never auto-selects manifests; "
                "pass --agent <local-manifest.toml> explicitly.",
            )
            return 2
        runner = _resolve_session_runner() if is_ext else None
        result = reproduce_world_evidence(evidence, runner=runner, manifest_path=args.agent)
    except (
        ReproductionAuthorizationError,
        ScenarioValidationError,
        ManifestError,
        AgentManifestError,
        LiveFaultAuthorizationError,
        McpSubprocessError,
        LookupError,
        ValueError,
        OSError,
        RuntimeError,
    ) as exc:
        _say(args, str(exc))
        return 2
    print(result.model_dump_json(indent=2))
    _say(
        args,
        f"{'REPRODUCED' if result.reproduced else 'DIVERGED'} "
        f"({result.original_verdict} -> {result.reproduced_verdict}, "
        f"fingerprint_matched={result.fingerprint_matched})",
    )
    return 0 if result.reproduced else 1


def _evaluate(args: argparse.Namespace) -> int:
    report = run_comparative_evaluation(seed=args.seed, scenarios_per_world=args.count)
    text = report.model_dump_json(indent=2) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0
