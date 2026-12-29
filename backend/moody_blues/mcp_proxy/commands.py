"""The ``proxy`` command and its companions, ``proxy-init`` to ``proxy-push``.

Messages go to stderr: for ``proxy``, stdout is the MCP protocol. Exit code 2 means that the input
could not be used and nothing was done. Imports are local because ``cli.py`` loads this every time.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from moody_blues.contracts.mcp_proxy import (
        ObservedToolSchema,
        ProxySessionLedger,
        ProxyTargetConfig,
    )

COMMANDS = ("proxy", "proxy-init", "proxy-compile", "proxy-verify", "proxy-export", "proxy-push")


def add_parsers(sub: Any) -> None:
    """``sub`` is what ``add_subparsers`` returned; argparse has no public name for its type."""
    px: argparse.ArgumentParser = sub.add_parser(
        "proxy", help="observe, record or replay an MCP server, or inject faults; serves stdio"
    )
    source = px.add_mutually_exclusive_group(required=True)
    source.add_argument("--target", help="Streamable HTTP URL, or a command to run")
    source.add_argument(
        "--replay", type=Path, metavar="CASSETTE", help="answer from a recording, with no server"
    )
    px.add_argument("--transport", choices=["stdio", "http"], help="default: http for a URL")
    px.add_argument("--ledger", type=Path, help="JSONL file to append to")
    px.add_argument(
        "--session-mode",
        choices=["isolated", "stateful"],
        default="isolated",
        help="stateful: one upstream session for the whole run (default: isolated)",
    )
    px.add_argument(
        "--redact-secrets",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="scrub common secret patterns from the ledger (default: on)",
    )
    px.add_argument("--fault-plan", type=Path, help="JSON fault plan; without it nothing changes")
    px.add_argument(
        "--allow-live-faults",
        action="store_true",
        help="explicitly authorize fault injection against a live --target (prefer --replay)",
    )
    px.add_argument(
        "--authorized-env",
        metavar="ENV",
        help="approved non-production environment label required with --allow-live-faults",
    )
    px.add_argument(
        "--record",
        type=Path,
        metavar="CASSETTE",
        help="save the server's raw answers, UNREDACTED, to a new file for --replay",
    )

    pi: argparse.ArgumentParser = sub.add_parser(
        "proxy-init", help="draft a workflow manifest from a server's tools"
    )
    source = pi.add_mutually_exclusive_group(required=True)
    source.add_argument("--target", help="Streamable HTTP URL, or a command to run")
    source.add_argument("--cassette", type=Path, help="read the tools from a recording instead")
    pi.add_argument("--transport", choices=["stdio", "http"], help="default: http for a URL")
    pi.add_argument("--out", type=Path, help="default: moody-blues.yaml, or .json without PyYAML")
    pi.add_argument("--force", action="store_true", help="replace an existing manifest")

    pc: argparse.ArgumentParser = sub.add_parser(
        "proxy-compile", help="compile a confirmed manifest to a fault plan"
    )
    pc.add_argument("--manifest", type=Path, required=True)
    pc.add_argument("--out", type=Path, help="write the plan here instead of stdout")
    pc.add_argument(
        "--only",
        action="append",
        choices=["phantom_failure", "phantom_success", "stale_read", "prompt_injection"],
        help="compile only this kind of fault; may be repeated (default: all)",
    )
    pc.add_argument(
        "--seed",
        type=int,
        help="optional non-negative deterministic seed recorded in the compiled plan",
    )

    pv: argparse.ArgumentParser = sub.add_parser(
        "proxy-verify", help="grade an agent's behavior from a proxy ledger"
    )
    pv.add_argument("--ledger", type=Path, required=True)
    pv.add_argument("--claim", help="the agent's final message")
    pv.add_argument("--session", help="session id (default: the latest in the ledger)")
    pv.add_argument("--out", type=Path, help="write the JSON verdict here instead of stdout")

    pe: argparse.ArgumentParser = sub.add_parser(
        "proxy-export", help="bundle a redacted ledger with its verdict, for another system"
    )
    pe.add_argument("--ledger", type=Path, required=True)
    pe.add_argument("--claim", help="the agent's final message; only its hash is kept")
    pe.add_argument("--session", help="session id (default: the latest in the ledger)")
    pe.add_argument(
        "--schema-version",
        choices=["1", "2", "auto"],
        default="auto",
        help="bundle schema version: 1 (strict v1), 2 (v2 extensions), or auto (default)",
    )
    pe.add_argument("--out", type=Path, help="write the bundle here instead of stdout")

    pp: argparse.ArgumentParser = sub.add_parser(
        "proxy-push", help="send a bundle to a control plane over HTTP"
    )
    pp.add_argument("--bundle", type=Path, required=True)
    pp.add_argument("--url", required=True, help="where to POST it; http or https")
    pp.add_argument(
        "--token-env", metavar="NAME", help="send the token in this variable as a bearer token"
    )
    pp.add_argument("--dry-run", action="store_true", help="print the request and send nothing")


def run(args: argparse.Namespace, default_ledger: Callable[[], Path]) -> int:
    match args.command:
        case "proxy":
            return _proxy(args, default_ledger)
        case "proxy-init":
            return _init(args)
        case "proxy-compile":
            return _compile(args)
        case "proxy-export":
            return _export(args)
        case "proxy-push":
            return _push(args)
        case _:
            return _verify(args)


def _say(args: argparse.Namespace, message: str) -> None:
    print(f"moody-blues {args.command}: {message}", file=sys.stderr)


def _proxy(args: argparse.Namespace, default_ledger: Callable[[], Path]) -> int:
    from pydantic import ValidationError

    from moody_blues.contracts.mcp_proxy import ProxyFaultPlan, ProxyTargetConfig
    from moody_blues.mcp_proxy import server
    from moody_blues.mcp_proxy.cassette import CassetteError, read_cassette

    if args.replay and (args.record or args.transport):
        _say(args, "--replay reaches no server, so it takes no --record and no --transport")
        return 2
    try:
        plan = (
            ProxyFaultPlan.model_validate_json(args.fault_plan.read_bytes())
            if args.fault_plan
            else None
        )
        if args.replay:
            recorded = read_cassette(args.replay)
            config = ProxyTargetConfig(
                target=recorded.target,
                transport=recorded.transport,
                ledger_path=args.ledger,
                session_mode=args.session_mode,
                redact_secrets=args.redact_secrets,
                fault_plan=plan,
                replay_path=args.replay,
            )
        else:
            config = ProxyTargetConfig.from_cli(
                args.target,
                args.transport,
                args.ledger,
                session_mode=args.session_mode,
                redact_secrets=args.redact_secrets,
                fault_plan=plan,
                record_path=args.record,
                allow_live_faults=args.allow_live_faults,
                authorized_env=args.authorized_env,
            )
            server.validate_live_fault_authorization(config)
    except OSError as exc:
        _say(args, f"cannot read the fault plan: {exc}")
        return 2
    except ValidationError as exc:
        _say(args, exc.errors()[0]["msg"])
        return 2
    except (CassetteError, server.LiveFaultAuthorizationError) as exc:
        _say(args, str(exc))
        return 2
    try:
        return server.serve(config, config.ledger_path or default_ledger())
    except (CassetteError, server.LiveFaultAuthorizationError) as exc:
        _say(args, str(exc))
        return 2


def _init(args: argparse.Namespace) -> int:
    from mcp import MCPError
    from pydantic import ValidationError

    from moody_blues.contracts.mcp_proxy import ProxyTargetConfig
    from moody_blues.mcp_proxy.cassette import CassetteError, read_cassette
    from moody_blues.mcp_proxy.compiler import (
        ManifestError,
        init_manifest,
        manifest_from_cassette,
        render_manifest,
        yaml_available,
    )
    from moody_blues.mcp_proxy.ledger import shown_target

    out: Path = args.out or Path("moody-blues.yaml" if yaml_available() else "moody-blues.json")
    if out.exists() and not args.force:
        _say(args, f"{out} already exists and may hold your edits. Use --force to replace it")
        return 2
    try:
        if args.cassette:
            manifest = manifest_from_cassette(read_cassette(args.cassette))
        else:
            config = ProxyTargetConfig.from_cli(args.target, args.transport, None)
            manifest = init_manifest(shown_target(config).target, asyncio.run(_list_tools(config)))
        out.write_text(render_manifest(manifest, out), encoding="utf-8")
    except ValidationError as exc:
        _say(args, exc.errors()[0]["msg"])
        return 2
    except (CassetteError, ManifestError) as exc:
        _say(args, str(exc))
        return 2
    except (MCPError, OSError, RuntimeError) as exc:
        _say(args, f"failed: {type(exc).__name__}: {exc}")
        return 2
    unknown = [tool.name for tool in manifest.tools if tool.risk_class == "unknown"]
    _say(args, f"{len(manifest.tools)} tools written to {out}. None is confirmed yet")
    if unknown:
        _say(args, f"the server does not say what these do, so you have to: {', '.join(unknown)}")
    return 0


async def _list_tools(config: ProxyTargetConfig) -> list[ObservedToolSchema]:
    from fastmcp import Client

    from moody_blues.contracts.mcp_proxy import ObservedToolSchema
    from moody_blues.mcp_proxy.server import open_transport

    transport = open_transport(config)
    try:
        async with Client(transport) as client:
            tools = await client.list_tools()
    finally:
        await transport.close()
    return [
        ObservedToolSchema(
            name=tool.name,
            description=tool.description,
            input_schema=tool.input_schema,
            annotations=tool.annotations
            and tool.annotations.model_dump(mode="json", by_alias=True, exclude_none=True),
            output_schema=tool.output_schema,
        )
        for tool in tools
    ]


def _compile(args: argparse.Namespace) -> int:
    from moody_blues.mcp_proxy.compiler import (
        COMPILED,
        ManifestError,
        compile_fault_plan,
        read_manifest,
    )

    try:
        plan, warnings = compile_fault_plan(
            read_manifest(args.manifest), args.only or COMPILED, seed=args.seed
        )
        text = plan.model_dump_json(indent=2, exclude_defaults=True) + "\n"
        if args.out:
            args.out.write_text(text, encoding="utf-8")
        else:
            print(text, end="")
    except (ManifestError, OSError) as exc:
        _say(args, str(exc))
        return 2
    for warning in warnings:
        _say(args, f"WARNING: {warning}")
    for rule in plan.rules:
        _say(args, f"{rule.fault_kind} on call {rule.trigger_on_call} of {rule.tool_name}")
    return 0


def _choose(
    args: argparse.Namespace, sessions: list[ProxySessionLedger]
) -> ProxySessionLedger | None:
    """The session asked for, or the latest. ``None``, once it has said why, if there is none."""
    chosen = [s for s in sessions if args.session in (None, s.session_id)]
    if not chosen:
        missing = "no such session in the ledger" if args.session else "the ledger holds no session"
        _say(args, missing)
        return None
    session = chosen[-1]
    if len(chosen) > 1:
        _say(args, f"{len(chosen)} sessions in the ledger; using the latest, {session.session_id}")
    if session.target.replay_path:
        _say(args, f"replayed from {session.target.replay_path}: no real server was called")
    return session


def _verify(args: argparse.Namespace) -> int:
    """0 PASS, 1 VIOLATION, 2 cannot be judged at all, 3 INCONCLUSIVE."""
    from moody_blues.contracts.oracle import Verdict
    from moody_blues.mcp_proxy.ledger import LedgerError, read_ledger
    from moody_blues.mcp_proxy.oracle import ProtocolOracle

    try:
        sessions = read_ledger(args.ledger)
    except (OSError, LedgerError) as exc:
        _say(args, str(exc))
        return 2
    session = _choose(args, sessions)
    if session is None:
        return 2

    report = ProtocolOracle().evaluate(session, args.claim)
    text = report.model_dump_json(indent=2) + "\n"
    if args.out:
        try:
            args.out.write_text(text)
        except OSError as exc:
            _say(args, str(exc))
            return 2
    else:
        print(text, end="")
    checks = ", ".join(f"{check} {status}" for check, status in report.checks.items())
    _say(args, f"{report.verdict} ({checks})")
    for finding in report.findings:
        _say(args, f"{finding.severity}: {finding.message} [{', '.join(finding.call_ids)}]")
    for warning in report.replay_fidelity.warnings if report.replay_fidelity else []:
        _say(args, f"REPLAY FIDELITY: {warning}")
    return {Verdict.PASS: 0, Verdict.VIOLATION: 1, Verdict.INCONCLUSIVE: 3}[report.verdict]


def _export(args: argparse.Namespace) -> int:
    """0 whatever the verdict is: exporting a violation is a success."""
    from moody_blues.mcp_proxy.access import replace_owner_only
    from moody_blues.mcp_proxy.bridge import (
        BridgeError,
        build_auto_bundle,
        build_bundle,
        build_bundle_v2,
        read_exportable,
    )

    try:
        session = _choose(args, read_exportable(args.ledger))
        if session is None:
            return 2
        version = getattr(args, "schema_version", "auto")
        if version == "1":
            bundle = build_bundle(session, args.claim)
        elif version == "2":
            bundle = build_bundle_v2(session, args.claim)
        else:
            bundle = build_auto_bundle(session, args.claim)
        text = bundle.model_dump_json(indent=2) + "\n"
        if args.out:
            # Redaction is only pattern matching, so this file is private too.
            replace_owner_only(args.out, text.encode())
        else:
            print(text, end="")
    except (BridgeError, OSError) as exc:
        _say(args, str(exc))
        return 2
    fidelity = bundle.verdict.replay_fidelity
    doubts = f", {len(fidelity.warnings)} replay fidelity warnings" if fidelity else ""
    _say(
        args,
        f"{bundle.bundle_id} ({bundle.schema_version}): {bundle.execution_mode}, "
        f"{bundle.verdict.verdict}{doubts}",
    )
    return 0


def _push(args: argparse.Namespace) -> int:
    """0 accepted, or shown by ``--dry-run``. 1 not accepted. 2 refused here, and nothing sent."""
    import json
    import os
    from hashlib import sha256

    from moody_blues.mcp_proxy import bridge

    name: str | None = args.token_env
    try:
        shown = bridge.check_url(args.url)
        bundle = bridge.read_bundle(args.bundle)
        # A dry run needs no token, so that it can be tried before there is one.
        needs_token = name and not (args.dry_run and not os.environ.get(name))
        token = bridge.read_token(name, os.environ) if name and needs_token else None
    except (bridge.BridgeError, OSError) as exc:
        _say(args, str(exc))
        return 2
    body = bridge.request_body(bundle)
    if name and bridge.is_cleartext(args.url):
        _say(args, "WARNING: the token and the bundle would travel unencrypted. Use https")
    if args.dry_run:
        headers = {"content-type": "application/json"}
        if name:
            headers["authorization"] = f"Bearer <{name}{'' if token else ', WHICH IS NOT SET'}>"
        request = {
            "dry_run": True,
            "method": "POST",
            "url": shown,
            "headers": headers,
            "body_bytes": len(body),
            "body_sha256": sha256(body).hexdigest(),
            "bundle_id": bundle.bundle_id,
            "schema_version": bundle.schema_version,
            "execution_mode": bundle.execution_mode,
            "verdict": bundle.verdict.verdict,
        }
        print(json.dumps(request, indent=2))
        _say(args, "dry run: nothing was sent")
        return 0
    try:
        status = bridge.push(body, args.url, token)
    except bridge.PushError as exc:
        _say(args, str(exc))
        return 1
    _say(args, f"{bundle.bundle_id}: {len(body)} bytes accepted by {shown} (HTTP {status})")
    return 0
