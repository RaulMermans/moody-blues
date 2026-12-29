"""Versioned public contracts for universal connectivity, discovery, and environment descriptors.

Provides framework-neutral, application-agnostic schemas for:
- External integration contracts (``moody_blues.integration_contract.v1``)
- Capability discovery reports (``moody_blues.discovery.v1``)
- Reusable environment capability descriptors (``moody_blues.environment_descriptor.v1``)
- Authoritative verification contracts distinguishing committed state, protocol behavior,
  owner assertions, agent claims, simulated replay outcomes, and insufficient evidence.

Security invariants:
- Discovered schemas and manifests are untrusted data, never executable code.
- Operation semantics are never inferred solely from tool names.
- Untrusted agents cannot select their own verification outcome or widen execution limits.
"""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator

from moody_blues.contracts.scenario_composition import (
    ComposableFaultKind,
    EnvironmentKind,
    ExecutionBoundaries,
    OracleKind,
    SafeLabel,
    Sha256Hex,
)

INTEGRATION_CONTRACT_SCHEMA = "moody_blues.integration_contract.v1"
DISCOVERY_REPORT_SCHEMA = "moody_blues.discovery.v1"
ENVIRONMENT_DESCRIPTOR_SCHEMA = "moody_blues.environment_descriptor.v1"

CapabilityProvenance = Literal[
    "auto_discovered",
    "developer_declared",
    "owner_confirmed",
    "runtime_observed",
    "unknown",
]

OperationCategory = Literal[
    "read",
    "idempotent_write",
    "non_idempotent_write",
    "untrusted_read",
    "verify",
    "unknown",
]

VerificationAuthority = Literal[
    "verified_committed_state",
    "observed_protocol_behavior",
    "owner_assertion",
    "agent_claim",
    "simulated_replay_outcome",
    "insufficient_evidence",
]

ConnectionProtocol = Literal["mb-agent/1", "mcp"]
TransportKind = Literal["sandbox_stdio", "mcp_stdio", "mcp_http", "mcp_replay"]

SemVer = Annotated[str, StringConstraints(pattern=r"^\d+\.\d+\.\d+$")]


class _Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


# --- Verification contracts (Section 13) ----------------------------------------------------------


class VerificationOperation(_Contract):
    """A trusted, read-only verification operation declared by an environment or owner.

    Untrusted agents cannot declare, select, or alter verification operations.
    """

    operation_name: str = Field(min_length=1, max_length=128)
    description: str = Field(min_length=1, max_length=300)
    read_only: Literal[True] = True
    verifies_operations: list[str] = Field(default_factory=list[str], max_length=32)
    provenance: Literal["developer_declared", "owner_confirmed"] = "owner_confirmed"


class VerificationContract(_Contract):
    """Explicit verification expectations and authority boundaries for an environment."""

    oracle_kind: OracleKind
    authority: VerificationAuthority
    authoritative_state_guaranteed: bool = False
    invariants: list[SafeLabel] = Field(default_factory=list[SafeLabel], max_length=32)
    protocol_checks: list[SafeLabel] = Field(default_factory=list[SafeLabel], max_length=32)
    verification_operations: list[VerificationOperation] = Field(
        default_factory=list[VerificationOperation], max_length=16
    )
    agent_cannot_override: Literal[True] = True
    limitations: list[str] = Field(default_factory=list[str], max_length=16)

    @model_validator(mode="after")
    def _authority_matches_oracle(self) -> Self:
        if self.oracle_kind == "truth_oracle":
            if self.authority != "verified_committed_state":
                raise ValueError("truth_oracle must use verified_committed_state authority")
            if not self.authoritative_state_guaranteed:
                raise ValueError("truth_oracle guarantees authoritative_state_guaranteed=True")
            if not self.invariants:
                raise ValueError("truth_oracle requires at least one invariant")
            if self.protocol_checks:
                raise ValueError("truth_oracle evaluates invariants, not protocol_checks")
        else:
            if self.authoritative_state_guaranteed:
                raise ValueError("protocol_oracle cannot claim authoritative_state_guaranteed=True")
            if self.authority == "verified_committed_state":
                raise ValueError("protocol_oracle cannot claim verified_committed_state authority")
            if not self.protocol_checks:
                raise ValueError("protocol_oracle requires at least one protocol_check")
            if self.invariants:
                raise ValueError("protocol_oracle evaluates protocol_checks, not state invariants")
        return self


