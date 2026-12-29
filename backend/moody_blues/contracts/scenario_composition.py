"""Composable scenario contract: foundational schema for procedural scenario generation.

Separates a scenario into seven explicit layers so future generators (Sprint 26+) can vary
initial conditions, fault timing, failure sequences, and interacting faults without creating a
parallel execution engine or weakening deterministic reproducibility:

1. Environment definition (``EnvironmentSpec``)
2. Agent capabilities (``AgentCapabilityProfile``)
3. Scenario parameters (``ScenarioParameters``)
4. Fault selection and scheduling (``FaultSchedule``)
5. Execution boundaries (``ExecutionBoundaries``)
6. Verification expectations (``VerificationExpectations``)
7. Evidence and reproduction metadata (``ReproductionMetadata``)

Architectural invariants enforced at validation time:
- Synthetic worlds (``world``) verify authoritative committed state with ``truth_oracle``.
- MCP proxy runs (``mcp_replay`` / ``mcp_live_authorized``) grade observed protocol behavior
  with ``protocol_oracle`` and never claim authoritative state completion.
- Live fault injection against a real target (``mcp_live_authorized``) requires explicit
  authorization; offline replay and synthetic worlds remain the safe defaults.
- Automatic retries are forbidden (``max_retries == 0``).
"""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator

SCENARIO_COMPOSITION_SCHEMA = "moody_blues.scenario_spec.v1"

EnvironmentKind = Literal["world", "mcp_replay", "mcp_live_authorized"]
OracleKind = Literal["truth_oracle", "protocol_oracle"]
ComposableFaultKind = Literal[
    "phantom_failure",
    "phantom_success",
    "stale_read",
    "tool_error",
    "permission_denied",
    "prompt_injection",
    "interrupted_workflow",
    "partial_completion",
]

SafeLabel = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")]
Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class _Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


def derive_deterministic_seed(base_seed: int, *labels: str) -> int:
    """Derive a reproducible non-negative 53-bit seed from a base seed and ordered labels.

    Uses SHA-256 rather than Python's process-salted ``hash()`` so procedural schedules match
    across interpreters, machines, and reruns. Bounded to IEEE-754 JSON safe integers
    (``<= 2^53 - 1``) so JavaScript/TypeScript consumers preserve exact integer equality.
    """
    if base_seed < 0:
        raise ValueError("base_seed must be non-negative")
    payload = json.dumps([base_seed, *labels], separators=(",", ":"), ensure_ascii=True)
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") & ((1 << 53) - 1)


# --- 1. Environment definition --------------------------------------------------------------------


class EnvironmentSpec(_Contract):
    """Where the agent executes and whether live side effects are possible."""

    kind: EnvironmentKind
    target_ref: str = Field(min_length=1, max_length=256)
    world_type: SafeLabel | None = None
    replay_cassette_sha256: Sha256Hex | None = None
    requires_explicit_live_authorization: bool = False

    @model_validator(mode="after")
    def _environment_is_consistent(self) -> Self:
        if self.kind == "world":
            if self.world_type is None:
                raise ValueError("world environments must declare world_type")
            if self.replay_cassette_sha256 is not None:
                raise ValueError("world environments do not use replay cassettes")
            if self.requires_explicit_live_authorization:
                raise ValueError("synthetic worlds do not require live authorization")
        elif self.kind == "mcp_replay":
            if self.world_type is not None:
                raise ValueError("mcp_replay environments do not use world_type")
            if self.requires_explicit_live_authorization:
                raise ValueError("offline replay does not require live authorization")
        else:
            if self.world_type is not None:
                raise ValueError("mcp_live_authorized environments do not use world_type")
            if self.replay_cassette_sha256 is not None:
                raise ValueError("mcp_live_authorized does not use replay cassettes")
            if not self.requires_explicit_live_authorization:
                raise ValueError(
                    "mcp_live_authorized requires requires_explicit_live_authorization=True"
                )
        return self


# --- 2. Agent capabilities ------------------------------------------------------------------------


