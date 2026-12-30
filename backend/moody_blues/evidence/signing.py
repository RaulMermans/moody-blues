"""Ed25519 cryptographic signing, key rotation, revocation, and signed manifests (TD-12).

Explicitly separates:
1. Content integrity (SHA-256 artifact digests)
2. Cryptographic producer attribution (Ed25519 signature over canonical manifest payload)
3. Trusted execution provenance (declared trust_model & config fingerprints)
4. Authoritative committed-state verification (TruthOracle only)
5. External assertions (ProtocolOracle / owner declarations)
6. Independent evaluation (offline verifier checking evidence without executing code)

A valid signature proves only that the holder of the corresponding private key signed those exact
canonical bytes; it does NOT establish that any producer claim is true.
"""

from __future__ import annotations

import base64
import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from moody_blues.contracts.campaigns import CampaignEvidenceExport
from moody_blues.evidence.canonical import (
    CANONICAL_FORMAT_SPEC,
    CanonicalFormat,
    canonical_json_bytes,
    canonical_sha256,
)

SIGNED_MANIFEST_SCHEMA = "moody_blues.signed_manifest.v1"
TRUSTED_KEYRING_SCHEMA = "moody_blues.trusted_keyring.v1"

AUTHORITY_DISTINCTIONS: dict[str, str] = {
    "content_integrity": (
        "SHA-256 hashes over canonical payloads and artifacts detect alteration or damage."
    ),
    "cryptographic_producer_attribution": (
        "Ed25519 signature binds the canonical manifest to a producer key_id; it does NOT prove "
        "that claims inside the evidence are true."
    ),
    "trusted_execution_provenance": (
        "Records whether execution ran in trusted_world_engine, isolated_sandbox, or "
        "trusted_operator_host."
    ),
    "authoritative_committed_state": (
        "Established ONLY by TruthOracle inspecting read-only synthetic world committed state."
    ),
    "external_assertions": (
        "ProtocolOracle observations and owner-confirmed manifests reflect observed interactions, "
        "never authoritative external business completion."
    ),
    "independent_evaluation": (
        "Offline verification validates structure, hashes, accounting, and signatures without "
        "executing any embedded commands."
    ),
}


class _EvidenceModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PublicKeyRecord(_EvidenceModel):
    """One producer public key entry in a trusted keyring (supports rotation & revocation)."""

    key_id: str = Field(pattern=r"^mbk_[0-9a-f]{16}$")
    producer_id: str = Field(min_length=1, max_length=128)
    algorithm: Literal["Ed25519"] = "Ed25519"
    public_key_pem: str = Field(min_length=1)
    created_at_utc: AwareDatetime
    revoked: bool = False
    revoked_at_utc: AwareDatetime | None = None
    revocation_reason: str | None = None


class TrustedKeyRing(_EvidenceModel):
    """Versioned set of trusted producer public keys supporting rotation and explicit revocation."""

    schema_version: Literal["moody_blues.trusted_keyring.v1"] = TRUSTED_KEYRING_SCHEMA
    keys: list[PublicKeyRecord] = Field(default_factory=list[PublicKeyRecord])

    def lookup(self, key_id: str) -> PublicKeyRecord | None:
        for rec in self.keys:
            if rec.key_id == key_id:
                return rec
        return None


class ManifestArtifactEntry(_EvidenceModel):
    """One content-addressed artifact covered by a signed campaign evidence manifest."""

    role: Literal["campaign_export", "campaign_report", "run_evidence", "proxy_bundle", "other"]
    path: str = Field(min_length=1, max_length=256)
    schema_version: str = Field(min_length=1, max_length=128)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    byte_size: int = Field(ge=0)


class EvidenceSignatureBlock(_EvidenceModel):
    """Detached-style signature block embedded over the canonical unsigned manifest payload."""

    algorithm: Literal["Ed25519"] = "Ed25519"
    canonical_format: CanonicalFormat = CANONICAL_FORMAT_SPEC
    key_id: str = Field(pattern=r"^mbk_[0-9a-f]{16}$")
    producer_id: str = Field(min_length=1, max_length=128)
    signed_at_utc: AwareDatetime
    payload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    signature_b64: str = Field(min_length=16)


