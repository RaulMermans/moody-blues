"""Least-privilege read-only HTTP access to campaign evidence (Sprint 30 §3.2 & §3.3).

Security guarantees:
1. **Explicit fail-closed authorization:**
   - Unauthenticated callers (``public_demo``) may read ONLY explicitly approved public
     demonstration campaigns in ``public_campaigns_dir`` (default ``<recorded_dir>/campaigns``).
   - Private campaigns in ``<artifacts_dir>/campaigns`` require either ``operator_token`` or
     least-privilege ``campaign_reader_token`` (with optional ``campaign_reader_scopes``).
   - Invalid credentials fail closed (401); out-of-scope or unconfigured private access fails
     closed (403). No write or campaign-start endpoints exist on this router.
2. **Signed evidence / displayed evidence consistency:**
   - Every campaign directory is verified and loaded in ONE atomic pass via
     ``verify_and_load_campaign_bundle(..., expected_campaign_id=campaign_id)``.
   - The returned ``CampaignEvidenceExport`` is parsed from the **exact bytes** whose SHA-256
     digest matched the manifest (never independently loaded from a separate file).
   - If verification fails structurally (replaced export, duplicate campaign_export, missing
     artifact, mismatched campaign_id, malformed JSON), ``GET /campaigns/{id}`` fails with
     ``ErrorCategory.EVIDENCE_INTEGRITY`` (HTTP 409) so corrupted evidence is never rendered
     as valid, while ``GET /campaigns/{id}/verify`` returns the machine-readable failure report.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Query, Request

from moody_blues.api.auth import CampaignAccessGate
from moody_blues.contracts.campaigns import CampaignEvidenceExport
from moody_blues.contracts.common import ErrorCategory, MoodyBluesError
from moody_blues.evidence.api_contracts import (
    CampaignDetailResponse,
    CampaignListResponse,
    CampaignSummaryItem,
    CampaignVisibility,
)
from moody_blues.evidence.signing import TrustedKeyRing
from moody_blues.evidence.verify import (
    CampaignVerificationResult,
    verify_and_load_campaign_bundle,
)
from moody_blues.explorer.paths import artifacts_dir, public_campaigns_dir

router = APIRouter(prefix="/campaigns", tags=["campaigns"])

_CAMPAIGN_ID_RE = re.compile(r"^cmp_[0-9a-f]{16}$")


def _private_campaigns_root(request: Request) -> Path:
    return artifacts_dir(request.app.state.settings) / "campaigns"


def _public_campaigns_root(request: Request) -> Path:
    return public_campaigns_dir(request.app.state.settings)


def _campaign_gate(request: Request) -> CampaignAccessGate:
    gate: CampaignAccessGate = request.app.state.campaign_gate
    return gate


def _load_keyring(root: Path) -> TrustedKeyRing | None:
    ring_path = root / "trusted-keyring.json"
    if not ring_path.is_file():
        return None
    try:
        return TrustedKeyRing.model_validate_json(ring_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _verify_and_load_from_root(
    root: Path, campaign_id: str, keyring: TrustedKeyRing | None
) -> tuple[CampaignEvidenceExport | None, CampaignVerificationResult]:
    """Load and verify one campaign strictly bound to ``campaign_id`` and its verified bytes."""
    if not _CAMPAIGN_ID_RE.match(campaign_id):
        raise MoodyBluesError(
            ErrorCategory.NOT_FOUND, f"invalid campaign identifier: {campaign_id!r}"
        )
    c_dir = (root / campaign_id).resolve()
    if not c_dir.is_relative_to(root.resolve()) or not c_dir.is_dir():
        raise MoodyBluesError(ErrorCategory.NOT_FOUND, f"campaign not found: {campaign_id}")

    manifest_file = c_dir / "manifest.json"
    export_file = c_dir / "campaign-export.json"

    if manifest_file.is_file():
        # Authoritative path: manifest.json determines which export bytes are verified AND served.
        return verify_and_load_campaign_bundle(
            manifest_file, keyring=keyring, expected_campaign_id=campaign_id
        )
    if export_file.is_file():
        return verify_and_load_campaign_bundle(
            export_file, keyring=keyring, expected_campaign_id=campaign_id
        )
    raise MoodyBluesError(
        ErrorCategory.NOT_FOUND, f"no readable campaign evidence in {campaign_id}"
    )


def _resolve_authorized_campaign(
    request: Request, campaign_id: str
) -> tuple[CampaignVisibility, Path, TrustedKeyRing | None]:
    """Resolve whether ``campaign_id`` is public demo or authorized private; fail closed."""
    if not _CAMPAIGN_ID_RE.match(campaign_id):
        raise MoodyBluesError(
            ErrorCategory.NOT_FOUND, f"invalid campaign identifier: {campaign_id!r}"
        )
    gate = _campaign_gate(request)
    role = gate.resolve_role(request)

    pub_root = _public_campaigns_root(request)
    if pub_root.is_dir() and (pub_root / campaign_id).is_dir():
        return "public_demo", pub_root, _load_keyring(pub_root)

    priv_root = _private_campaigns_root(request)
    priv_exists = priv_root.is_dir() and (priv_root / campaign_id).is_dir()
    if priv_exists:
        gate.require_private_access(role, campaign_id)
        return "private", priv_root, _load_keyring(priv_root)

    # Even if campaign does not exist, an unauthenticated request to a non-public ID should
    # fail cleanly (404 when authorized, or 404/401 without revealing private inventory).
    if role == "public_demo":
        gate.require_private_access(role, campaign_id)
    raise MoodyBluesError(ErrorCategory.NOT_FOUND, f"campaign not found: {campaign_id}")


def _summary_item_from_dir(
    root: Path,
    campaign_id: str,
    visibility: CampaignVisibility,
    keyring: TrustedKeyRing | None,
) -> CampaignSummaryItem | None:
    try:
        export, verif = _verify_and_load_from_root(root, campaign_id, keyring)
    except (MoodyBluesError, OSError, ValueError):
        return None
    if export is None:
        # Damaged/tampered/missing artifact: surface explicitly as failed integrity, NEVER valid.
        return CampaignSummaryItem(
            campaign_id=campaign_id,
            campaign_name=f"[Verification failed: {verif.status}]",
            visibility=visibility,
            status="verification_failed",
            strategy="unknown",
            target_id="unverified",
            target_kind="unverified",
            oracle_kind="unverified",
            executed_scenarios=0,
            planned_scenarios=0,
            delivered_fault_rules=0,
            scheduled_fault_rules=0,
            unique_verified_failures=0,
            reproduction_rate=None,
            verification_status=verif.status,
            signer_key_id=verif.signer_key_id,
            verification_authority=verif.verification_authority or "unverified",
        )
    rep = export.report
    return CampaignSummaryItem(
        campaign_id=rep.campaign_id,
        campaign_name=rep.campaign_name,
        visibility=visibility,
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


@router.get("", response_model=CampaignListResponse)
def list_campaigns(
    request: Request,
    scope: Literal["all", "public", "private"] = Query(default="all"),
) -> CampaignListResponse:
    gate = _campaign_gate(request)
    role = gate.resolve_role(request)
    if scope == "private":
        gate.require_private_access(role, None)

    items: list[CampaignSummaryItem] = []
    seen_ids: set[str] = set()

    if scope in ("all", "public"):
        pub_root = _public_campaigns_root(request)
        if pub_root.is_dir():
            pub_ring = _load_keyring(pub_root)
            for entry in sorted(pub_root.iterdir()):
                if not entry.is_dir() or not _CAMPAIGN_ID_RE.match(entry.name):
                    continue
                item = _summary_item_from_dir(pub_root, entry.name, "public_demo", pub_ring)
                if item is not None:
                    items.append(item)
                    seen_ids.add(entry.name)

    if scope in ("all", "private") and role in ("operator", "campaign_reader"):
        priv_root = _private_campaigns_root(request)
        if priv_root.is_dir():
            priv_ring = _load_keyring(priv_root)
            for entry in sorted(priv_root.iterdir()):
                if not entry.is_dir() or not _CAMPAIGN_ID_RE.match(entry.name):
                    continue
                if entry.name in seen_ids:
                    continue
                if not gate.can_access_private_campaign(role, entry.name):
                    continue
                item = _summary_item_from_dir(priv_root, entry.name, "private", priv_ring)
                if item is not None:
                    items.append(item)
                    seen_ids.add(entry.name)

    return CampaignListResponse(access_role=role, campaigns=items)


@router.get("/{campaign_id}", response_model=CampaignDetailResponse)
def get_campaign(campaign_id: str, request: Request) -> CampaignDetailResponse:
    visibility, root, keyring = _resolve_authorized_campaign(request, campaign_id)
    export, verif = _verify_and_load_from_root(root, campaign_id, keyring)
    if export is None:
        reason = verif.issues[0].message if verif.issues else verif.status
        raise MoodyBluesError(
            ErrorCategory.EVIDENCE_INTEGRITY,
            f"campaign evidence failed verification ({verif.status}): {reason}",
        )
    return CampaignDetailResponse(visibility=visibility, export=export, verification=verif)


@router.get("/{campaign_id}/verify", response_model=CampaignVerificationResult)
def verify_campaign(campaign_id: str, request: Request) -> CampaignVerificationResult:
    _visibility, root, keyring = _resolve_authorized_campaign(request, campaign_id)
    _export, verif = _verify_and_load_from_root(root, campaign_id, keyring)
    return verif
