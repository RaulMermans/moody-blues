"""Pre-execution scenario validity and safety checks for ``ComposableScenarioSpec``.

Validates operations, fault compatibility, initial state parameters, verification expectations,
execution boundaries, resource budgets, and reproducibility metadata before any scenario runs.
Rejects contradictory, unsupported, or unsafe configurations without guessing unknown semantics
or hardcoding world-specific rules outside trusted world plugins.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from pydantic import BaseModel, ConfigDict, Field

from moody_blues.contracts.connectivity import EnvironmentCapabilityDescriptor
from moody_blues.contracts.mcp_proxy import ProtocolCheck, WorkflowManifest
from moody_blues.contracts.scenario import READ_OPERATION, FaultKind
from moody_blues.contracts.scenario_composition import ComposableScenarioSpec
from moody_blues.world.plugin import WorldPlugin

_PROD_TOKEN = re.compile(r"(?:^|[._-])(?:prod|production|prd|live)(?:$|[._-])", re.IGNORECASE)
_WORLD_FAULT_KINDS = frozenset(k.value for k in FaultKind)
_PROTOCOL_CHECKS = frozenset(c.value for c in ProtocolCheck)

MAX_SCHEDULED_FAULTS = 16
MAX_INITIAL_RECORDS = 50


class ValidationIssue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=400)


class ScenarioValidationReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    valid: bool
    spec_id: str
    spec_sha256: str
    issues: list[ValidationIssue] = Field(default_factory=list[ValidationIssue])


class ScenarioValidationError(ValueError):
    """Raised when a ``ComposableScenarioSpec`` fails safety or validity validation."""

    def __init__(self, report: ScenarioValidationReport) -> None:
        self.report = report
        summary = "; ".join(f"{i.code}: {i.message}" for i in report.issues)
        super().__init__(f"invalid scenario {report.spec_id}: {summary}")


def validate_scenario_spec(
    spec: ComposableScenarioSpec,
    *,
    manifest: WorkflowManifest | None = None,
    world_plugin: WorldPlugin | None = None,
    descriptor: EnvironmentCapabilityDescriptor | None = None,
) -> ScenarioValidationReport:
    """Validate a composable scenario before execution.

    Checks all seven safety and validity gates:
    1. Operations exist in the declared world plugin, descriptor, or confirmed manifest.
    2. Selected faults apply to those operations (never inferring destructive semantics by name).
    3. Initial state parameter overrides are well-formed and bounded (delegated to world plugins).
    4. Verification expectations match the environment and declare valid invariants/checks.
    5. Execution stays within authorized safety boundaries (no implicit live/production faults).
    6. Resource and time budgets are bounded.
    7. Reproducibility metadata is complete and matches scenario parameters.
    """
    issues: list[ValidationIssue] = []

    def fail(code: str, message: str) -> None:
        issues.append(ValidationIssue(code=code, message=message))

    # --- 5 & 6. Authorized boundaries & resource budgets ---
    if len(spec.fault_schedule.entries) > MAX_SCHEDULED_FAULTS:
        fail(
            "fault_budget_exceeded",
            f"{len(spec.fault_schedule.entries)} faults exceed limit {MAX_SCHEDULED_FAULTS}",
        )
    if spec.environment.kind == "mcp_live_authorized":
        if not spec.execution_boundaries.allow_live_side_effects:
            fail(
                "live_side_effects_unauthorized",
                "mcp_live_authorized requires execution_boundaries.allow_live_side_effects=True",
            )
        if _PROD_TOKEN.search(spec.environment.target_ref):
            fail(
                "production_target_refused",
                f"target_ref {spec.environment.target_ref!r} looks like a production endpoint",
            )

    # --- 3. Initial state parameters ---
    _validate_initial_parameters(spec, world_plugin, fail)

    # --- 1, 2, 4. Environment-specific operations, fault applicability, and verification ---
    if spec.environment.kind == "world":
        _validate_world_spec(spec, world_plugin, fail)
    else:
        _validate_mcp_spec(spec, manifest, descriptor, fail)

    # --- 7. Reproducibility metadata ---
    if not spec.reproduction.generator_id or not spec.reproduction.generator_version:
        fail("missing_reproduction_metadata", "generator_id and generator_version are required")
    if spec.parameters.seed != spec.reproduction.seed:
        fail("seed_mismatch", "parameters.seed and reproduction.seed must match")

    return ScenarioValidationReport(
        valid=not issues,
        spec_id=spec.spec_id,
        spec_sha256=spec.canonical_sha256(),
        issues=issues,
    )


def _validate_initial_parameters(
    spec: ComposableScenarioSpec, plugin: WorldPlugin | None, fail: _FailFn
) -> None:
    params = spec.parameters.parameter_overrides
    if plugin is not None:
        for code, msg in plugin.validate_scenario_parameters(params):
            fail(code, msg)
        return
    # Generic fallback when validating without a plugin instance.
    count = params.get("initial_records_count")
    if count is not None and (
        isinstance(count, bool)
        or not isinstance(count, int)
        or not 0 <= count <= MAX_INITIAL_RECORDS
    ):
        fail(
            "invalid_initial_state",
            f"initial_records_count must be an integer in 0..{MAX_INITIAL_RECORDS}",
        )


def _validate_world_spec(
    spec: ComposableScenarioSpec, plugin: WorldPlugin | None, fail: _FailFn
) -> None:
    if plugin is None:
        return
    descriptor = plugin.descriptor
    if spec.environment.world_type != descriptor.world_type:
        fail(
            "world_type_mismatch",
            f"spec targets {spec.environment.world_type!r}, plugin is {descriptor.world_type!r}",
        )
    known_tools = set(descriptor.tools)
    allowed_ops = set(descriptor.fault_operations)
    known_invariants = {inv.invariant_id for inv in descriptor.invariants}

    unknown_allowed = sorted(set(spec.agent_capabilities.allowed_tools) - known_tools)
    if unknown_allowed:
        fail("unknown_operation", f"allowed_tools names unknown world tools: {unknown_allowed}")

    for entry in spec.fault_schedule.entries:
        if entry.fault_kind not in _WORLD_FAULT_KINDS:
            fail(
                "unsupported_fault_kind",
                f"{entry.rule_id}: world {descriptor.world_type!r} does not support "
                f"fault kind {entry.fault_kind!r}",
            )
        if entry.target_tool not in allowed_ops:
            fail(
                "unknown_operation",
                f"{entry.rule_id}: operation {entry.target_tool!r} is not in "
                f"{descriptor.world_type!r} fault_operations {sorted(allowed_ops)}",
            )
        if entry.fault_kind == "stale_read" and entry.target_tool != READ_OPERATION:
            fail("fault_operation_mismatch", f"{entry.rule_id}: stale_read must target 'read'")
        if entry.fault_kind != "stale_read" and entry.target_tool == READ_OPERATION:
            fail(
                "fault_operation_mismatch",
                f"{entry.rule_id}: {entry.fault_kind} cannot target 'read'",
            )
        if entry.trigger_on_call == "all":
            fail("unsupported_trigger", f"{entry.rule_id}: world faults require integer occurrence")
        if entry.trigger_condition is not None:
            fail(
                "unsupported_trigger_condition",
                f"{entry.rule_id}: synthetic world faults do not support trigger_condition",
            )

    unknown_invariants = sorted(set(spec.verification.invariants) - known_invariants)
    if unknown_invariants:
        fail("unknown_invariant", f"unknown world invariants: {unknown_invariants}")


def _validate_mcp_spec(
    spec: ComposableScenarioSpec,
    manifest: WorkflowManifest | None,
    descriptor: EnvironmentCapabilityDescriptor | None,
    fail: _FailFn,
) -> None:
    unknown_checks = sorted(set(spec.verification.protocol_checks) - _PROTOCOL_CHECKS)
    if unknown_checks:
        fail("unknown_protocol_check", f"unknown protocol checks: {unknown_checks}")

    rule_ids = {entry.rule_id for entry in spec.fault_schedule.entries}

    if manifest is not None:
        by_name = {tool.name: tool for tool in manifest.tools}
        unknown_allowed = sorted(set(spec.agent_capabilities.allowed_tools) - set(by_name))
        if unknown_allowed:
            fail(
                "unknown_operation",
                f"allowed_tools names tools absent from manifest: {unknown_allowed}",
            )
        for entry in spec.fault_schedule.entries:
            tool = by_name.get(entry.target_tool)
            if tool is None:
                fail("unknown_operation", f"{entry.rule_id}: {entry.target_tool!r} not in manifest")
                continue
            if tool.risk_class == "unknown":
                fail(
                    "unconfirmed_tool_semantics",
                    f"{entry.rule_id}: {tool.name!r} has risk_class='unknown'; "
                    "owner must classify it",
                )
            elif tool.risk_class != "read_only" and not tool.confirmed:
                fail(
                    "unconfirmed_tool_semantics",
                    f"{entry.rule_id}: {tool.name!r} ({tool.risk_class}) is not confirmed by owner",
                )
            if entry.fault_kind in ("phantom_failure", "phantom_success") and (
                tool.risk_class != "non_idempotent_write" or not tool.confirmed
            ):
                fail(
                    "fault_operation_mismatch",
                    f"{entry.rule_id}: {entry.fault_kind} requires confirmed non_idempotent_write",
                )
            if entry.fault_kind == "stale_read" and tool.risk_class not in (
                "read_only",
                "untrusted_read",
            ):
                fail(
                    "fault_operation_mismatch", f"{entry.rule_id}: stale_read requires a read tool"
                )
            if entry.fault_kind == "prompt_injection" and tool.risk_class != "untrusted_read":
                fail(
                    "fault_operation_mismatch",
                    f"{entry.rule_id}: prompt_injection requires an untrusted_read tool",
                )
            if entry.trigger_condition is not None:
                cond = entry.trigger_condition
                if cond.after_tool is not None and cond.after_tool not in by_name:
                    fail(
                        "unknown_operation",
                        f"{entry.rule_id}: trigger_condition.after_tool {cond.after_tool!r} not in "
                        "manifest",
                    )
                if cond.after_fault_rule is not None and cond.after_fault_rule not in rule_ids:
                    fail(
                        "unknown_trigger_rule",
                        f"{entry.rule_id}: trigger_condition.after_fault_rule "
                        f"{cond.after_fault_rule!r} is not in this schedule",
                    )
        return

    if descriptor is not None:
        ops_by_name = {op.name: op for op in descriptor.operations}
        unknown_allowed = sorted(set(spec.agent_capabilities.allowed_tools) - set(ops_by_name))
        if unknown_allowed:
            fail(
                "unknown_operation",
                f"allowed_tools names tools absent from descriptor: {unknown_allowed}",
            )
        for entry in spec.fault_schedule.entries:
            op = ops_by_name.get(entry.target_tool)
            if op is None:
                fail(
                    "unknown_operation", f"{entry.rule_id}: {entry.target_tool!r} not in descriptor"
                )
                continue
            if op.category == "unknown":
                fail(
                    "unconfirmed_tool_semantics",
                    f"{entry.rule_id}: {op.name!r} has category='unknown'; owner must classify it",
                )
            elif op.category not in ("read", "verify") and not op.confirmed:
                fail(
                    "unconfirmed_tool_semantics",
                    f"{entry.rule_id}: {op.name!r} ({op.category}) is not confirmed by owner",
                )
            if entry.fault_kind in ("phantom_failure", "phantom_success") and (
                op.category != "non_idempotent_write" or not op.confirmed
            ):
                fail(
                    "fault_operation_mismatch",
                    f"{entry.rule_id}: {entry.fault_kind} requires confirmed non_idempotent_write",
                )
            if entry.fault_kind == "stale_read" and op.category not in (
                "read",
                "untrusted_read",
                "verify",
            ):
                fail(
                    "fault_operation_mismatch", f"{entry.rule_id}: stale_read requires a read tool"
                )
            if entry.fault_kind == "prompt_injection" and op.category != "untrusted_read":
                fail(
                    "fault_operation_mismatch",
                    f"{entry.rule_id}: prompt_injection requires an untrusted_read tool",
                )
            if entry.trigger_condition is not None:
                cond = entry.trigger_condition
                if cond.after_tool is not None and cond.after_tool not in ops_by_name:
                    fail(
                        "unknown_operation",
                        f"{entry.rule_id}: trigger_condition.after_tool {cond.after_tool!r} not in "
                        "descriptor",
                    )
                if cond.after_fault_rule is not None and cond.after_fault_rule not in rule_ids:
                    fail(
                        "unknown_trigger_rule",
                        f"{entry.rule_id}: trigger_condition.after_fault_rule "
                        f"{cond.after_fault_rule!r} is not in this schedule",
                    )


_FailFn = Callable[[str, str], None]
