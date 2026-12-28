"""CLI subcommands for procedural scenario generation, execution, reproduction, and evaluation."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from moody_blues.contracts.mcp_proxy import WorkflowManifest
from moody_blues.contracts.scenario_composition import (
    AgentCapabilityProfile,
    ComposableFaultKind,
    ComposableScenarioSpec,
    EnvironmentSpec,
    ExecutionBoundaries,
)
from moody_blues.mcp_proxy.compiler import ManifestError, read_manifest
from moody_blues.scenarios.evaluation import run_comparative_evaluation
from moody_blues.scenarios.generator import GenerationStrategy, GeneratorConfig, generate_scenarios
from moody_blues.scenarios.validator import ScenarioValidationError
from moody_blues.scenarios.world_adapter import (
    GeneratedRunEvidence,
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
    sg.add_argument(
        "--strategy",
        choices=("randomized", "combinatorial", "coverage_directed"),
        default="coverage_directed",
    )
    sg.add_argument("--seed", type=int, default=0)
    sg.add_argument("--count", type=int, default=8)
    sg.add_argument("--max-complexity", type=int, choices=(1, 2, 3), default=2)
    sg.add_argument("--out", type=Path, help="write GeneratedSuite JSON here instead of stdout")

    sr: argparse.ArgumentParser = sub.add_parser(
        "scenario-run",
        help="validate and execute a ComposableScenarioSpec against a synthetic world (free)",
    )
    sr.add_argument("--spec", type=Path, required=True, help="ComposableScenarioSpec JSON file")
    sr.add_argument("--executor", required=True, help="reference executor name for that world")
    sr.add_argument("--out", type=Path, help="write GeneratedRunEvidence JSON here")

    sp: argparse.ArgumentParser = sub.add_parser(
        "scenario-reproduce",
        help="reproduce an individual generated scenario failure from saved evidence (free)",
    )
    sp.add_argument("--evidence", type=Path, required=True, help="GeneratedRunEvidence JSON file")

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


def _generate(args: argparse.Namespace) -> int:
    try:
        strategy: GenerationStrategy = args.strategy
        if args.world:
            plugin = world_plugin(args.world)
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
            )
            suite = generate_scenarios(config, world_plugin=plugin)
        else:
            manifest: WorkflowManifest = read_manifest(args.manifest)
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
                environment=EnvironmentSpec(kind="mcp_replay", target_ref=manifest.target),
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
            )
            suite = generate_scenarios(config, manifest=manifest)
    except (ManifestError, UnknownWorldError, ScenarioValidationError, ValueError, OSError) as exc:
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
        evidence, _ = execute_world_spec(spec, args.executor, evidence_path_hint=out_hint)
    except (ScenarioValidationError, LookupError, ValueError, OSError) as exc:
        _say(args, str(exc))
        return 2
    text = evidence.model_dump_json(indent=2) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    _say(
        args,
        f"{evidence.verdict} (spec={evidence.scenario_spec_sha256[:12]}, "
        f"delivered={evidence.delivered_faults}/{evidence.scheduled_faults}, "
        f"fingerprint={evidence.run_fingerprint[:12]})",
    )
    return (
        0 if evidence.verdict.value == "PASS" else 1 if evidence.verdict.value == "VIOLATION" else 3
    )


def _reproduce(args: argparse.Namespace) -> int:
    try:
        evidence = GeneratedRunEvidence.model_validate_json(args.evidence.read_bytes())
        result = reproduce_world_evidence(evidence)
    except (ScenarioValidationError, LookupError, ValueError, OSError) as exc:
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
