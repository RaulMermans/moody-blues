"""Framework-neutral capability discovery, descriptor validation, and onboarding helpers."""

from moody_blues.connectivity.discovery import (
    DescriptorValidationError,
    SchemaSafetyError,
    apply_owner_manifest,
    build_integration_contract,
    descriptor_from_mcp_manifest,
    descriptor_from_world,
    discover_external_agent,
    discover_mcp_cassette,
    discover_mcp_target,
    discover_world,
    extract_observed_traces_from_cassette,
    extract_observed_traces_from_ledger,
    validate_discovered_schema,
    validate_environment_descriptor,
)

__all__ = [
    "DescriptorValidationError",
    "SchemaSafetyError",
    "apply_owner_manifest",
    "build_integration_contract",
    "descriptor_from_mcp_manifest",
    "descriptor_from_world",
    "discover_external_agent",
    "discover_mcp_cassette",
    "discover_mcp_target",
    "discover_world",
    "extract_observed_traces_from_cassette",
    "extract_observed_traces_from_ledger",
    "validate_discovered_schema",
    "validate_environment_descriptor",
]