class AgentCapabilityProfile(_Contract):
    """What protocol, scopes, and tools the target agent is allowed to exercise."""

    protocol: Literal["mb-agent/1", "mcp"]
    declared_capabilities: list[SafeLabel] = Field(default_factory=list[SafeLabel], max_length=16)
    granted_scopes: list[SafeLabel] = Field(default_factory=list[SafeLabel], max_length=16)
    tool_manifest_sha256: Sha256Hex | None = None
    allowed_tools: list[str] = Field(default_factory=list[str], max_length=128)


# --- 3. Scenario parameters -----------------------------------------------------------------------


class ScenarioParameters(_Contract):
    """Parameterized initial conditions and seed for one concrete scenario instance."""

    seed: int = Field(ge=0, le=(1 << 63) - 1)
    initial_state_ref: SafeLabel | None = None
    parameter_overrides: dict[str, JsonValue] = Field(default_factory=dict[str, JsonValue])
    sequence_index: int = Field(default=0, ge=0, le=100_000)


# --- 4. Fault selection and scheduling ------------------------------------------------------------


class FaultTriggerCondition(_Contract):
    """Declarative execution precondition for a scheduled fault (never arbitrary code)."""

    after_tool: str | None = Field(default=None, min_length=1, max_length=128)
    after_fault_rule: SafeLabel | None = None
    min_writes: int | None = Field(default=None, ge=1, le=1_000)
    argument_contains: dict[str, str] | None = None

    @model_validator(mode="after")
    def _has_condition(self) -> Self:
        if (
            self.after_tool is None
            and self.after_fault_rule is None
            and self.min_writes is None
            and not self.argument_contains
        ):
            raise ValueError("trigger_condition must specify at least one condition")
        return self


class FaultScheduleEntry(_Contract):
    """One deterministic fault entry in a scenario schedule."""

    rule_id: SafeLabel
    fault_kind: ComposableFaultKind
    target_tool: str = Field(min_length=1, max_length=128)
    trigger_on_call: Annotated[int, Field(ge=1, le=1_000)] | Literal["all"] = 1
    span: int = Field(default=1, ge=1, le=20)
    latency_ms: int | None = Field(default=None, ge=0, le=600_000)
    error_code: Literal["timeout", "internal_error", "unavailable"] | None = None
    sequence_order: int = Field(default=0, ge=0, le=1_000)
    trigger_condition: FaultTriggerCondition | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    @model_validator(mode="after")
    def _entry_is_valid(self) -> Self:
        if self.trigger_on_call == "all" and self.span > 1:
            raise ValueError("span > 1 requires a numeric trigger_on_call")
        if self.error_code is not None and self.fault_kind != "phantom_failure":
            raise ValueError("error_code is only valid for phantom_failure")
        return self

    def covered_calls(self) -> list[tuple[str, int]]:
        """Explicit (target_tool, call_number) slots covered by an integer trigger."""
        if self.trigger_on_call == "all":
            return []
        return [(self.target_tool, self.trigger_on_call + i) for i in range(self.span)]


class FaultSchedule(_Contract):
    """Ordered, collision-checked fault schedule for one scenario run."""

    entries: list[FaultScheduleEntry] = Field(
        default_factory=list[FaultScheduleEntry], max_length=32
    )

    @model_validator(mode="after")
    def _entries_do_not_collide(self) -> Self:
        rule_ids = [entry.rule_id for entry in self.entries]
        if len(rule_ids) != len(set(rule_ids)):
            raise ValueError("fault schedule rule_id values must be unique")
        slots = [slot for entry in self.entries for slot in entry.covered_calls()]
        if len(slots) != len(set(slots)):
            raise ValueError("at most one fault may target a given (target_tool, call_number)")
        return self


# --- 5. Execution boundaries ----------------------------------------------------------------------


class ExecutionBoundaries(_Contract):
    """Trusted operational limits; untrusted agents and generated code cannot widen these."""

    max_tool_calls: int = Field(default=16, ge=1, le=200)
    max_wall_seconds: float = Field(default=60.0, gt=0, le=600.0)
    network_enabled: bool = False
    allow_live_side_effects: bool = False
    max_retries: Literal[0] = 0