# --- Operations & capabilities (Sections 3 & 4) ---------------------------------------------------


class DiscoveredOperation(_Contract):
    """One discovered or declared tool/operation with explicit provenance."""

    name: str = Field(min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=1_000)
    category: OperationCategory = "unknown"
    input_schema: dict[str, JsonValue] = Field(default_factory=dict[str, JsonValue])
    output_schema: dict[str, JsonValue] | None = None
    annotations: dict[str, JsonValue] | None = None
    read_only_declared: bool | None = None
    idempotent_declared: bool | None = None
    provenance: CapabilityProvenance = "unknown"
    confirmed: bool = False
    verify_with_operations: list[str] = Field(default_factory=list[str], max_length=16)
    depends_on_operations: list[str] = Field(default_factory=list[str], max_length=16)
    state_entity: SafeLabel | None = None
    injection_target_fields: list[str] = Field(default_factory=list[str], max_length=32)


class CapabilityDiscoveryReport(_Contract):
    """Read-only capability discovery output distinguishing discovered vs confirmed facts."""

    schema_version: Literal["moody_blues.discovery.v1"] = DISCOVERY_REPORT_SCHEMA
    source_kind: Literal["world_plugin", "external_agent_manifest", "mcp_target", "mcp_cassette"]
    target_ref: str = Field(min_length=1, max_length=256)
    protocol: ConnectionProtocol
    transport: TransportKind
    protocol_compatible: bool = True
    declared_capabilities: list[SafeLabel] = Field(default_factory=list[SafeLabel], max_length=16)
    unknown_capabilities: list[str] = Field(default_factory=list[str], max_length=32)
    operations: list[DiscoveredOperation] = Field(default_factory=list[DiscoveredOperation])
    verification_operations: list[VerificationOperation] = Field(
        default_factory=list[VerificationOperation]
    )
    execution_constraints: list[str] = Field(default_factory=list[str], max_length=32)
    unconfirmed_operations: list[str] = Field(default_factory=list[str])
    warnings: list[str] = Field(default_factory=list[str])

    def canonical_sha256(self) -> str:
        raw = json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# --- Environment capability descriptor (Section 5) ------------------------------------------------


class StateRelationship(_Contract):
    """Declares how write, read, and verification operations relate to a state entity."""

    entity: SafeLabel
    write_operations: list[str] = Field(default_factory=list[str], max_length=16)
    read_operations: list[str] = Field(default_factory=list[str], max_length=16)
    verify_operations: list[str] = Field(default_factory=list[str], max_length=16)
    invariant_hint: str | None = Field(default=None, max_length=240)


class InitialStateVariant(_Contract):
    """One named initial-state parameter profile declared by a trusted world or config."""

    variant_id: SafeLabel
    description: str = Field(min_length=1, max_length=240)
    parameter_overrides: dict[str, JsonValue] = Field(default_factory=dict[str, JsonValue])


class ObservedWorkflowTrace(_Contract):
    """Observed sequence of tool names from a clean recording or baseline trace.

    Used by trace-aware scenario generation to pick reachable fault call counts and dependencies
    without hardcoding world-specific call patterns.
    """

    trace_id: SafeLabel
    tool_sequence: list[str] = Field(min_length=1, max_length=256)
    provenance: Literal["runtime_observed", "developer_declared"] = "runtime_observed"

    def call_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for name in self.tool_sequence:
            counts[name] = counts.get(name, 0) + 1
        return counts


