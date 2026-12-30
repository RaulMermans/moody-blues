"""Read-only offline campaign evidence verifier (``campaign-verify``).

Verifies exported campaign evidence bundles and signed manifests WITHOUT running Moody Blues'
execution engine, opening network sockets, or executing any embedded commands.

Guarantees (Sprint 30 §3.2):
- ``verify_and_load_campaign_bundle`` parses ``CampaignEvidenceExport`` from the **exact bytes**
  whose SHA-256 digest and size matched the manifest — preventing any mismatch or TOCTOU between
  signed/verified artifacts and displayed evidence.
- Rejects duplicate ``campaign_export`` artifact roles, duplicate artifact paths, directory vs.
  manifest/export ``campaign_id`` mismatches, altered ``campaign_spec_sha256`` / config
  fingerprints, duplicate JSON keys, Unicode NFC key collisions, and path traversal.

Documented exit codes:
  0  valid_and_signed, or valid_unsigned (when --require-signature is not set)
  3  valid_unsigned when --require-signature was requested
  4  unknown_signer or revoked_signer
  5  invalid_signature
  6  missing_artifact or damaged_evidence
  7  unsupported_version
  8  inconsistent_accounting
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from moody_blues.contracts.campaigns import (
    CAMPAIGN_EXPORT_SCHEMA,
    CampaignEvidenceExport,
)
from moody_blues.evidence.canonical import CanonicalSerializationError, parse_json_strict
from moody_blues.evidence.signing import (
    SIGNED_MANIFEST_SCHEMA,
    SignedEvidenceManifest,
    TrustedKeyRing,
    verify_manifest_signature,
)

VERIFICATION_RESULT_SCHEMA = "moody_blues.verification_result.v1"

VerificationStatus = Literal[
    "valid_and_signed",
    "valid_unsigned",
    "unknown_signer",
    "revoked_signer",
    "invalid_signature",
    "missing_artifact",
    "damaged_evidence",
    "unsupported_version",
    "inconsistent_accounting",
]

STATUS_EXIT_CODES: dict[VerificationStatus, int] = {
    "valid_and_signed": 0,
    "valid_unsigned": 0,
    "unknown_signer": 4,
    "revoked_signer": 4,
    "invalid_signature": 5,
    "missing_artifact": 6,
    "damaged_evidence": 6,
    "unsupported_version": 7,
    "inconsistent_accounting": 8,
}


class VerificationIssue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str
    message: str


class CampaignVerificationResult(BaseModel):
    """Machine-readable result of read-only offline campaign evidence verification."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["moody_blues.verification_result.v1"] = VERIFICATION_RESULT_SCHEMA
    status: VerificationStatus
    exit_code: int = Field(ge=0, le=20)
    campaign_id: str | None = None
    manifest_id: str | None = None
    export_schema_version: str | None = None
    verified_export_sha256: str | None = None
    signer_key_id: str | None = None
    producer_id: str | None = None
    verification_authority: str | None = None
    checks_passed: list[str] = Field(default_factory=list[str])
    issues: list[VerificationIssue] = Field(default_factory=list[VerificationIssue])
    attribution_note: str = (
        "Offline verification confirms artifact integrity, accounting consistency, and (when "
        "signed) cryptographic producer attribution only; it never executes embedded commands "
        "and a valid signature does not establish that producer claims are independently true."
    )


