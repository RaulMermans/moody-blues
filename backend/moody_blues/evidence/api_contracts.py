"""Shared Pydantic contracts for the read-only campaign HTTP API.

Kept independent of FastAPI / ``api/`` so JSON Schema export and offline tools can import them
without pulling in HTTP routing.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from moody_blues.contracts.campaigns import CampaignEvidenceExport
from moody_blues.evidence.verify import CampaignVerificationResult

CampaignAccessRole = Literal["public_demo", "campaign_reader", "operator"]
CampaignVisibility = Literal["public_demo", "private"]


class CampaignSummaryItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    campaign_id: str
    campaign_name: str
    visibility: CampaignVisibility = "private"
    status: str
    strategy: str
    target_id: str
    target_kind: str
    oracle_kind: str
    executed_scenarios: int = Field(ge=0)
    planned_scenarios: int = Field(ge=0)
    delivered_fault_rules: int = Field(ge=0)
    scheduled_fault_rules: int = Field(ge=0)
    unique_verified_failures: int = Field(ge=0)
    reproduction_rate: float | None = None
    verification_status: str
    signer_key_id: str | None = None
    verification_authority: str


class CampaignListResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["moody_blues.campaign_list.v1"] = "moody_blues.campaign_list.v1"
    access_role: CampaignAccessRole = "public_demo"
    campaigns: list[CampaignSummaryItem] = Field(default_factory=list[CampaignSummaryItem])


class CampaignDetailResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["moody_blues.campaign_detail.v1"] = "moody_blues.campaign_detail.v1"
    visibility: CampaignVisibility = "private"
    export: CampaignEvidenceExport
    verification: CampaignVerificationResult
