"""Capability-negotiated external evidence delivery (Section 11).

Generic, application-neutral HTTP delivery interface:
- Discovers or accepts a ``ReceiverCapabilities`` contract advertising supported schemas,
  payload limits, authentication scheme, signing algorithms, and idempotency support.
- Negotiates a mutually compatible schema without silent semantic downgrades.
- Requires explicit destination origin authorization (refuses unauthorized hosts).
- Sends once with ``follow_redirects=False`` and a stable ``Idempotency-Key``; never prints
  credentials; classifies timeouts/network drops explicitly as ``uncertain`` without blind retry.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field

from moody_blues.evidence.canonical import canonical_json_bytes

RECEIVER_CAPABILITIES_SCHEMA = "moody_blues.receiver_capabilities.v1"


class ReceiverCapabilities(BaseModel):
    """Advertised ingestion capabilities of an external evidence receiver."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["moody_blues.receiver_capabilities.v1"] = RECEIVER_CAPABILITIES_SCHEMA
    receiver_name: str = Field(min_length=1, max_length=128)
    receiver_version: str = Field(default="1.0.0", min_length=1, max_length=64)
    ingest_path: str = Field(default="/ingest", min_length=1, max_length=256)
    supported_schemas: list[str] = Field(min_length=1, max_length=32)
    max_payload_bytes: int = Field(default=5_242_880, ge=1_024, le=104_857_600)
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


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        raise ValueError(f"invalid URL: {url!r}")
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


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
    if capabilities.require_signed_manifest and not is_signed:
        return DeliveryNegotiationResult(
            compatible=False,
            reason="Receiver requires a signed manifest, but artifact is unsigned.",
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
    with httpx.Client(follow_redirects=False, timeout=timeout_seconds) as client:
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
    bearer_token: str | None = None,
    dry_run: bool = False,
    timeout_seconds: float = 15.0,
) -> DeliveryResult:
    """Deliver a redacted evidence artifact after origin check and capability negotiation."""
    origin = _origin_of(destination_url)
    allowed = {_origin_of(o) for o in authorized_origins}
    raw_parsed = json.loads(artifact_path.read_text(encoding="utf-8"))
    if not isinstance(raw_parsed, dict):
        raise TypeError("evidence artifact must be a JSON object")
    raw_obj = cast("dict[str, Any]", raw_parsed)
    if raw_obj.get("contains_unredacted_payloads") is not False:
        raise ValueError(
            "REFUSED: artifact does not declare contains_unredacted_payloads=false (raw cassettes "
            "and unredacted records are never delivered)"
        )
    artifact_schema = str(raw_obj.get("schema_version", ""))
    payload_bytes = canonical_json_bytes(raw_obj)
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

    sig_raw = raw_obj.get("signature")
    is_signed = isinstance(sig_raw, dict)
    sig_alg = str(cast("dict[str, Any]", sig_raw).get("algorithm")) if is_signed else None
    neg = negotiate_delivery_format(
        capabilities,
        artifact_schema=artifact_schema,
        is_signed=is_signed,
        signing_algorithm=sig_alg,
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
        with httpx.Client(follow_redirects=False, timeout=timeout_seconds) as client:
            resp = client.post(destination_url, content=payload_bytes, headers=headers)
    except httpx.HTTPError as exc:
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