def check_campaign_accounting(export: CampaignEvidenceExport) -> list[VerificationIssue]:
    """Validate internal accounting, lineage, and fingerprint consistency of a campaign export."""
    issues: list[VerificationIssue] = []
    rep = export.report

    if export.contains_unredacted_payloads:
        issues.append(
            VerificationIssue(
                code="unredacted_payloads_flagged",
                message="Export marks contains_unredacted_payloads=True; refused.",
            )
        )
    if export.campaign_id != rep.campaign_id:
        issues.append(
            VerificationIssue(
                code="campaign_id_mismatch",
                message=f"Export campaign_id {export.campaign_id!r} != report {rep.campaign_id!r}",
            )
        )
    cfg_spec_sha = export.execution_config_fingerprints.get("campaign_spec_sha256")
    if cfg_spec_sha is not None and cfg_spec_sha != export.campaign_spec_sha256:
        issues.append(
            VerificationIssue(
                code="campaign_spec_sha_mismatch",
                message=(
                    "export.campaign_spec_sha256 does not match "
                    "execution_config_fingerprints['campaign_spec_sha256']."
                ),
            )
        )
    verdict_sum = rep.pass_count + rep.violation_count + rep.inconclusive_count
    if verdict_sum != rep.executed_scenarios:
        issues.append(
            VerificationIssue(
                code="verdict_count_mismatch",
                message=(
                    f"PASS({rep.pass_count}) + VIOLATION({rep.violation_count}) + "
                    f"INCONCLUSIVE({rep.inconclusive_count}) = {verdict_sum} != "
                    f"executed_scenarios({rep.executed_scenarios})"
                ),
            )
        )
    if rep.delivered_fault_rules > rep.scheduled_fault_rules and rep.scheduled_fault_rules > 0:
        issues.append(
            VerificationIssue(
                code="delivered_exceeds_scheduled_rules",
                message=(
                    f"delivered_fault_rules({rep.delivered_fault_rules}) > "
                    f"scheduled_fault_rules({rep.scheduled_fault_rules})"
                ),
            )
        )
    if rep.fault_induced_failures + rep.baseline_agent_defects > rep.unique_verified_failures:
        issues.append(
            VerificationIssue(
                code="failure_classification_overflow",
                message="fault_induced + baseline_agent_defects exceeds unique_verified_failures",
            )
        )
    if rep.reproduction_succeeded > rep.reproduction_attempted:
        issues.append(
            VerificationIssue(
                code="reproduction_overflow",
                message="reproduction_succeeded exceeds reproduction_attempted",
            )
        )
    if export.run_outcomes:
        completed_outcomes = [o for o in export.run_outcomes if o.get("status") == "completed"]
        if len(completed_outcomes) != rep.executed_scenarios:
            issues.append(
                VerificationIssue(
                    code="run_outcome_count_mismatch",
                    message=(
                        f"completed run_outcomes({len(completed_outcomes)}) != "
                        f"executed_scenarios({rep.executed_scenarios})"
                    ),
                )
            )
        for out in export.run_outcomes:
            sid = str(out.get("spec_id", ""))
            ssha = str(out.get("spec_sha256", ""))
            if (
                sid
                and sid in export.scenario_fingerprints
                and export.scenario_fingerprints[sid] != ssha
            ):
                issues.append(
                    VerificationIssue(
                        code="scenario_fingerprint_mismatch",
                        message=f"Scenario {sid!r} fingerprint mismatch between outcomes and index",
                    )
                )
    if (
        export.budget_accounting is not None
        and export.budget_accounting.total_tool_calls != rep.total_tool_calls
    ):
        issues.append(
            VerificationIssue(
                code="tool_call_accounting_mismatch",
                message=(
                    f"budget_accounting.total_tool_calls"
                    f"({export.budget_accounting.total_tool_calls}) != "
                    f"report.total_tool_calls({rep.total_tool_calls})"
                ),
            )
        )
    return issues


def _resolve_safe_artifact_path(base_dir: Path, rel_path: str) -> Path | None:
    """Resolve an artifact path strictly inside ``base_dir`` (prevents path traversal)."""
    if rel_path.startswith("/") or ".." in Path(rel_path).parts:
        return None
    resolved = (base_dir / rel_path).resolve()
    root = base_dir.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        return None
    return resolved


