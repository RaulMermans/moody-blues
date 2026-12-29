"""Guided onboarding CLI commands: ``discover``, ``descriptor-init``, ``descriptor-validate``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from moody_blues.connectivity.discovery import (
    SchemaSafetyError,
    apply_owner_manifest,
    descriptor_from_mcp_manifest,
    descriptor_from_world,
    discover_external_agent,
    discover_mcp_cassette,
    discover_mcp_target,
    discover_world,
    validate_environment_descriptor,
)
from moody_blues.contracts.connectivity import EnvironmentCapabilityDescriptor
from moody_blues.external.bundle import ManifestError as AgentManifestError
from moody_blues.external.target import WrongWorldError
from moody_blues.mcp_proxy.cassette import CassetteError, read_cassette
from moody_blues.mcp_proxy.compiler import ManifestError, read_manifest
from moody_blues.mcp_proxy.ledger import LedgerError
from moody_blues.world.registry import UnknownWorldError, world_plugin, world_types

COMMANDS = ("discover", "descriptor-init", "descriptor-validate")


def add_parsers(sub: Any) -> None:
    dc: argparse.ArgumentParser = sub.add_parser(
        "discover",
        help="read-only capability discovery for a world, external agent, MCP server, or cassette",
    )
    src = dc.add_mutually_exclusive_group(required=True)
    src.add_argument("--world", choices=world_types(), help="registered synthetic world")
    src.add_argument("--agent", type=Path, help="external agent .agent.toml manifest")
    src.add_argument("--target", help="MCP Streamable HTTP URL or stdio command (tools/list only)")
    src.add_argument("--cassette", type=Path, help="offline MCP shadow cassette")
    dc.add_argument("--transport", choices=["stdio", "http"], help="MCP transport for --target")
    dc.add_argument(
        "--manifest", type=Path, help="optional owner workflow manifest to overlay confirmations"
    )
    dc.add_argument("--out", type=Path, help="write CapabilityDiscoveryReport JSON here")

    di: argparse.ArgumentParser = sub.add_parser(
        "descriptor-init",
        help="build a reusable EnvironmentCapabilityDescriptor for procedural scenario generation",
    )
    dsrc = di.add_mutually_exclusive_group(required=True)
    dsrc.add_argument("--world", choices=world_types(), help="registered synthetic world")
    dsrc.add_argument("--manifest", type=Path, help="owner workflow manifest for MCP environment")
    di.add_argument(
        "--mode",
        choices=["mcp_replay", "mcp_live_authorized"],
        default="mcp_replay",
        help="MCP execution mode (default: mcp_replay)",
    )
    di.add_argument(
        "--cassette", type=Path, help="optional shadow cassette to attach schemas/traces"
    )
    di.add_argument("--ledger", type=Path, help="optional proxy ledger to extract observed traces")
    di.add_argument("--out", type=Path, help="write EnvironmentCapabilityDescriptor JSON here")

    dv: argparse.ArgumentParser = sub.add_parser(
        "descriptor-validate",
        help="validate an EnvironmentCapabilityDescriptor with actionable diagnostics",
    )
    dv.add_argument("--descriptor", type=Path, required=True, help="descriptor JSON file")


def run(args: argparse.Namespace) -> int:
    match args.command:
        case "discover":
            return _discover(args)
        case "descriptor-init":
            return _descriptor_init(args)
        case _:
            return _descriptor_validate(args)


def _say(args: argparse.Namespace, msg: str) -> None:
    print(f"moody-blues {args.command}: {msg}", file=sys.stderr)


def _discover(args: argparse.Namespace) -> int:
    try:
        if args.world:
            report = discover_world(args.world)
        elif args.agent:
            report = discover_external_agent(args.agent)
        elif args.cassette:
            report = discover_mcp_cassette(args.cassette)
        else:
            report = discover_mcp_target(args.target, transport=args.transport)
        if args.manifest:
            report = apply_owner_manifest(report, read_manifest(args.manifest))
    except (
        UnknownWorldError,
        AgentManifestError,
        WrongWorldError,
        ManifestError,
        CassetteError,
        SchemaSafetyError,
        ValueError,
        OSError,
        RuntimeError,
    ) as exc:
        _say(args, str(exc))
        return 2

    text = report.model_dump_json(indent=2) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    _say(
        args,
        f"discovered {len(report.operations)} operation(s) via {report.source_kind} "
        f"({len(report.unconfirmed_operations)} unconfirmed)",
    )
    return 0


def _descriptor_init(args: argparse.Namespace) -> int:
    try:
        if args.world:
            plugin = world_plugin(args.world)
            descriptor = descriptor_from_world(plugin)
        else:
            manifest = read_manifest(args.manifest)
            cassette = read_cassette(args.cassette) if args.cassette else None
            descriptor = descriptor_from_mcp_manifest(
                manifest,
                mode=args.mode,
                cassette=cassette,
                ledger_path=args.ledger,
            )
        validation = validate_environment_descriptor(descriptor)
    except (
        UnknownWorldError,
        ManifestError,
        CassetteError,
        LedgerError,
        SchemaSafetyError,
        ValueError,
        OSError,
    ) as exc:
        _say(args, str(exc))
        return 2

    text = descriptor.model_dump_json(indent=2) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    _say(args, validation.summary)
    for warn in validation.warnings:
        _say(args, f"NOTE: {warn}")
    return 0 if validation.valid else 1


def _descriptor_validate(args: argparse.Namespace) -> int:
    try:
        descriptor = EnvironmentCapabilityDescriptor.model_validate_json(
            args.descriptor.read_bytes()
        )
    except (ValueError, OSError) as exc:
        _say(args, str(exc))
        return 2
    report = validate_environment_descriptor(descriptor)
    print(report.model_dump_json(indent=2))
    _say(args, report.summary)
    return 0 if report.valid else 1