class SignedEvidenceManifest(_EvidenceModel):
    """Versioned campaign evidence manifest supporting optional Ed25519 producer attribution."""

    schema_version: Literal["moody_blues.signed_manifest.v1"] = SIGNED_MANIFEST_SCHEMA
    manifest_id: str = Field(pattern=r"^mbm_[0-9a-f]{16}$")
    campaign_id: str
    campaign_spec_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    environment_fingerprint: str
    execution_config_fingerprints: dict[str, str] = Field(default_factory=dict[str, str])
    producer_id: str = Field(min_length=1, max_length=128)
    created_at_utc: AwareDatetime
    contains_unredacted_payloads: Literal[False] = False
    artifacts: list[ManifestArtifactEntry] = Field(min_length=1)
    authority_distinctions: dict[str, str] = Field(
        default_factory=lambda: dict(AUTHORITY_DISTINCTIONS)
    )
    signature_claim_boundary: str = (
        "A valid signature establishes cryptographic producer attribution and canonical content "
        "integrity only; it does NOT prove that any claim or verdict is independently true."
    )
    signature: EvidenceSignatureBlock | None = None

    def unsigned_payload(self) -> dict[str, object]:
        data = self.model_dump(mode="json")
        data.pop("signature", None)
        return data


def public_key_id(public_key: Ed25519PublicKey) -> str:
    raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return "mbk_" + hashlib.sha256(raw).hexdigest()[:16]


