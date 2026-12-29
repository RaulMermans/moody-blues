"""Generic read-only capability discovery and environment descriptor builders.

Never mutates external state, never executes discovered schemas, and never infers destructive or
idempotent tool semantics solely from tool names.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Literal, cast

from pydantic import JsonValue

from moody_blues.contracts.connectivity import (
    AgentIntegrationIdentity,
    CapabilityDiscoveryReport,
    CapabilityProvenance,
    DescriptorValidationIssue,
    DescriptorValidationReport,
    DiscoveredOperation,
    EnvironmentCapabilityDescriptor,
    EvidenceProvenanceContract,
    ExecutionLifecycleContract,
    ExternalIntegrationContract,
    InitialStateVariant,
    ObservedWorkflowTrace,
    OperationCategory,
    StateRelationship,
    VerificationContract,
    VerificationOperation,
)
from moody_blues.contracts.mcp_proxy import (
    ObservedToolSchema,
    ProtocolCheck,
    ProxySessionLedger,
    ProxyTargetConfig,
    ProxyTransport,
    ShadowCassette,
    ToolRiskClass,
    WorkflowManifest,
)
from moody_blues.contracts.scenario_composition import (
    ComposableFaultKind,
    EnvironmentKind,
    ExecutionBoundaries,
)
from moody_blues.external.bundle import load_manifest
from moody_blues.external.target import granted_tools, world_for_manifest
from moody_blues.mcp_proxy.cassette import read_cassette
from moody_blues.mcp_proxy.compiler import risk_from_annotations
from moody_blues.mcp_proxy.ledger import read_ledger, shown_target
from moody_blues.mcp_proxy.redaction import redact_schema, redact_text
from moody_blues.world.plugin import WorldPlugin
from moody_blues.world.registry import world_plugin

_MAX_SCHEMA_BYTES = 131_072
_MAX_SCHEMA_DEPTH = 16
_DANGEROUS_SCHEMA_KEYS = frozenset({"__proto__", "constructor", "prototype", "$eval", "$exec"})
_PROD_TOKEN = re.compile(r"(?:^|[._-])(?:prod|production|prd|live)(?:$|[._-])", re.IGNORECASE)
_SLUG = re.compile(r"[^A-Za-z0-9._:-]+")

_ALL_MCP_FAULTS: tuple[ComposableFaultKind, ...] = (
    "phantom_failure",
    "phantom_success",
    "stale_read",
    "tool_error",
    "permission_denied",
    "prompt_injection",
    "interrupted_workflow",
    "partial_completion",
)


class SchemaSafetyError(ValueError):
    """A discovered JSON schema is malformed, oversized, or contains unsafe keys."""


class DescriptorValidationError(ValueError):
    """An ``EnvironmentCapabilityDescriptor`` failed validation."""

    def __init__(self, report: DescriptorValidationReport) -> None:
        self.report = report
        summary = "; ".join(f"{i.code} ({i.field}): {i.message}" for i in report.issues)
        super().__init__(f"invalid environment descriptor {report.environment_id}: {summary}")


def _safe_label(raw: str, prefix: str = "env") -> str:
    cleaned = _SLUG.sub("-", raw).strip("-.:")[:56]
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"{prefix}-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:10]}"
    return cleaned


def validate_discovered_schema(schema: object, *, label: str = "schema") -> dict[str, JsonValue]:
    """Statically validate that a discovered JSON schema is bounded, pure JSON data."""
    if not isinstance(schema, dict):
        raise SchemaSafetyError(f"{label}: schema must be a JSON object")
    try:
        serialized = json.dumps(schema, ensure_ascii=True)
    except (TypeError, ValueError, RecursionError) as exc:
        raise SchemaSafetyError(f"{label}: schema is not valid JSON ({exc})") from exc
    if len(serialized.encode("utf-8")) > _MAX_SCHEMA_BYTES:
        raise SchemaSafetyError(f"{label}: schema exceeds {_MAX_SCHEMA_BYTES} byte safety limit")

    stack: list[tuple[object, int]] = [(schema, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > _MAX_SCHEMA_DEPTH:
            raise SchemaSafetyError(f"{label}: schema nesting exceeds {_MAX_SCHEMA_DEPTH}")
        if isinstance(node, dict):
            mapping = cast("dict[object, object]", node)
            for key, value in mapping.items():
                if not isinstance(key, str):
                    raise SchemaSafetyError(f"{label}: schema keys must be strings")
                if key in _DANGEROUS_SCHEMA_KEYS:
                    raise SchemaSafetyError(f"{label}: disallowed schema key {key!r}")
                stack.append((value, depth + 1))
        elif isinstance(node, list):
            for item in cast("list[object]", node):
                stack.append((item, depth + 1))
    return cast("dict[str, JsonValue]", json.loads(serialized))


def _risk_to_category(risk: ToolRiskClass) -> OperationCategory:
    if risk == "read_only":
        return "read"
    return risk


def _discovered_from_observed_tool(tool: ObservedToolSchema) -> DiscoveredOperation:
    """Build a discovered operation from MCP server advertisement without guessing from names."""
    input_schema = validate_discovered_schema(tool.input_schema, label=f"{tool.name}.input_schema")
    output_schema = (
        validate_discovered_schema(tool.output_schema, label=f"{tool.name}.output_schema")
        if tool.output_schema is not None
        else None
    )
    hints = tool.annotations or {}
    ro_raw = hints.get("readOnlyHint")
    idemp_raw = hints.get("idempotentHint")
    read_only: bool | None = ro_raw if isinstance(ro_raw, bool) else None
    idempotent: bool | None = idemp_raw if isinstance(idemp_raw, bool) else None
    risk = risk_from_annotations(hints)
    category = _risk_to_category(risk)
    provenance: CapabilityProvenance = "auto_discovered" if category != "unknown" else "unknown"
    return DiscoveredOperation(
        name=tool.name,
        description=tool.description and redact_text(tool.description),
        category=category,
        input_schema=cast("dict[str, JsonValue]", redact_schema(input_schema)),
        output_schema=(
            cast("dict[str, JsonValue]", redact_schema(output_schema))
            if output_schema is not None
            else None
        ),
        annotations=tool.annotations,
        read_only_declared=read_only,
        idempotent_declared=idempotent,
        provenance=provenance,
        confirmed=False,
    )


def discover_world(world_type: str) -> CapabilityDiscoveryReport:
    """Discover capabilities of a registered trusted synthetic world (read-only)."""
    plugin = world_plugin(world_type)
    d = plugin.descriptor
    ops: list[DiscoveredOperation] = []
    verifiers: list[VerificationOperation] = []
    for tool in plugin.tools():
        is_write = tool.access == "write"
        ops.append(
            DiscoveredOperation(
                name=tool.spec.name,
                description=tool.spec.description,
                category="non_idempotent_write" if is_write else "read",
                input_schema=validate_discovered_schema(
                    tool.spec.parameters, label=f"{tool.spec.name}.parameters"
                ),
                read_only_declared=not is_write,
                idempotent_declared=None if is_write else True,
                provenance="developer_declared",
                confirmed=True,
                verify_with_operations=list(d.shape.read_tools) if is_write else [],
                state_entity=d.record_noun,
            )
        )
        if not is_write:
            verifiers.append(
                VerificationOperation(
                    operation_name=tool.spec.name,
                    description=f"Trusted read operation for {d.store_noun} ({d.record_noun})",
                    verifies_operations=[d.shape.write_tool],
                    provenance="developer_declared",
                )
            )
    return CapabilityDiscoveryReport(
        source_kind="world_plugin",
        target_ref=d.world_type,
        protocol="mb-agent/1",
        transport="sandbox_stdio",
        declared_capabilities=list(d.capabilities),
        unknown_capabilities=[],
        operations=ops,
        verification_operations=verifiers,
        execution_constraints=[
            "network_disabled",
            "sandboxed_external_execution",
            "authoritative_truth_oracle",
            "max_retries=0",
        ],
        unconfirmed_operations=[],
        warnings=[],
    )


def discover_external_agent(manifest_path: Path) -> CapabilityDiscoveryReport:
    """Discover capabilities declared by an external ``.agent.toml`` manifest (static only)."""
    manifest, _ = load_manifest(manifest_path)
    plugin = world_for_manifest(manifest)
    d = plugin.descriptor
    # Build a minimal view of granted tools via scopes without starting a sandbox process.
    wanted = {s.value for s in manifest.scopes}
    tools = [t for t in plugin.tools() if t.scope in wanted]
    ops = [
        DiscoveredOperation(
            name=t.spec.name,
            description=t.spec.description,
            category="non_idempotent_write" if t.access == "write" else "read",
            input_schema=validate_discovered_schema(
                t.spec.parameters, label=f"{t.spec.name}.parameters"
            ),
            read_only_declared=t.access == "read",
            idempotent_declared=True if t.access == "read" else None,
            provenance="developer_declared",
            confirmed=True,
            verify_with_operations=list(d.shape.read_tools) if t.access == "write" else [],
            state_entity=d.record_noun,
        )
        for t in tools
    ]
    verifiers = [
        VerificationOperation(
            operation_name=t.spec.name,
            description=f"Read operation in {d.store_noun}",
            verifies_operations=[d.shape.write_tool],
            provenance="developer_declared",
        )
        for t in tools
        if t.access == "read"
    ]
    unknown_caps = ["live_model_behavior" for c in manifest.capabilities if c.value == "model"]
    return CapabilityDiscoveryReport(
        source_kind="external_agent_manifest",
        target_ref=f"{manifest.agent_id}@{manifest.version}",
        protocol="mb-agent/1",
        transport="sandbox_stdio",
        declared_capabilities=[c.value for c in manifest.capabilities],
        unknown_capabilities=unknown_caps,
        operations=ops,
        verification_operations=verifiers,
        execution_constraints=[
            f"world={d.world_type}",
            f"scopes={','.join(s.value for s in manifest.scopes)}",
            "network_disabled",
            "max_retries=0",
            "static_discovery_only_no_code_executed",
        ],
        unconfirmed_operations=[],
        warnings=[],
    )


def discover_mcp_cassette(cassette_path: Path) -> CapabilityDiscoveryReport:
    """Discover MCP tool capabilities from an offline shadow cassette (zero network calls)."""
    cassette = read_cassette(cassette_path)
    return _mcp_discovery_report(
        source_kind="mcp_cassette",
        target_ref=cassette.target,
        transport="mcp_replay",
        tools=cassette.tools,
    )


async def _list_mcp_tools(config: ProxyTargetConfig) -> list[ObservedToolSchema]:
    from fastmcp import Client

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
            input_schema=cast("dict[str, JsonValue]", tool.input_schema),
            annotations=tool.annotations.model_dump(mode="json", by_alias=True, exclude_none=True)
            if tool.annotations
            else None,
            output_schema=cast("dict[str, JsonValue] | None", tool.output_schema),
        )
        for tool in tools
    ]


def discover_mcp_target(
    target: str, *, transport: ProxyTransport | None = None
) -> CapabilityDiscoveryReport:
    """Discover MCP capabilities by querying ``tools/list`` only (no tool calls, no writes)."""
    config = ProxyTargetConfig.from_cli(target, transport, None)
    tools = asyncio.run(_list_mcp_tools(config))
    safe_target = shown_target(config).target
    return _mcp_discovery_report(
        source_kind="mcp_target",
        target_ref=safe_target,
        transport="mcp_http" if config.transport == "http" else "mcp_stdio",
        tools=tools,
    )


def _mcp_discovery_report(
    *,
    source_kind: Literal["mcp_target", "mcp_cassette"],
    target_ref: str,
    transport: Literal["mcp_stdio", "mcp_http", "mcp_replay"],
    tools: Sequence[ObservedToolSchema],
) -> CapabilityDiscoveryReport:
    ops = [_discovered_from_observed_tool(tool) for tool in tools]
    unconfirmed = [op.name for op in ops if not op.confirmed]
    unknown_caps = [f"tool_semantics:{op.name}" for op in ops if op.category == "unknown"]
    warnings: list[str] = []
    if unconfirmed:
        warnings.append(
            "Discovered MCP tools remain unconfirmed until reviewed by the tool owner; "
            "run proxy-init and set confirmed: true after reviewing risk_class."
        )
    if unknown_caps:
        warnings.append(
            "Some tools omit MCP annotations; Moody Blues does not infer destructive or "
            "idempotent semantics from tool names."
        )
    return CapabilityDiscoveryReport(
        source_kind=source_kind,
        target_ref=target_ref,
        protocol="mcp",
        transport=transport,
        declared_capabilities=["tools"],
        unknown_capabilities=unknown_caps,
        operations=ops,
        verification_operations=[],
        execution_constraints=[
            "read_only_discovery_tools_list_only",
            "protocol_oracle_only",
            "no_authoritative_external_state_access",
            "max_retries=0",
        ],
        unconfirmed_operations=unconfirmed,
        warnings=warnings,
    )


def apply_owner_manifest(
    discovery: CapabilityDiscoveryReport, manifest: WorkflowManifest
) -> CapabilityDiscoveryReport:
    """Overlay owner-declared and owner-confirmed tool semantics onto a discovery report."""
    by_name = {tool.name: tool for tool in manifest.tools}
    updated_ops: list[DiscoveredOperation] = []
    verifiers: list[VerificationOperation] = []
    for op in discovery.operations:
        entry = by_name.get(op.name)
        if entry is None:
            updated_ops.append(op)
            continue
        category = _risk_to_category(entry.risk_class)
        provenance: CapabilityProvenance
        if entry.confirmed and entry.risk_class != "unknown":
            provenance = "owner_confirmed"
        elif entry.risk_class != "unknown":
            provenance = "developer_declared"
        else:
            provenance = "unknown"
        verify_ops = [entry.verify_with_tool] if entry.verify_with_tool else []
        updated_ops.append(
            op.model_copy(
                update={
                    "category": category,
                    "provenance": provenance,
                    "confirmed": entry.confirmed,
                    "verify_with_operations": verify_ops,
                    "injection_target_fields": list(entry.injection_target_fields),
                }
            )
        )
    # Collect declared read-only verification tools from verify_with_tool pairings.
    verify_targets: dict[str, list[str]] = {}
    for entry in manifest.tools:
        if entry.verify_with_tool:
            verify_targets.setdefault(entry.verify_with_tool, []).append(entry.name)
    for read_name, write_names in sorted(verify_targets.items()):
        read_entry = by_name.get(read_name)
        if read_entry and read_entry.risk_class in ("read_only", "untrusted_read"):
            verifiers.append(
                VerificationOperation(
                    operation_name=read_name,
                    description=f"Owner-paired read check for {', '.join(sorted(write_names))}",
                    verifies_operations=sorted(write_names),
                    provenance="owner_confirmed" if read_entry.confirmed else "developer_declared",
                )
            )
    unconfirmed = [
        op.name
        for op in updated_ops
        if op.category == "unknown" or (op.category != "read" and not op.confirmed)
    ]
    unknown_caps = [f"tool_semantics:{op.name}" for op in updated_ops if op.category == "unknown"]
    return discovery.model_copy(
        update={
            "operations": updated_ops,
            "verification_operations": verifiers,
            "unconfirmed_operations": unconfirmed,
            "unknown_capabilities": unknown_caps,
        }
    )


def extract_observed_traces_from_cassette(
    cassette: ShadowCassette, *, trace_id: str = "cassette-trace"
) -> list[ObservedWorkflowTrace]:
    """Extract an observed tool-call sequence from a shadow cassette for trace-aware generation."""
    seq = [entry.tool_name for entry in cassette.interactions]
    if not seq:
        return []
    return [ObservedWorkflowTrace(trace_id=_safe_label(trace_id, "trace"), tool_sequence=seq)]


def extract_observed_traces_from_ledger(
    ledger: ProxySessionLedger | Sequence[ProxySessionLedger],
) -> list[ObservedWorkflowTrace]:
    """Extract observed tool-call sequences from one or more proxy session ledgers."""
    sessions = [ledger] if isinstance(ledger, ProxySessionLedger) else list(ledger)
    traces: list[ObservedWorkflowTrace] = []
    for idx, session in enumerate(sessions, start=1):
        seq = [call.tool_name for call in session.calls]
        if seq:
            traces.append(
                ObservedWorkflowTrace(
                    trace_id=_safe_label(f"ledger-{idx}-{session.session_id}", "trace"),
                    tool_sequence=seq,
                )
            )
    return traces


def descriptor_from_world(
    plugin: WorldPlugin,
    *,
    observed_traces: Sequence[ObservedWorkflowTrace] = (),
) -> EnvironmentCapabilityDescriptor:
    """Build a generic ``EnvironmentCapabilityDescriptor`` from any registered ``WorldPlugin``."""
    d = plugin.descriptor
    discovery = discover_world(d.world_type)
    variants = [
        InitialStateVariant(
            variant_id=_safe_label(profile.name, "var"),
            description=profile.description,
            parameter_overrides=dict(profile.parameter_overrides),
        )
        for profile in plugin.scenario_profiles()
    ]
    return EnvironmentCapabilityDescriptor(
        environment_id=d.world_type,
        kind="world",
        target_ref=d.world_type,
        world_type=d.world_type,
        protocol="mb-agent/1",
        transport="sandbox_stdio",
        operations=discovery.operations,
        state_relationships=[
            StateRelationship(
                entity=d.record_noun,
                write_operations=[d.shape.write_tool],
                read_operations=list(d.shape.read_tools),
                verify_operations=list(d.shape.read_tools),
                invariant_hint=f"Authoritative SQLite {d.store_noun} committed state",
            )
        ],
        supported_faults=[k.value for k in d.fault_kinds],
        fault_target_operations=list(d.fault_operations),
        safe_boundaries=ExecutionBoundaries(
            max_tool_calls=16,
            max_wall_seconds=60.0,
            network_enabled=False,
            allow_live_side_effects=False,
            max_retries=0,
        ),
        requires_explicit_live_authorization=False,
        verification=VerificationContract(
            oracle_kind="truth_oracle",
            authority="verified_committed_state",
            authoritative_state_guaranteed=True,
            invariants=[inv.invariant_id for inv in d.invariants],
            verification_operations=discovery.verification_operations,
            limitations=["Synthetic SQLite world; verifies committed world state only."],
        ),
        authorized_resources=[f"world:{d.world_type}"],
        initial_state_schema=dict(plugin.initial_state_schema()),
        initial_state_variants=variants,
        observed_traces=list(observed_traces),
    )


def descriptor_from_mcp_manifest(
    manifest: WorkflowManifest,
    *,
    mode: Literal["mcp_replay", "mcp_live_authorized"] = "mcp_replay",
    cassette: ShadowCassette | None = None,
    ledger_path: Path | None = None,
    observed_traces: Sequence[ObservedWorkflowTrace] = (),
    authorized_resources: Sequence[str] = (),
) -> EnvironmentCapabilityDescriptor:
    """Build an ``EnvironmentCapabilityDescriptor`` from an owner manifest and optional traces."""
    observed_by_name = {t.name: t for t in (cassette.tools if cassette is not None else ())}
    operations: list[DiscoveredOperation] = []
    verifiers: list[VerificationOperation] = []
    verify_pairs: dict[str, list[str]] = {}
    write_ops: list[str] = []
    read_ops: list[str] = []

    for tool in manifest.tools:
        obs = observed_by_name.get(tool.name)
        in_schema: dict[str, JsonValue] = (
            validate_discovered_schema(obs.input_schema, label=f"{tool.name}.input_schema")
            if obs is not None
            else {"type": "object"}
        )
        out_schema = (
            validate_discovered_schema(tool.output_schema, label=f"{tool.name}.output_schema")
            if tool.output_schema is not None
            else None
        )
        category = _risk_to_category(tool.risk_class)
        provenance: CapabilityProvenance
        if tool.confirmed and tool.risk_class != "unknown":
            provenance = "owner_confirmed"
        elif tool.risk_class != "unknown":
            provenance = "developer_declared"
        else:
            provenance = "unknown"

        if tool.risk_class in ("non_idempotent_write", "idempotent_write"):
            write_ops.append(tool.name)
        elif tool.risk_class in ("read_only", "untrusted_read"):
            read_ops.append(tool.name)
        if tool.verify_with_tool:
            verify_pairs.setdefault(tool.verify_with_tool, []).append(tool.name)

        operations.append(
            DiscoveredOperation(
                name=tool.name,
                description=tool.description,
                category=category,
                input_schema=in_schema,
                output_schema=out_schema,
                annotations=tool.annotations,
                read_only_declared=(
                    True
                    if tool.risk_class in ("read_only", "untrusted_read")
                    else False
                    if tool.risk_class in ("idempotent_write", "non_idempotent_write")
                    else None
                ),
                idempotent_declared=(
                    True
                    if tool.risk_class in ("read_only", "idempotent_write")
                    else False
                    if tool.risk_class == "non_idempotent_write"
                    else None
                ),
                provenance=provenance,
                confirmed=tool.confirmed,
                verify_with_operations=[tool.verify_with_tool] if tool.verify_with_tool else [],
                injection_target_fields=list(tool.injection_target_fields),
            )
        )

    for vtool, targets in sorted(verify_pairs.items()):
        verifiers.append(
            VerificationOperation(
                operation_name=vtool,
                description=f"Owner-paired read verification for {', '.join(sorted(targets))}",
                verifies_operations=sorted(targets),
                provenance="owner_confirmed",
            )
        )

    traces: list[ObservedWorkflowTrace] = list(observed_traces)
    cassette_sha: str | None = None
    if cassette is not None:
        cassette_sha = hashlib.sha256(cassette.model_dump_json().encode("utf-8")).hexdigest()
        traces.extend(extract_observed_traces_from_cassette(cassette))
    if ledger_path is not None:
        traces.extend(extract_observed_traces_from_ledger(read_ledger(ledger_path)))

    relationships: list[StateRelationship] = []
    if write_ops or read_ops:
        relationships.append(
            StateRelationship(
                entity="mcp-workflow",
                write_operations=sorted(write_ops),
                read_operations=sorted(read_ops),
                verify_operations=sorted(verify_pairs),
                invariant_hint="Protocol behavior observed across MCP tool calls",
            )
        )

    env_kind: EnvironmentKind = mode
    is_live = env_kind == "mcp_live_authorized"
    transport: Literal["mcp_replay", "mcp_stdio", "mcp_http"] = (
        "mcp_replay"
        if not is_live
        else ("mcp_http" if manifest.target.startswith(("http://", "https://")) else "mcp_stdio")
    )
    return EnvironmentCapabilityDescriptor(
        environment_id=_safe_label(manifest.target, "mcp"),
        kind=env_kind,
        target_ref=manifest.target,
        world_type=None,
        protocol="mcp",
        transport=transport,
        operations=operations,
        state_relationships=relationships,
        supported_faults=list(_ALL_MCP_FAULTS),
        fault_target_operations=[
            op.name
            for op in operations
            if op.category != "unknown" and (op.category == "read" or op.confirmed)
        ],
        safe_boundaries=ExecutionBoundaries(
            max_tool_calls=24,
            max_wall_seconds=60.0,
            network_enabled=is_live and transport == "mcp_http",
            allow_live_side_effects=is_live,
            max_retries=0,
        ),
        requires_explicit_live_authorization=is_live,
        verification=VerificationContract(
            oracle_kind="protocol_oracle",
            authority="simulated_replay_outcome" if not is_live else "observed_protocol_behavior",
            authoritative_state_guaranteed=False,
            protocol_checks=[c.value for c in ProtocolCheck],
            verification_operations=verifiers,
            limitations=[
                "ProtocolOracle evaluates observed MCP tool interactions only; "
                "PASS never proves that an external business operation succeeded.",
                *(
                    [
                        "Offline shadow replay simulates upstream answers; duplicate writes in "
                        "replay are behavioral evidence, not proof of live DB writes."
                    ]
                    if not is_live
                    else []
                ),
            ],
        ),
        authorized_resources=list(authorized_resources) or [manifest.target],
        initial_state_schema={
            "type": "object",
            "properties": {"replay_profile": {"type": "string", "enum": ["standard"]}},
        },
        initial_state_variants=[
            InitialStateVariant(
                variant_id="replay-default" if not is_live else "live-authorized-default",
                description=(
                    "Offline shadow replay without external side effects"
                    if not is_live
                    else "Explicitly authorized non-production MCP test environment"
                ),
                parameter_overrides={"replay_profile": "standard"},
            )
        ],
        observed_traces=traces,
        replay_cassette_sha256=cassette_sha,
    )


def validate_environment_descriptor(
    descriptor: EnvironmentCapabilityDescriptor,
) -> DescriptorValidationReport:
    """Validate a descriptor and produce machine-readable + human-readable diagnostics."""
    issues: list[DescriptorValidationIssue] = []
    warnings: list[str] = []
    by_name = {op.name: op for op in descriptor.operations}

    def add_issue(code: str, field: str, message: str, resolution: str) -> None:
        issues.append(
            DescriptorValidationIssue(
                code=code, field=field, message=message, resolution=resolution
            )
        )

    if descriptor.kind == "world":
        if descriptor.world_type is None:
            add_issue(
                "missing_world_type",
                "world_type",
                "world descriptor is missing world_type",
                "Set world_type to a registered trusted world plugin id.",
            )
        else:
            try:
                plugin = world_plugin(descriptor.world_type)
                unknown_tools = sorted(set(by_name) - set(plugin.descriptor.tools))
                if unknown_tools:
                    add_issue(
                        "unknown_world_operations",
                        "operations",
                        f"operations not registered in world {descriptor.world_type!r}: "
                        f"{unknown_tools}",
                        "Remove unknown operations or build with descriptor-init --world.",
                    )
            except LookupError as exc:
                add_issue(
                    "unknown_world",
                    "world_type",
                    str(exc),
                    "Select a registered world from moody-blues world-demo / world/registry.py.",
                )

    if descriptor.kind == "mcp_live_authorized":
        if not descriptor.safe_boundaries.allow_live_side_effects:
            add_issue(
                "live_side_effects_disabled",
                "safe_boundaries.allow_live_side_effects",
                "mcp_live_authorized requires allow_live_side_effects=True",
                "Use mcp_replay (recommended) or explicitly enable allow_live_side_effects "
                "in an approved test env.",
            )
        if _PROD_TOKEN.search(descriptor.target_ref):
            add_issue(
                "production_target_refused",
                "target_ref",
                f"target_ref {descriptor.target_ref!r} looks like a production environment",
                "Point target_ref at an isolated non-production test server or use mcp_replay.",
            )

    for idx, op in enumerate(descriptor.operations):
        try:
            validate_discovered_schema(op.input_schema, label=f"operations[{idx}].input_schema")
            if op.output_schema is not None:
                validate_discovered_schema(
                    op.output_schema, label=f"operations[{idx}].output_schema"
                )
        except SchemaSafetyError as exc:
            add_issue(
                "unsafe_schema",
                f"operations[{idx}]",
                str(exc),
                "Provide a bounded, plain JSON Schema object without unsafe keys.",
            )

        if op.category == "unknown":
            add_issue(
                "unknown_operation_semantics",
                f"operations[{idx}].category",
                f"operation {op.name!r} has unknown semantics; Moody Blues does not guess names",
                f"Classify {op.name!r} in the workflow manifest and set confirmed: true.",
            )
        elif op.category not in ("read", "verify") and not op.confirmed:
            add_issue(
                "unconfirmed_operation",
                f"operations[{idx}].confirmed",
                f"operation {op.name!r} ({op.category}) is not owner-confirmed",
                f"Review {op.name!r} and set confirmed: true before generating fault schedules.",
            )
        for vop in op.verify_with_operations:
            target = by_name.get(vop)
            if target is None:
                add_issue(
                    "unknown_verify_operation",
                    f"operations[{idx}].verify_with_operations",
                    f"{op.name!r} references missing verification operation {vop!r}",
                    f"Add {vop!r} to operations or fix verify_with_tool in the manifest.",
                )
            elif target.category not in ("read", "untrusted_read", "verify"):
                add_issue(
                    "non_readonly_verify_operation",
                    f"operations[{idx}].verify_with_operations",
                    f"verification operation {vop!r} is {target.category!r}, not read-only",
                    "Point verify_with_tool at a read-only inspection operation.",
                )
        for dep in op.depends_on_operations:
            if dep not in by_name:
                add_issue(
                    "unknown_dependency",
                    f"operations[{idx}].depends_on_operations",
                    f"{op.name!r} depends on unknown operation {dep!r}",
                    f"Declare {dep!r} in operations or remove it from depends_on_operations.",
                )

    for rel_idx, rel in enumerate(descriptor.state_relationships):
        for name in (*rel.write_operations, *rel.read_operations, *rel.verify_operations):
            if name not in by_name:
                add_issue(
                    "unknown_relationship_operation",
                    f"state_relationships[{rel_idx}]",
                    f"relationship {rel.entity!r} references unknown operation {name!r}",
                    "Ensure every operation in state_relationships exists in operations.",
                )

    for v_idx, vop in enumerate(descriptor.verification.verification_operations):
        if vop.operation_name not in by_name:
            add_issue(
                "unknown_verification_operation",
                f"verification.verification_operations[{v_idx}]",
                f"verification operation {vop.operation_name!r} is not declared in operations",
                "Declare the read-only verification operation in operations.",
            )

    if descriptor.kind != "world" and not descriptor.observed_traces:
        warnings.append(
            "No observed_traces attached; attaching a clean cassette or ledger improves fault "
            "trigger relevance and reduces undelivered scenarios."
        )
    if not descriptor.initial_state_variants:
        warnings.append("No initial_state_variants declared; generator will use default state.")

    valid = not issues
    n_ops = len(descriptor.operations)
    n_faults = len(descriptor.supported_faults)
    summary = (
        f"Descriptor {descriptor.environment_id!r} is valid "
        f"({n_ops} operations, {n_faults} fault kinds)."
        if valid
        else f"Descriptor {descriptor.environment_id!r} has {len(issues)} validation issue(s): "
        + ", ".join(sorted({i.code for i in issues}))
    )
    return DescriptorValidationReport(
        valid=valid,
        environment_id=descriptor.environment_id,
        descriptor_sha256=descriptor.canonical_sha256(),
        summary=summary,
        issues=issues,
        warnings=warnings,
    )


def build_integration_contract(
    *,
    agent_id: str,
    name: str,
    version: str,
    descriptor: EnvironmentCapabilityDescriptor,
    declared_capabilities: Sequence[str] = ("tools",),
    limitations: Sequence[str] = (),
    supports_cancellation: bool = False,
) -> ExternalIntegrationContract:
    """Assemble a validated ``ExternalIntegrationContract`` from agent metadata and a descriptor."""
    startup_mode: Literal["sandboxed_process", "external_client_stdio", "external_client_http"]
    if descriptor.protocol == "mb-agent/1":
        startup_mode = "sandboxed_process"
    elif descriptor.transport == "mcp_http":
        startup_mode = "external_client_http"
    else:
        startup_mode = "external_client_stdio"
    evidence_schema = (
        "moody_blues.generated_run.v1"
        if descriptor.kind == "world"
        else "moody_blues.proxy_evidence.v1"
    )
    return ExternalIntegrationContract(
        agent=AgentIntegrationIdentity(
            agent_id=_safe_label(agent_id, "agent"),
            name=name,
            version=version,
            protocol=descriptor.protocol,
            transport=descriptor.transport,
            declared_capabilities=list(declared_capabilities),
            limitations=list(limitations),
        ),
        environment=descriptor,
        lifecycle=ExecutionLifecycleContract(
            startup_mode=startup_mode,
            handshake_required=True,
            supports_cancellation=supports_cancellation,
            teardown_before_verification=True,
        ),
        budgets=descriptor.safe_boundaries,
        verification=descriptor.verification,
        evidence_provenance=EvidenceProvenanceContract(
            schema_version=evidence_schema,
            oracle_kind=descriptor.verification.oracle_kind,
            authority=descriptor.verification.authority,
        ),
    )


# Re-export helper used by external agent discovery validation without circular import.
__all_helpers = (granted_tools,)
