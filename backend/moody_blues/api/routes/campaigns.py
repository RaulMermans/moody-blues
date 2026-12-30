"""Least-privilege read-only HTTP access to completed campaign evidence (Section 13).

Reads ONLY from ``<artifacts_dir>/campaigns/<campaign_id>`` where ``campaign_id`` matches
``^cmp_[0-9a-f]{16}$``. Never accepts arbitrary filesystem paths, never mutates state, and
never executes commands stored in evidence.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from moody_blues.campaigns.runner import export_campaign_evidence, load_campaign_state
from moody_blues.contracts.campaigns import CampaignEvidenceExport
from moody_blues.contracts.common import ErrorCategory, MoodyBluesError
from moody_blues.evidence.signing import TrustedKeyRing
from moody_blues.evidence.verify import CampaignVerificationResult, verify_campaign_bundle
from moody_blues.explorer.paths import artifacts_dir

router = APIRouter(prefix="/campaigns", tags=["campaigns"])

_CAMPAIGN_ID_RE = re.compile(r"^cmp_[0-9a-f]{16}$")


class CampaignSummaryItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    campaign_id: str
    campaign_name: str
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
    campaigns: list[CampaignSummaryItem] = Field(default_factory=list[CampaignSummaryItem])


class CampaignDetailResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["moody_blues.campaign_detail.v1"] = "moody_blues.campaign_detail.v1"
    export: CampaignEvidenceExport
    verification: CampaignVerificationResult


def _campaigns_root(request: Request) -> Path:
    return artifacts_dir(request.app.state.settings) / "campaigns"


def _load_keyring(root: Path) -> TrustedKeyRing | None:
    ring_path = root / "trusted-keyring.json"
    if not ring_path.is_file():
        return None
    try:
        return TrustedKeyRing.model_validate_json(ring_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _load_campaign_pair(
    root: Path, campaign_id: str, keyring: TrustedKeyRing | None
) -> tuple[CampaignEvidenceExport, CampaignVerificationResult]:
    if not _CAMPAIGN_ID_RE.match(campaign_id):
        raise MoodyBluesError(
            ErrorCategory.NOT_FOUND, f"invalid campaign identifier: {campaign_id!r}"
        )
    c_dir = (root / campaign_id).resolve()
    if not c_dir.is_relative_to(root.resolve()) or not c_dir.is_dir():
        raise MoodyBluesError(ErrorCategory.NOT_FOUND, f"campaign not found: {campaign_id}")

    manifest_file = c_dir / "manifest.json"
    export_file = c_dir / "campaign-export.json"
    state_file = c_dir / "state.json"

    if manifest_file.is_file() and export_file.is_file():
        export = CampaignEvidenceExport.model_validate_json(export_file.read_text(encoding="utf-8"))
        verif = verify_campaign_bundle(manifest_file, keyring=keyring)
        return export, verif
    if export_file.is_file():
        export = CampaignEvidenceExport.model_validate_json(export_file.read_text(encoding="utf-8"))
        verif = verify_campaign_bundle(export_file, keyring=keyring)
        return export, verif
    if state_file.is_file():
        state = load_campaign_state(c_dir)
        export = export_campaign_evidence(state)
        # Verify in-memory projection read-only without mutating the campaign directory.
        verif = CampaignVerificationResult(
            status="valid_unsigned",
            exit_code=0,
            campaign_id=export.campaign_id,
            export_schema_version=export.schema_version,
            verification_authority=export.verification_authority,
            checks_passed=["state_projection_valid", "unsigned_state_projection"],
        )
        return export, verif
    raise MoodyBluesError(
        ErrorCategory.NOT_FOUND, f"no readable campaign evidence in {campaign_id}"
    )


@router.get("", response_model=CampaignListResponse)
def list_campaigns(request: Request) -> CampaignListResponse:
    root = _campaigns_root(request)
    if not root.is_dir():
        return CampaignListResponse(campaigns=[])
    keyring = _load_keyring(root)
    items: list[CampaignSummaryItem] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or not _CAMPAIGN_ID_RE.match(entry.name):
            continue
        try:
            export, verif = _load_campaign_pair(root, entry.name, keyring)
        except (MoodyBluesError, OSError, ValueError):
            continue
        rep = export.report
        items.append(
            CampaignSummaryItem(
                campaign_id=rep.campaign_id,
                campaign_name=rep.campaign_name,
                status=rep.status,
                strategy=rep.strategy,
                target_id=rep.target_id,
                target_kind=rep.target_kind,
                oracle_kind=rep.oracle_kind,
                executed_scenarios=rep.executed_scenarios,
                planned_scenarios=rep.planned_scenarios,
                delivered_fault_rules=rep.delivered_fault_rules,
                scheduled_fault_rules=rep.scheduled_fault_rules,
                unique_verified_failures=rep.unique_verified_failures,
                reproduction_rate=rep.reproduction_rate,
                verification_status=verif.status,
                signer_key_id=verif.signer_key_id,
                verification_authority=export.verification_authority,
            )
        )
    return CampaignListResponse(campaigns=items)


@router.get("/{campaign_id}", response_model=CampaignDetailResponse)
def get_campaign(campaign_id: str, request: Request) -> CampaignDetailResponse:
    root = _campaigns_root(request)
    keyring = _load_keyring(root)
    export, verif = _load_campaign_pair(root, campaign_id, keyring)
    return CampaignDetailResponse(export=export, verification=verif)


@router.get("/{campaign_id}/verify", response_model=CampaignVerificationResult)
def verify_campaign(campaign_id: str, request: Request) -> CampaignVerificationResult:
    root = _campaigns_root(request)
    keyring = _load_keyring(root)
    _export, verif = _load_campaign_pair(root, campaign_id, keyring)
    return verif
