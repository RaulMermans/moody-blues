"""Capability-negotiated external evidence delivery with strict pre-egress validation.

Generic, application-neutral HTTP delivery interface:
- Discovers or accepts a ``ReceiverCapabilities`` contract advertising supported schemas,
  payload limits, authentication scheme, signing algorithms, and idempotency support.
- Validates every outbound artifact strictly BEFORE serialization or egress (Sprint 30 §3.1):
  1. Enforces hard file-size and JSON nesting limits prior to full schema parsing.
  2. Rejects duplicate JSON keys and Unicode NFC key collisions (``parse_json_strict``).
  3. Recursively inspects for prohibited raw recording / cassette / private-key structures
     even when ``contains_unredacted_payloads`` was tampered to ``false``.
  4. Validates strictly against the declared Pydantic contract for ``schema_version``
     (mislabeled, unknown, or contradictory schemas are refused).
  5. Applies pattern-based secret-redaction checks as defense-in-depth (explicitly noting that
     pattern-based detection cannot guarantee catching every arbitrary secret format).
  6. Separates ``SignedEvidenceManifest`` validation from plain evidence artifacts: signed
     manifests must pass referenced-artifact hash verification and signature validation
     (rather than merely checking that a ``signature`` field exists).
- Negotiates a mutually compatible schema without silent semantic downgrades.
- Requires explicit destination origin authorization (refuses unauthorized hosts).
- Sends once with ``follow_redirects=False`` and a stable ``Idempotency-Key``; never prints
  credentials; classifies timeouts/network drops explicitly as ``uncertain`` without blind retry.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import httpx2
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from moody_blues.contracts.campaigns import CAMPAIGN_EXPORT_SCHEMA, CampaignEvidenceExport
from moody_blues.contracts.mcp_proxy import ProxyEvidenceBundle, ProxyEvidenceBundleV2
from moody_blues.evidence.canonical import (
    MAX_JSON_DEPTH,
    CanonicalSerializationError,
    canonical_json_bytes,
    canonical_sha256,
    parse_json_strict,
)
from moody_blues.evidence.signing import (
    SIGNED_MANIFEST_SCHEMA,
    SignedEvidenceManifest,
    TrustedKeyRing,
)
from moody_blues.evidence.verify import check_campaign_accounting, verify_campaign_bundle
from moody_blues.mcp_proxy.bridge import RawPayloadError, refuse_raw
from moody_blues.mcp_proxy.ledger import scrubbed
from moody_blues.mcp_proxy.redaction import redact_text

RECEIVER_CAPABILITIES_SCHEMA = "moody_blues.receiver_capabilities.v1"
HARD_MAX_ARTIFACT_BYTES = 104_857_600  # 100 MiB ceiling before reading into memory

# Keys that indicate raw recordings, cassettes, or private cryptographic material.
_PROHIBITED_KEYS = frozenset(
    {
        "cassette_id",
        "raw_recordings",
        "upstream_raw_response",
        "unredacted_payload",
        "unredacted_body",
        "private_key_pem",
        "private_key",
    }
)
_PEM_HEADER_PREFIX = "-----BEGIN "
_PEM_HEADER_SUFFIX = "-----"
_PRIVATE_KEY_MARKERS = tuple(
    f"{_PEM_HEADER_PREFIX}{label}{_PEM_HEADER_SUFFIX}"
    for label in (
        "PRIVATE KEY",
        "RSA PRIVATE KEY",
        "EC PRIVATE KEY",
        "OPENSSH PRIVATE KEY",
        "ENCRYPTED PRIVATE KEY",
    )
)
# Cryptographic / digest fields whose base64 or hex strings are not secret tokens.
_REDACTION_EXEMPT_KEYS = frozenset(
    {
        "signature_b64",
        "public_key_pem",
        "sha256",
        "payload_sha256",
        "campaign_spec_sha256",
        "spec_sha256",
        "minimized_spec_sha256",
        "environment_fingerprint",
        "verified_export_sha256",
    }
)

_DELIVERABLE_MODELS: dict[str, type[BaseModel]] = {
    "moody_blues.proxy_evidence.v1": ProxyEvidenceBundle,
    "moody_blues.proxy_evidence.v2": ProxyEvidenceBundleV2,
    CAMPAIGN_EXPORT_SCHEMA: CampaignEvidenceExport,
    SIGNED_MANIFEST_SCHEMA: SignedEvidenceManifest,
}

REDACTION_LIMITATION_NOTE = (
    "Pattern-based secret inspection is defense-in-depth; it catches known credential formats "
    "(Bearer tokens, provider API key prefixes, PEM private keys, basic-auth URLs) but cannot "
    "guarantee detecting every arbitrary or custom secret format."
)


class ReceiverCapabilities(BaseModel):
    """Advertised ingestion capabilities of an external evidence receiver."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["moody_blues.receiver_capabilities.v1"] = RECEIVER_CAPABILITIES_SCHEMA
    receiver_name: str = Field(min_length=1, max_length=128)
    receiver_version: str = Field(default="1.0.0", min_length=1, max_length=64)
    ingest_path: str = Field(default="/ingest", min_length=1, max_length=256)
    supported_schemas: list[str] = Field(min_length=1, max_length=32)
    max_payload_bytes: int = Field(default=5_242_880, ge=1_024, le=HARD_MAX_ARTIFACT_BYTES)
    auth_scheme: Literal["none", "bearer", "header_token"] = "bearer"
    supported_signing_algorithms: list[Literal["Ed25519"]] = Field(
        default_factory=list[Literal["Ed25519"]]
    )
    require_signed_manifest: bool = False
    supports_idempotency_key: bool = True
    duplicate_status_code: int = Field(default=409, ge=200, le=599)


class DeliveryNegotiationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    compatible: bool
    selected_schema: str | None = None
    reason: str
    downgrade_refused: bool = False


class DeliveryResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal[
        "delivered",
        "duplicate",
        "dry_run_ready",
        "incompatible",
        "payload_too_large",
        "unauthorized_destination",
        "rejected",
        "uncertain",
    ]
    delivery_id: str
    destination_origin: str
    selected_schema: str | None = None
    http_status: int | None = None
    detail: str


class ValidatedDeliveryArtifact(BaseModel):
    """Result of strict pre-egress validation on a candidate deliverable artifact."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: str
    is_signed_manifest: bool
    signing_algorithm: str | None = None
    payload_bytes: bytes


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        raise ValueError(f"invalid URL: {url!r}")
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def _inspect_tree_for_raw_or_secrets(root: object) -> None:
    """Iterative structural and pattern-based inspection against raw cassettes & leaked secrets."""
    refuse_raw(root)
    stack: list[tuple[object, str]] = [(root, "$")]
    while stack:
        item, key_name = stack.pop()
        if isinstance(item, dict):
            node = cast("dict[str, object]", item)
            for k, v in node.items():
                if k in _PROHIBITED_KEYS and v is not None:
                    raise RawPayloadError(
                        f"SECURITY: prohibited raw-recording or private-key field {k!r} found "
                        "in outbound artifact"
                    )
                if k == "interactions" and isinstance(v, list):
                    # Even if cassette_id was stripped, cassette interaction arrays are forbidden.
                    for entry in cast("list[object]", v):
                        if isinstance(entry, dict):
                            ed = cast("dict[str, object]", entry)
                            if {"request", "response"} <= set(ed) or "raw_response" in ed:
                                raise RawPayloadError(
                                    "SECURITY: raw cassette interaction records detected; "
                                    "never delivered"
                                )
                stack.append((cast(object, v), k))
        elif isinstance(item, list):
            for el in cast("list[object]", item):
                stack.append((el, key_name))
        elif isinstance(item, str):
            for marker in _PRIVATE_KEY_MARKERS:
                if marker in item:
                    raise RawPayloadError(
                        "SECURITY: PEM private key material detected in outbound artifact"
                    )
            if key_name not in _REDACTION_EXEMPT_KEYS and redact_text(item) != item:
                raise RawPayloadError(
                    f"SECURITY: unredacted secret pattern detected under field {key_name!r}; "
                    "re-export with redaction enabled"
                )


def validate_deliverable_artifact(
    artifact_path: Path,
    *,
    keyring: TrustedKeyRing | None = None,
    require_signed_manifest: bool = False,
) -> ValidatedDeliveryArtifact:
    """Strictly validate an evidence artifact before delivery negotiation or HTTP egress."""
    if not artifact_path.is_file():
        raise FileNotFoundError(f"artifact not found: {artifact_path}")
    file_size = artifact_path.stat().st_size
    if file_size > HARD_MAX_ARTIFACT_BYTES:
        raise ValueError(
            f"REFUSED: artifact size {file_size} bytes exceeds hard ceiling "
            f"{HARD_MAX_ARTIFACT_BYTES} bytes"
        )
    try:
        raw_parsed = parse_json_strict(artifact_path.read_bytes(), max_depth=MAX_JSON_DEPTH)
    except (UnicodeDecodeError, CanonicalSerializationError) as exc:
        raise ValueError(f"REFUSED: malformed or ambiguous JSON artifact: {exc}") from exc

    if not isinstance(raw_parsed, dict):
        raise TypeError("evidence artifact must be a JSON object")
    raw_obj = cast("dict[str, Any]", raw_parsed)

    # 1. Explicit flag check (necessary, NOT sufficient).
    if raw_obj.get("contains_unredacted_payloads") is not False:
        raise ValueError(
            "REFUSED: artifact does not declare contains_unredacted_payloads=false (raw cassettes "
            "and unredacted records are never delivered)"
        )

    # 2. Recursive structural & secret-pattern inspection (catches tampered metadata).
    _inspect_tree_for_raw_or_secrets(raw_obj)

    # 3. Strict Pydantic validation against declared schema_version.
    artifact_schema = raw_obj.get("schema_version")
    if not isinstance(artifact_schema, str) or artifact_schema not in _DELIVERABLE_MODELS:
        raise ValueError(
            f"REFUSED: unsupported or mislabeled deliverable schema_version {artifact_schema!r}; "
            f"supported deliverable schemas: {sorted(_DELIVERABLE_MODELS)}"
        )
    model_cls = _DELIVERABLE_MODELS[artifact_schema]
    try:
        validated_model = model_cls.model_validate(raw_obj)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first["loc"]) or "root"
        raise ValueError(
            f"REFUSED: artifact failed strict {artifact_schema} schema validation at {where}: "
            f"{first['msg']}"
        ) from exc

    # 4. Contract-specific deep checks (redaction, accounting, signed manifest separation).
    is_signed_manifest = False
    signing_algorithm: str | None = None

    if isinstance(validated_model, (ProxyEvidenceBundle, ProxyEvidenceBundleV2)):
        if scrubbed(validated_model.ledger) != validated_model.ledger:
            raise RawPayloadError(
                "SECURITY: proxy evidence ledger contains unredacted secret patterns"
            )
    elif isinstance(validated_model, CampaignEvidenceExport):
        acct_issues = check_campaign_accounting(validated_model)
        if acct_issues:
            raise ValueError(
                f"REFUSED: campaign export failed accounting consistency check: "
                f"{acct_issues[0].code}: {acct_issues[0].message}"
            )
    elif isinstance(validated_model, SignedEvidenceManifest):
        verif = verify_campaign_bundle(
            artifact_path,
            keyring=keyring,
            require_signature=require_signed_manifest,
        )
        if verif.status in (
            "damaged_evidence",
            "missing_artifact",
            "invalid_signature",
            "revoked_signer",
            "unsupported_version",
            "inconsistent_accounting",
        ):
            reason = verif.issues[0].message if verif.issues else verif.status
            raise ValueError(
                f"REFUSED: signed manifest failed pre-delivery verification "
                f"({verif.status}): {reason}"
            )
        if validated_model.signature is not None:
            # Verify structural integrity of signature even when keyring was not passed locally.
            sig = validated_model.signature
            expected_sha = canonical_sha256(
                validated_model.unsigned_payload(), canonical_format=sig.canonical_format
            )
            if sig.payload_sha256 != expected_sha:
                raise ValueError("REFUSED: manifest signature payload_sha256 mismatch")
            try:
                raw_sig = base64.b64decode(sig.signature_b64, validate=True)
            except ValueError as exc:
                raise ValueError("REFUSED: manifest signature_b64 is not valid base64") from exc
            if len(raw_sig) != 64:
                raise ValueError("REFUSED: Ed25519 signature must be exactly 64 bytes")
            if keyring is not None and verif.status != "valid_and_signed":
                raise ValueError(
                    f"REFUSED: manifest signature did not verify against keyring ({verif.status})"
                )
            is_signed_manifest = True
            signing_algorithm = sig.algorithm

    payload_bytes = canonical_json_bytes(raw_obj)
    return ValidatedDeliveryArtifact(
        schema_version=artifact_schema,
        is_signed_manifest=is_signed_manifest,
        signing_algorithm=signing_algorithm,
        payload_bytes=payload_bytes,
    )


def negotiate_delivery_format(
    capabilities: ReceiverCapabilities,
    *,
    artifact_schema: str,
    alternate_schemas: Sequence[str] = (),
    is_signed: bool = False,
    signing_algorithm: str | None = None,
) -> DeliveryNegotiationResult:
    """Select a compatible format without silently downgrading semantic authority.

    ``alternate_schemas`` may only contain semantically equivalent representations (never a lossy
    downgrade that strips V2 fault kinds or replay uncertainty).
    """
    if capabilities.require_signed_manifest and (
        not is_signed or artifact_schema != SIGNED_MANIFEST_SCHEMA
    ):
        return DeliveryNegotiationResult(
            compatible=False,
            reason="Receiver requires a verified SignedEvidenceManifest, but artifact is unsigned.",
        )
    if (
        is_signed
        and signing_algorithm is not None
        and capabilities.supported_signing_algorithms
        and signing_algorithm not in capabilities.supported_signing_algorithms
    ):
        return DeliveryNegotiationResult(
            compatible=False,
            reason=(
                f"Receiver does not support signing algorithm {signing_algorithm!r}; "
                f"supported: {capabilities.supported_signing_algorithms}"
            ),
        )

    supported = set(capabilities.supported_schemas)
    if artifact_schema in supported:
        return DeliveryNegotiationResult(
            compatible=True,
            selected_schema=artifact_schema,
            reason=f"Exact schema match: {artifact_schema}",
        )
    for alt in alternate_schemas:
        if alt in supported:
            return DeliveryNegotiationResult(
                compatible=True,
                selected_schema=alt,
                reason=f"Equivalent supported schema selected: {alt}",
            )
    return DeliveryNegotiationResult(
        compatible=False,
        reason=(
            f"Receiver supports {sorted(supported)}, which does not include {artifact_schema!r}. "
            "Silent semantic downgrade refused."
        ),
        downgrade_refused=True,
    )


def compute_delivery_id(payload_bytes: bytes, destination_url: str) -> str:
    h = hashlib.sha256(payload_bytes + b"|" + destination_url.encode("utf-8")).hexdigest()[:24]
    return f"mbd_{h}"


def discover_receiver_capabilities(
    capabilities_url: str,
    *,
    authorized_origins: Sequence[str],
    bearer_token: str | None = None,
    timeout_seconds: float = 10.0,
) -> ReceiverCapabilities:
    """Fetch ``ReceiverCapabilities`` from an explicitly authorized destination origin."""
    origin = _origin_of(capabilities_url)
    allowed = {_origin_of(o) for o in authorized_origins}
    if origin not in allowed:
        raise PermissionError(
            f"destination origin {origin!r} is not in authorized_origins {sorted(allowed)}"
        )
    headers: dict[str, str] = {"Accept": "application/json"}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    with httpx2.Client(follow_redirects=False, timeout=timeout_seconds) as client:
        resp = client.get(capabilities_url, headers=headers)
    if resp.status_code != 200:
        raise RuntimeError(f"capabilities discovery returned HTTP {resp.status_code}")
    return ReceiverCapabilities.model_validate_json(resp.text)


def deliver_evidence(
    *,
    artifact_path: Path,
    destination_url: str,
    authorized_origins: Sequence[str],
    capabilities: ReceiverCapabilities,
    keyring: TrustedKeyRing | None = None,
    bearer_token: str | None = None,
    dry_run: bool = False,
    timeout_seconds: float = 15.0,
) -> DeliveryResult:
    """Deliver a validated, redacted evidence artifact after origin check and negotiation."""
    origin = _origin_of(destination_url)
    allowed = {_origin_of(o) for o in authorized_origins}

    validated = validate_deliverable_artifact(
        artifact_path,
        keyring=keyring,
        require_signed_manifest=capabilities.require_signed_manifest,
    )
    artifact_schema = validated.schema_version
    payload_bytes = validated.payload_bytes
    delivery_id = compute_delivery_id(payload_bytes, destination_url)

    if origin not in allowed:
        return DeliveryResult(
            status="unauthorized_destination",
            delivery_id=delivery_id,
            destination_origin=origin,
            detail=(
                f"Origin {origin!r} is not explicitly authorized. Pass --authorized-origin "
                f"{origin} to authorize delivery."
            ),
        )

    neg = negotiate_delivery_format(
        capabilities,
        artifact_schema=artifact_schema,
        is_signed=validated.is_signed_manifest,
        signing_algorithm=validated.signing_algorithm,
    )
    if not neg.compatible:
        return DeliveryResult(
            status="incompatible",
            delivery_id=delivery_id,
            destination_origin=origin,
            detail=neg.reason,
        )

    if len(payload_bytes) > capabilities.max_payload_bytes:
        return DeliveryResult(
            status="payload_too_large",
            delivery_id=delivery_id,
            destination_origin=origin,
            selected_schema=neg.selected_schema,
            detail=(
                f"Payload {len(payload_bytes)} bytes exceeds receiver limit "
                f"{capabilities.max_payload_bytes} bytes."
            ),
        )

    if dry_run:
        return DeliveryResult(
            status="dry_run_ready",
            delivery_id=delivery_id,
            destination_origin=origin,
            selected_schema=neg.selected_schema,
            detail="Negotiated successfully (dry-run; no HTTP request sent).",
        )

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "X-Moody-Delivery-Id": delivery_id,
        "X-Moody-Schema-Version": artifact_schema,
    }
    if capabilities.supports_idempotency_key:
        headers["Idempotency-Key"] = delivery_id
    if capabilities.auth_scheme == "bearer" and bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    elif capabilities.auth_scheme == "header_token" and bearer_token:
        headers["X-API-Token"] = bearer_token

    try:
        with httpx2.Client(follow_redirects=False, timeout=timeout_seconds) as client:
            resp = client.post(destination_url, content=payload_bytes, headers=headers)
    except httpx2.HTTPError as exc:
        # Never retry blindly; mark uncertain cleanly without printing secrets.
        return DeliveryResult(
            status="uncertain",
            delivery_id=delivery_id,
            destination_origin=origin,
            selected_schema=neg.selected_schema,
            detail=f"Transport error ({type(exc).__name__}); delivery outcome is uncertain.",
        )

    if 300 <= resp.status_code < 400:
        return DeliveryResult(
            status="rejected",
            delivery_id=delivery_id,
            destination_origin=origin,
            selected_schema=neg.selected_schema,
            http_status=resp.status_code,
            detail=f"Redirect HTTP {resp.status_code} refused (redirects are never followed).",
        )
    if resp.status_code in (200, 201, 202):
        return DeliveryResult(
            status="delivered",
            delivery_id=delivery_id,
            destination_origin=origin,
            selected_schema=neg.selected_schema,
            http_status=resp.status_code,
            detail=f"Accepted by receiver with HTTP {resp.status_code}.",
        )
    if resp.status_code == capabilities.duplicate_status_code:
        return DeliveryResult(
            status="duplicate",
            delivery_id=delivery_id,
            destination_origin=origin,
            selected_schema=neg.selected_schema,
            http_status=resp.status_code,
            detail=f"Receiver reported duplicate delivery (HTTP {resp.status_code}).",
        )
    return DeliveryResult(
        status="rejected",
        delivery_id=delivery_id,
        destination_origin=origin,
        selected_schema=neg.selected_schema,
        http_status=resp.status_code,
        detail=f"Receiver rejected payload with HTTP {resp.status_code}.",
    )