class EnvironmentCapabilityDescriptor(_Contract):
    """Reusable, versioned environment descriptor consumed directly by procedural generation."""

    schema_version: Literal["moody_blues.environment_descriptor.v1"] = ENVIRONMENT_DESCRIPTOR_SCHEMA
    environment_id: SafeLabel
    kind: EnvironmentKind
    target_ref: str = Field(min_length=1, max_length=256)
    world_type: SafeLabel | None = None
    protocol: ConnectionProtocol
    transport: TransportKind
    operations: list[DiscoveredOperation] = Field(min_length=1, max_length=128)
    state_relationships: list[StateRelationship] = Field(
        default_factory=list[StateRelationship], max_length=32
    )
    supported_faults: list[ComposableFaultKind] = Field(min_length=1, max_length=8)
    fault_target_operations: list[str] = Field(default_factory=list[str], max_length=128)
    safe_boundaries: ExecutionBoundaries = Field(default_factory=ExecutionBoundaries)
    requires_explicit_live_authorization: bool = False
    verification: VerificationContract
    authorized_resources: list[str] = Field(default_factory=list[str], max_length=64)
    initial_state_schema: dict[str, JsonValue] = Field(default_factory=dict[str, JsonValue])
    initial_state_variants: list[InitialStateVariant] = Field(
        default_factory=list[InitialStateVariant], max_length=32
    )
    observed_traces: list[ObservedWorkflowTrace] = Field(
        default_factory=list[ObservedWorkflowTrace], max_length=32
    )
    replay_cassette_sha256: Sha256Hex | None = None

    @model_validator(mode="after")
    def _environment_consistency(self) -> Self:
        names = [op.name for op in self.operations]
        if len(names) != len(set(names)):
            raise ValueError("operations must have unique names")
        if self.kind == "world":
            if self.world_type is None:
                raise ValueError("world descriptors must set world_type")
            if self.verification.oracle_kind != "truth_oracle":
                raise ValueError("world descriptors must use truth_oracle")
        else:
            if self.world_type is not None:
                raise ValueError("MCP descriptors must not set world_type")
            if self.verification.oracle_kind != "protocol_oracle":
                raise ValueError("MCP descriptors must use protocol_oracle")
        if self.kind == "mcp_live_authorized" and not self.requires_explicit_live_authorization:
            raise ValueError(
                "mcp_live_authorized descriptors require requires_explicit_live_authorization=True"
            )
        return self

    def canonical_sha256(self) -> str:
        raw = json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class DescriptorValidationIssue(_Contract):
    """Machine-readable validation issue with actionable onboarding resolution guidance."""

    code: str = Field(min_length=1, max_length=64)
    field: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=400)
    resolution: str = Field(min_length=1, max_length=400)


class DescriptorValidationReport(_Contract):
    valid: bool
    environment_id: str
    descriptor_sha256: str
    summary: str
    issues: list[DescriptorValidationIssue] = Field(default_factory=list[DescriptorValidationIssue])
    warnings: list[str] = Field(default_factory=list[str])


# --- External integration contract (Section 3) ----------------------------------------------------


class AgentIntegrationIdentity(_Contract):
    agent_id: SafeLabel
    name: str = Field(min_length=1, max_length=120)
    version: SemVer
    protocol: ConnectionProtocol
    transport: TransportKind
    declared_capabilities: list[SafeLabel] = Field(default_factory=list[SafeLabel], max_length=16)
    limitations: list[str] = Field(default_factory=list[str], max_length=16)
    trusted_infrastructure: Literal[False] = False


class ExecutionLifecycleContract(_Contract):
    startup_mode: Literal["sandboxed_process", "external_client_stdio", "external_client_http"]
    handshake_required: bool = True
    supports_cancellation: bool = False
    max_retries: Literal[0] = 0
    teardown_before_verification: bool = True


class EvidenceProvenanceContract(_Contract):
    schema_version: str = Field(min_length=1, max_length=64)
    oracle_kind: OracleKind
    authority: VerificationAuthority
    redacted_by_default: Literal[True] = True
    raw_cassettes_excluded: Literal[True] = True


class ExternalIntegrationContract(_Contract):
    """Versioned contract connecting an external agent target to Moody Blues without core edits."""

    schema_version: Literal["moody_blues.integration_contract.v1"] = INTEGRATION_CONTRACT_SCHEMA
    agent: AgentIntegrationIdentity
    environment: EnvironmentCapabilityDescriptor
    lifecycle: ExecutionLifecycleContract
    budgets: ExecutionBoundaries = Field(default_factory=ExecutionBoundaries)
    verification: VerificationContract
    evidence_provenance: EvidenceProvenanceContract

    def canonical_sha256(self) -> str:
        raw = json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()