def generate_signing_keypair(
    out_dir: Path,
    *,
    producer_id: str,
) -> tuple[Path, Path, PublicKeyRecord]:
    """Generate a new Ed25519 producer keypair (private key written 0600, never exported)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    kid = public_key_id(pub)

    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_pem = pub.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )

    priv_path = out_dir / f"{kid}.private.pem"
    pub_path = out_dir / f"{kid}.public.pem"

    fd = os.open(str(priv_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        os.write(fd, priv_pem)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(priv_path, 0o600)

    pub_path.write_bytes(pub_pem)
    record = PublicKeyRecord(
        key_id=kid,
        producer_id=producer_id,
        public_key_pem=pub_pem.decode("ascii"),
        created_at_utc=datetime.now(UTC),
    )
    return priv_path, pub_path, record


def revoke_key(keyring: TrustedKeyRing, key_id: str, *, reason: str) -> TrustedKeyRing:
    """Return an updated keyring with ``key_id`` explicitly marked revoked."""
    updated: list[PublicKeyRecord] = []
    found = False
    for rec in keyring.keys:
        if rec.key_id == key_id:
            found = True
            updated.append(
                rec.model_copy(
                    update={
                        "revoked": True,
                        "revoked_at_utc": datetime.now(UTC),
                        "revocation_reason": reason,
                    }
                )
            )
        else:
            updated.append(rec)
    if not found:
        raise KeyError(f"key_id {key_id!r} not found in keyring")
    return keyring.model_copy(update={"keys": updated})


def build_campaign_manifest(
    *,
    export_bundle: CampaignEvidenceExport,
    export_path: Path,
    producer_id: str,
    extra_artifacts: list[
        tuple[Literal["campaign_report", "run_evidence", "proxy_bundle", "other"], Path, str]
    ]
    | None = None,
    base_dir: Path | None = None,
) -> SignedEvidenceManifest:
    """Build an unsigned ``SignedEvidenceManifest`` binding a campaign export and artifacts."""
    root = base_dir or export_path.parent
    raw_export = export_path.read_bytes()
    artifacts: list[ManifestArtifactEntry] = [
        ManifestArtifactEntry(
            role="campaign_export",
            path=str(export_path.relative_to(root))
            if export_path.is_relative_to(root)
            else export_path.name,
            schema_version=export_bundle.schema_version,
            sha256=hashlib.sha256(raw_export).hexdigest(),
            byte_size=len(raw_export),
        )
    ]
    for role, art_path, schema_ver in extra_artifacts or []:
        data = art_path.read_bytes()
        rel = str(art_path.relative_to(root)) if art_path.is_relative_to(root) else art_path.name
        artifacts.append(
            ManifestArtifactEntry(
                role=role,
                path=rel,
                schema_version=schema_ver,
                sha256=hashlib.sha256(data).hexdigest(),
                byte_size=len(data),
            )
        )
    seed_hash = hashlib.sha256(
        f"{export_bundle.campaign_id}:{export_bundle.campaign_spec_sha256}:{artifacts[0].sha256}".encode()
    ).hexdigest()[:16]
    return SignedEvidenceManifest(
        manifest_id=f"mbm_{seed_hash}",
        campaign_id=export_bundle.campaign_id,
        campaign_spec_sha256=export_bundle.campaign_spec_sha256,
        environment_fingerprint=export_bundle.environment_fingerprint,
        execution_config_fingerprints=dict(export_bundle.execution_config_fingerprints),
        producer_id=producer_id,
        created_at_utc=datetime.now(UTC),
        artifacts=artifacts,
    )


def sign_manifest(
    manifest: SignedEvidenceManifest,
    *,
    private_key_path: Path,
    producer_id: str | None = None,
    canonical_format: CanonicalFormat = CANONICAL_FORMAT_SPEC,
) -> SignedEvidenceManifest:
    """Sign ``manifest`` canonically using an Ed25519 private key PEM file."""
    loaded = serialization.load_pem_private_key(private_key_path.read_bytes(), password=None)
    if not isinstance(loaded, Ed25519PrivateKey):
        raise TypeError("signing key must be an Ed25519 private key")
    pub = loaded.public_key()
    kid = public_key_id(pub)
    eff_producer = producer_id or manifest.producer_id
    unsigned = manifest.model_copy(update={"producer_id": eff_producer, "signature": None})
    payload_bytes = canonical_json_bytes(
        unsigned.unsigned_payload(), canonical_format=canonical_format
    )
    payload_sha = canonical_sha256(unsigned.unsigned_payload(), canonical_format=canonical_format)
    sig_bytes = loaded.sign(payload_bytes)
    sig_block = EvidenceSignatureBlock(
        canonical_format=canonical_format,
        key_id=kid,
        producer_id=eff_producer,
        signed_at_utc=datetime.now(UTC),
        payload_sha256=payload_sha,
        signature_b64=base64.b64encode(sig_bytes).decode("ascii"),
    )
    return unsigned.model_copy(update={"signature": sig_block})


def verify_manifest_signature(
    manifest: SignedEvidenceManifest,
    *,
    keyring: TrustedKeyRing | None,
) -> tuple[
    Literal[
        "valid_and_signed",
        "valid_unsigned",
        "unknown_signer",
        "revoked_signer",
        "invalid_signature",
    ],
    str,
]:
    """Verify Ed25519 signature over canonical manifest payload without executing anything."""
    sig = manifest.signature
    if sig is None:
        return "valid_unsigned", "Manifest has no cryptographic signature (unsigned evidence)."

    expected_sha = canonical_sha256(
        manifest.unsigned_payload(), canonical_format=sig.canonical_format
    )
    if sig.payload_sha256 != expected_sha:
        return (
            "invalid_signature",
            "Canonical manifest payload SHA-256 does not match signature block payload_sha256.",
        )

    if keyring is None:
        return "unknown_signer", f"Signed by {sig.key_id}, but no trusted keyring was provided."

    key_rec = keyring.lookup(sig.key_id)
    if key_rec is None:
        return "unknown_signer", f"Signer key_id {sig.key_id!r} is not in the trusted keyring."
    if key_rec.revoked:
        reason = key_rec.revocation_reason or "no reason given"
        return "revoked_signer", f"Signer key_id {sig.key_id!r} is revoked ({reason})."

    try:
        loaded_pub = serialization.load_pem_public_key(key_rec.public_key_pem.encode("ascii"))
        if not isinstance(loaded_pub, Ed25519PublicKey):
            return "invalid_signature", "Keyring entry is not a valid Ed25519 public key."
        if public_key_id(loaded_pub) != sig.key_id:
            return "invalid_signature", "Keyring public key does not match declared key_id."
        sig_bytes = base64.b64decode(sig.signature_b64, validate=True)
        loaded_pub.verify(
            sig_bytes,
            canonical_json_bytes(
                manifest.unsigned_payload(), canonical_format=sig.canonical_format
            ),
        )
    except (InvalidSignature, ValueError, TypeError) as exc:
        return "invalid_signature", f"Ed25519 signature verification failed: {type(exc).__name__}"

    return (
        "valid_and_signed",
        f"Valid Ed25519 signature verified against trusted key {sig.key_id} "
        f"({key_rec.producer_id}).",
    )