def verify_and_load_campaign_bundle(
    target_path: Path,
    *,
    keyring: TrustedKeyRing | None = None,
    require_signature: bool = False,
    expected_campaign_id: str | None = None,
) -> tuple[CampaignEvidenceExport | None, CampaignVerificationResult]:
    """Verify a manifest/export/dir AND return the exact ``CampaignEvidenceExport`` verified.

    Returns ``(export, verification_result)``. When structural integrity, hash verification,
    schema validation, or artifact binding fails, ``export`` is ``None`` so callers cannot
    accidentally display unverified or mismatched evidence.
    """
    checks: list[str] = []
    issues: list[VerificationIssue] = []

    if not target_path.exists():
        return None, CampaignVerificationResult(
            status="missing_artifact",
            exit_code=STATUS_EXIT_CODES["missing_artifact"],
            issues=[VerificationIssue(code="path_not_found", message=f"Not found: {target_path}")],
        )

    manifest_path: Path | None = None
    export_path: Path | None = None
    base_dir: Path

    if target_path.is_dir():
        base_dir = target_path
        if (target_path / "manifest.json").is_file():
            manifest_path = target_path / "manifest.json"
        elif (target_path / "campaign-export.json").is_file():
            export_path = target_path / "campaign-export.json"
        else:
            return None, CampaignVerificationResult(
                status="missing_artifact",
                exit_code=STATUS_EXIT_CODES["missing_artifact"],
                issues=[
                    VerificationIssue(
                        code="bundle_entry_missing",
                        message="Directory contains neither manifest.json nor campaign-export.json",
                    )
                ],
            )
    else:
        base_dir = target_path.parent
        try:
            raw_obj = parse_json_strict(target_path.read_bytes())
        except (OSError, UnicodeDecodeError, CanonicalSerializationError) as exc:
            return None, CampaignVerificationResult(
                status="damaged_evidence",
                exit_code=STATUS_EXIT_CODES["damaged_evidence"],
                issues=[VerificationIssue(code="invalid_json", message=str(exc))],
            )
        if not isinstance(raw_obj, dict):
            return None, CampaignVerificationResult(
                status="damaged_evidence",
                exit_code=STATUS_EXIT_CODES["damaged_evidence"],
                issues=[VerificationIssue(code="not_json_object", message="Expected JSON object")],
            )
        typed_obj = cast("dict[str, Any]", raw_obj)
        sv = typed_obj.get("schema_version")
        if sv == SIGNED_MANIFEST_SCHEMA:
            manifest_path = target_path
        elif sv == CAMPAIGN_EXPORT_SCHEMA:
            export_path = target_path
        else:
            return None, CampaignVerificationResult(
                status="unsupported_version",
                exit_code=STATUS_EXIT_CODES["unsupported_version"],
                export_schema_version=str(sv) if sv is not None else None,
                issues=[
                    VerificationIssue(
                        code="unsupported_schema_version",
                        message=f"Unsupported schema_version: {sv!r}",
                    )
                ],
            )

    manifest: SignedEvidenceManifest | None = None
    sig_status: VerificationStatus = "valid_unsigned"
    verified_export_bytes: bytes | None = None
    verified_export_sha: str | None = None

    if manifest_path is not None:
        try:
            raw_m = parse_json_strict(manifest_path.read_bytes())
        except (OSError, UnicodeDecodeError, CanonicalSerializationError) as exc:
            return None, CampaignVerificationResult(
                status="damaged_evidence",
                exit_code=STATUS_EXIT_CODES["damaged_evidence"],
                issues=[VerificationIssue(code="manifest_unreadable", message=str(exc))],
            )
        if isinstance(raw_m, dict):
            m_ver = cast("dict[str, Any]", raw_m).get("schema_version")
            if m_ver != SIGNED_MANIFEST_SCHEMA:
                return None, CampaignVerificationResult(
                    status="unsupported_version",
                    exit_code=STATUS_EXIT_CODES["unsupported_version"],
                    issues=[
                        VerificationIssue(
                            code="unsupported_manifest_version",
                            message=f"Unsupported manifest schema: {m_ver!r}",
                        )
                    ],
                )
        try:
            manifest = SignedEvidenceManifest.model_validate(raw_m)
        except ValidationError as exc:
            return None, CampaignVerificationResult(
                status="damaged_evidence",
                exit_code=STATUS_EXIT_CODES["damaged_evidence"],
                issues=[
                    VerificationIssue(
                        code="manifest_schema_invalid", message=exc.errors()[0]["msg"]
                    )
                ],
            )
        checks.append("manifest_schema_valid")

        if expected_campaign_id is not None and manifest.campaign_id != expected_campaign_id:
            return None, CampaignVerificationResult(
                status="damaged_evidence",
                exit_code=STATUS_EXIT_CODES["damaged_evidence"],
                campaign_id=manifest.campaign_id,
                manifest_id=manifest.manifest_id,
                issues=[
                    VerificationIssue(
                        code="campaign_id_directory_mismatch",
                        message=(
                            f"Manifest campaign_id {manifest.campaign_id!r} does not match "
                            f"expected campaign identifier {expected_campaign_id!r}."
                        ),
                    )
                ],
            )

        # Verify all listed artifacts exist inside base_dir, are unique, and match SHA-256 + size.
        seen_paths: set[Path] = set()
        export_role_count = 0
        for art in manifest.artifacts:
            resolved = _resolve_safe_artifact_path(base_dir, art.path)
            if resolved is None:
                return None, CampaignVerificationResult(
                    status="damaged_evidence",
                    exit_code=STATUS_EXIT_CODES["damaged_evidence"],
                    campaign_id=manifest.campaign_id,
                    manifest_id=manifest.manifest_id,
                    issues=[
                        VerificationIssue(
                            code="unsafe_artifact_path",
                            message=f"Artifact path escapes bundle directory: {art.path!r}",
                        )
                    ],
                )
            if resolved in seen_paths:
                return None, CampaignVerificationResult(
                    status="damaged_evidence",
                    exit_code=STATUS_EXIT_CODES["damaged_evidence"],
                    campaign_id=manifest.campaign_id,
                    manifest_id=manifest.manifest_id,
                    issues=[
                        VerificationIssue(
                            code="duplicate_artifact_path",
                            message=f"Manifest references duplicate artifact path: {art.path!r}",
                        )
                    ],
                )
            seen_paths.add(resolved)
            if art.role == "campaign_export":
                export_role_count += 1
                if export_role_count > 1:
                    return None, CampaignVerificationResult(
                        status="damaged_evidence",
                        exit_code=STATUS_EXIT_CODES["damaged_evidence"],
                        campaign_id=manifest.campaign_id,
                        manifest_id=manifest.manifest_id,
                        issues=[
                            VerificationIssue(
                                code="duplicate_campaign_export",
                                message="Manifest lists more than one campaign_export artifact.",
                            )
                        ],
                    )
            if not resolved.is_file():
                return None, CampaignVerificationResult(
                    status="missing_artifact",
                    exit_code=STATUS_EXIT_CODES["missing_artifact"],
                    campaign_id=manifest.campaign_id,
                    manifest_id=manifest.manifest_id,
                    issues=[
                        VerificationIssue(
                            code="artifact_missing",
                            message=f"Referenced artifact missing: {art.path}",
                        )
                    ],
                )
            raw_bytes = resolved.read_bytes()
            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            if actual_sha != art.sha256 or len(raw_bytes) != art.byte_size:
                return None, CampaignVerificationResult(
                    status="damaged_evidence",
                    exit_code=STATUS_EXIT_CODES["damaged_evidence"],
                    campaign_id=manifest.campaign_id,
                    manifest_id=manifest.manifest_id,
                    issues=[
                        VerificationIssue(
                            code="artifact_hash_mismatch",
                            message=(
                                f"Artifact {art.path} hash/size mismatch "
                                f"(expected {art.sha256[:12]}..., got {actual_sha[:12]}...)"
                            ),
                        )
                    ],
                )
            if art.role == "campaign_export":
                export_path = resolved
                verified_export_bytes = raw_bytes
                verified_export_sha = actual_sha
        checks.append("artifact_hashes_valid")

        sig_status, sig_msg = verify_manifest_signature(manifest, keyring=keyring)
        if sig_status == "valid_and_signed":
            checks.append("ed25519_signature_valid")
        elif sig_status == "valid_unsigned":
            checks.append("unsigned_manifest_accepted")
        else:
            issues.append(VerificationIssue(code=sig_status, message=sig_msg))

    if export_path is None:
        return None, CampaignVerificationResult(
            status="missing_artifact",
            exit_code=STATUS_EXIT_CODES["missing_artifact"],
            campaign_id=manifest.campaign_id if manifest else None,
            manifest_id=manifest.manifest_id if manifest else None,
            issues=[
                VerificationIssue(
                    code="campaign_export_missing",
                    message="Manifest does not reference a campaign_export artifact.",
                )
            ],
        )

    # Read raw bytes only when no manifest already read & hash-verified them.
    if verified_export_bytes is None:
        try:
            verified_export_bytes = export_path.read_bytes()
            verified_export_sha = hashlib.sha256(verified_export_bytes).hexdigest()
        except OSError as exc:
            return None, CampaignVerificationResult(
                status="damaged_evidence",
                exit_code=STATUS_EXIT_CODES["damaged_evidence"],
                issues=[VerificationIssue(code="export_unreadable", message=str(exc))],
            )

    try:
        raw_exp = parse_json_strict(verified_export_bytes)
    except (UnicodeDecodeError, CanonicalSerializationError) as exc:
        return None, CampaignVerificationResult(
            status="damaged_evidence",
            exit_code=STATUS_EXIT_CODES["damaged_evidence"],
            issues=[VerificationIssue(code="export_unreadable", message=str(exc))],
        )
    if isinstance(raw_exp, dict):
        e_ver = cast("dict[str, Any]", raw_exp).get("schema_version")
        if e_ver != CAMPAIGN_EXPORT_SCHEMA:
            return None, CampaignVerificationResult(
                status="unsupported_version",
                exit_code=STATUS_EXIT_CODES["unsupported_version"],
                export_schema_version=str(e_ver),
                issues=[
                    VerificationIssue(
                        code="unsupported_export_version",
                        message=f"Unsupported export schema: {e_ver!r}",
                    )
                ],
            )
    try:
        export = CampaignEvidenceExport.model_validate(raw_exp)
    except ValidationError as exc:
        return None, CampaignVerificationResult(
            status="damaged_evidence",
            exit_code=STATUS_EXIT_CODES["damaged_evidence"],
            issues=[
                VerificationIssue(code="export_schema_invalid", message=exc.errors()[0]["msg"])
            ],
        )
    checks.append("export_schema_valid")

    if expected_campaign_id is not None and export.campaign_id != expected_campaign_id:
        return None, CampaignVerificationResult(
            status="damaged_evidence",
            exit_code=STATUS_EXIT_CODES["damaged_evidence"],
            campaign_id=export.campaign_id,
            manifest_id=manifest.manifest_id if manifest else None,
            export_schema_version=export.schema_version,
            verified_export_sha256=verified_export_sha,
            issues=[
                VerificationIssue(
                    code="campaign_id_directory_mismatch",
                    message=(
                        f"Export campaign_id {export.campaign_id!r} does not match "
                        f"expected campaign identifier {expected_campaign_id!r}."
                    ),
                )
            ],
        )

    if manifest is not None:
        if manifest.campaign_id != export.campaign_id:
            issues.append(
                VerificationIssue(
                    code="manifest_campaign_id_mismatch",
                    message="Manifest campaign_id does not match campaign export.",
                )
            )
        if manifest.campaign_spec_sha256 != export.campaign_spec_sha256:
            issues.append(
                VerificationIssue(
                    code="manifest_spec_sha_mismatch",
                    message="Manifest campaign_spec_sha256 does not match campaign export.",
                )
            )
        if manifest.environment_fingerprint != export.environment_fingerprint:
            issues.append(
                VerificationIssue(
                    code="manifest_environment_fingerprint_mismatch",
                    message="Manifest environment_fingerprint does not match campaign export.",
                )
            )
        if manifest.execution_config_fingerprints != export.execution_config_fingerprints:
            issues.append(
                VerificationIssue(
                    code="manifest_config_fingerprints_mismatch",
                    message=(
                        "Manifest execution_config_fingerprints do not match campaign export."
                    ),
                )
            )
        if not any(i.code.startswith("manifest_") for i in issues):
            checks.append("manifest_lineage_consistent")

    acct_issues = check_campaign_accounting(export)
    if not acct_issues:
        checks.append("campaign_accounting_consistent")
    else:
        issues.extend(acct_issues)

    # Determine final status & exit code with clear precedence:
    # signature error > accounting/lineage error > require_signature > valid
    final_status: VerificationStatus
    if sig_status in ("invalid_signature", "unknown_signer", "revoked_signer"):
        final_status = sig_status
    elif acct_issues or any(i.code.startswith("manifest_") for i in issues):
        final_status = "inconsistent_accounting"
    else:
        final_status = sig_status

    exit_code = STATUS_EXIT_CODES[final_status]
    if final_status == "valid_unsigned" and require_signature:
        exit_code = 3
        issues.append(
            VerificationIssue(
                code="signature_required",
                message="Evidence is valid but unsigned, and --require-signature was set.",
            )
        )

    result = CampaignVerificationResult(
        status=final_status,
        exit_code=exit_code,
        campaign_id=export.campaign_id,
        manifest_id=manifest.manifest_id if manifest else None,
        export_schema_version=export.schema_version,
        verified_export_sha256=verified_export_sha,
        signer_key_id=manifest.signature.key_id if manifest and manifest.signature else None,
        producer_id=manifest.producer_id if manifest else None,
        verification_authority=export.verification_authority,
        checks_passed=checks,
        issues=issues,
    )
    return export, result


def verify_campaign_bundle(
    target_path: Path,
    *,
    keyring: TrustedKeyRing | None = None,
    require_signature: bool = False,
    expected_campaign_id: str | None = None,
) -> CampaignVerificationResult:
    """Offline read-only verification of a signed manifest JSON, export JSON, or bundle dir."""
    _export, result = verify_and_load_campaign_bundle(
        target_path,
        keyring=keyring,
        require_signature=require_signature,
        expected_campaign_id=expected_campaign_id,
    )
    return result