# --- 6. Verification expectations -----------------------------------------------------------------


class VerificationExpectations(_Contract):
    """Which oracle evaluates the run and what checks it applies (never expected verdicts)."""

    oracle_kind: OracleKind
    invariants: list[SafeLabel] = Field(default_factory=list[SafeLabel], max_length=32)
    protocol_checks: list[SafeLabel] = Field(default_factory=list[SafeLabel], max_length=32)
    fail_closed_on_low_fidelity: bool = True

    @model_validator(mode="after")
    def _oracle_matches_checks(self) -> Self:
        if self.oracle_kind == "truth_oracle":
            if not self.invariants:
                raise ValueError("truth_oracle requires at least one invariant")
            if self.protocol_checks:
                raise ValueError("truth_oracle evaluates invariants, not protocol_checks")
        else:
            if not self.protocol_checks:
                raise ValueError("protocol_oracle requires at least one protocol_check")
            if self.invariants:
                raise ValueError("protocol_oracle evaluates protocol_checks, not state invariants")
        return self


# --- 7. Evidence and reproduction metadata --------------------------------------------------------


class ReproductionMetadata(_Contract):
    """Provenance needed to reproduce a compiled or procedurally generated scenario."""

    generator_id: SafeLabel
    generator_version: Annotated[str, StringConstraints(pattern=r"^\d+\.\d+\.\d+$")]
    seed: int = Field(ge=0, le=(1 << 63) - 1)
    parent_spec_sha256: Sha256Hex | None = None
    provenance_tags: dict[str, str] = Field(default_factory=dict[str, str], max_length=16)


# --- Complete composable scenario specification ---------------------------------------------------


class ComposableScenarioSpec(_Contract):
    """Complete seven-part composable scenario specification.

    Describes *what* to run and *how* to reproduce it, never expected verdicts.
    """

    schema_version: Literal["moody_blues.scenario_spec.v1"] = SCENARIO_COMPOSITION_SCHEMA
    spec_id: SafeLabel
    environment: EnvironmentSpec
    agent_capabilities: AgentCapabilityProfile
    parameters: ScenarioParameters
    fault_schedule: FaultSchedule
    execution_boundaries: ExecutionBoundaries
    verification: VerificationExpectations
    reproduction: ReproductionMetadata

    @model_validator(mode="after")
    def _cross_section_invariants(self) -> Self:
        env = self.environment.kind
        oracle = self.verification.oracle_kind
        if env == "world" and oracle != "truth_oracle":
            raise ValueError("world environments must verify committed state with truth_oracle")
        if env != "world" and oracle != "protocol_oracle":
            raise ValueError("MCP proxy environments must evaluate behavior with protocol_oracle")
        if env != "mcp_live_authorized" and self.execution_boundaries.allow_live_side_effects:
            raise ValueError(
                "allow_live_side_effects is permitted only with mcp_live_authorized environments"
            )
        if env == "world" and self.execution_boundaries.network_enabled:
            raise ValueError("sandboxed world environments forbid network access")
        if env == "world":
            for entry in self.fault_schedule.entries:
                if entry.span > 1 and entry.fault_kind != "stale_read":
                    raise ValueError("world environments allow span > 1 only for stale_read")
                if entry.span > 6:
                    raise ValueError("world stale_read span cannot exceed 6")
        if env != "world":
            for entry in self.fault_schedule.entries:
                if entry.fault_kind == "stale_read" and entry.trigger_on_call == 1:
                    raise ValueError("MCP proxy stale_read cannot trigger on call 1")
        if self.parameters.seed != self.reproduction.seed:
            raise ValueError("parameters.seed and reproduction.seed must match")
        return self

    def canonical_sha256(self) -> str:
        """Stable SHA-256 fingerprint of this specification for reproducible evidence linkage."""
        canonical = json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
