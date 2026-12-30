"""Deterministic JSON Schema exporter for all public Moody Blues contracts (Section 10)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from moody_blues.contracts.campaigns import (
    CampaignEvidenceExport,
    CampaignReport,
    CampaignSpec,
)
from moody_blues.contracts.connectivity import (
    CapabilityDiscoveryReport,
    EnvironmentCapabilityDescriptor,
    ExternalIntegrationContract,
)
from moody_blues.contracts.mcp_proxy import ProxyEvidenceBundle, ProxyEvidenceBundleV2
from moody_blues.contracts.scenario_composition import ComposableScenarioSpec
from moody_blues.evidence.api_contracts import CampaignDetailResponse, CampaignListResponse
from moody_blues.evidence.delivery import ReceiverCapabilities
from moody_blues.evidence.signing import SignedEvidenceManifest, TrustedKeyRing
from moody_blues.evidence.verify import CampaignVerificationResult
from moody_blues.scenarios.mcp_runner import GeneratedMcpRunEvidence
from moody_blues.scenarios.world_adapter import GeneratedRunEvidence

PUBLIC_CONTRACT_MODELS: dict[str, tuple[type[BaseModel], str]] = {
    "external-integration.v1.schema.json": (
        ExternalIntegrationContract,
        "https://moody-blues.dev/schemas/external-integration.v1.schema.json",
    ),
    "capability-discovery.v1.schema.json": (
        CapabilityDiscoveryReport,
        "https://moody-blues.dev/schemas/capability-discovery.v1.schema.json",
    ),
    "environment-descriptor.v1.schema.json": (
        EnvironmentCapabilityDescriptor,
        "https://moody-blues.dev/schemas/environment-descriptor.v1.schema.json",
    ),
    "scenario-spec.v1.schema.json": (
        ComposableScenarioSpec,
        "https://moody-blues.dev/schemas/scenario-spec.v1.schema.json",
    ),
    "generated-run-evidence.v1.schema.json": (
        GeneratedRunEvidence,
        "https://moody-blues.dev/schemas/generated-run-evidence.v1.schema.json",
    ),
    "generated-mcp-run-evidence.v1.schema.json": (
        GeneratedMcpRunEvidence,
        "https://moody-blues.dev/schemas/generated-mcp-run-evidence.v1.schema.json",
    ),
    "proxy-evidence.v1.schema.json": (
        ProxyEvidenceBundle,
        "https://moody-blues.dev/schemas/proxy-evidence.v1.schema.json",
    ),
    "proxy-evidence.v2.schema.json": (
        ProxyEvidenceBundleV2,
        "https://moody-blues.dev/schemas/proxy-evidence.v2.schema.json",
    ),
    "campaign-spec.v1.schema.json": (
        CampaignSpec,
        "https://moody-blues.dev/schemas/campaign-spec.v1.schema.json",
    ),
    "campaign-report.v1.schema.json": (
        CampaignReport,
        "https://moody-blues.dev/schemas/campaign-report.v1.schema.json",
    ),
    "campaign-export.v1.schema.json": (
        CampaignEvidenceExport,
        "https://moody-blues.dev/schemas/campaign-export.v1.schema.json",
    ),
    "signed-manifest.v1.schema.json": (
        SignedEvidenceManifest,
        "https://moody-blues.dev/schemas/signed-manifest.v1.schema.json",
    ),
    "trusted-keyring.v1.schema.json": (
        TrustedKeyRing,
        "https://moody-blues.dev/schemas/trusted-keyring.v1.schema.json",
    ),
    "verification-result.v1.schema.json": (
        CampaignVerificationResult,
        "https://moody-blues.dev/schemas/verification-result.v1.schema.json",
    ),
    "receiver-capabilities.v1.schema.json": (
        ReceiverCapabilities,
        "https://moody-blues.dev/schemas/receiver-capabilities.v1.schema.json",
    ),
    "campaign-list.v1.schema.json": (
        CampaignListResponse,
        "https://moody-blues.dev/schemas/campaign-list.v1.schema.json",
    ),
    "campaign-detail.v1.schema.json": (
        CampaignDetailResponse,
        "https://moody-blues.dev/schemas/campaign-detail.v1.schema.json",
    ),
}


def build_contract_schema(filename: str) -> dict[str, Any]:
    model_cls, schema_id = PUBLIC_CONTRACT_MODELS[filename]
    raw = model_cls.model_json_schema(mode="serialization")
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": schema_id,
        **raw,
    }


def export_all_schemas(out_dir: Path) -> list[Path]:
    """Write deterministic Draft 2020-12 JSON Schemas for all public contracts."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for filename in sorted(PUBLIC_CONTRACT_MODELS):
        schema = build_contract_schema(filename)
        path = out_dir / filename
        path.write_text(
            json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=True) + "\n",
            encoding="utf-8",
        )
        written.append(path)
    return written
