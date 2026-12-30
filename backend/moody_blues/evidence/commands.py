"""CLI commands for cryptographic signing, offline campaign verification, schemas & delivery.

Commands:
  evidence-keygen   Generate an Ed25519 producer keypair (0600 private key) and update keyring.
  campaign-sign     Create and Ed25519-sign a manifest over a campaign evidence export.
  campaign-verify   Read-only offline verification of campaign exports and signed manifests.
  evidence-deliver  Capability-negotiated external HTTP delivery with explicit origin auth.
  contracts-export  Export deterministic Draft 2020-12 JSON Schemas for all public contracts.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from moody_blues.contracts.campaigns import CampaignEvidenceExport
from moody_blues.evidence.delivery import (
    ReceiverCapabilities,
    deliver_evidence,
    discover_receiver_capabilities,
)
from moody_blues.evidence.schemas import export_all_schemas
from moody_blues.evidence.signing import (
    TrustedKeyRing,
    build_campaign_manifest,
    generate_signing_keypair,
    sign_manifest,
)
from moody_blues.evidence.verify import verify_campaign_bundle

COMMANDS = frozenset(
    {
        "evidence-keygen",
        "campaign-sign",
        "campaign-verify",
        "evidence-deliver",
        "contracts-export",
    }
)


def add_parsers(sub: argparse._SubParsersAction[Any]) -> None:  # pyright: ignore[reportPrivateUsage]
    kg = sub.add_parser("evidence-keygen", help="Generate an Ed25519 evidence signing keypair")
    kg.add_argument("--out-dir", type=Path, required=True)
    kg.add_argument("--producer-id", required=True)
    kg.add_argument("--keyring-out", type=Path, help="Create or append public key to keyring JSON")
    kg.add_argument("--json", action="store_true")

    cs = sub.add_parser("campaign-sign", help="Build and Ed25519-sign a campaign manifest")
    cs.add_argument("--export", type=Path, required=True, help="CampaignEvidenceExport JSON")
    cs.add_argument("--private-key", type=Path, required=True, help="Ed25519 private key PEM")
    cs.add_argument("--producer-id", required=True)
    cs.add_argument("--out", type=Path, required=True, help="Output signed manifest JSON path")
    cs.add_argument("--json", action="store_true")

    cv = sub.add_parser("campaign-verify", help="Read-only offline campaign evidence verification")
    cv.add_argument("--target", type=Path, required=True, help="Manifest JSON, export JSON, or dir")
    cv.add_argument("--keyring", type=Path, help="TrustedKeyRing JSON for signature verification")
    cv.add_argument("--require-signature", action="store_true")
    cv.add_argument("--json", action="store_true")

    ed = sub.add_parser("evidence-deliver", help="Capability-negotiated external evidence delivery")
    ed.add_argument("--artifact", type=Path, required=True, help="Redacted evidence JSON to send")
    ed.add_argument("--url", required=True, help="Receiver ingest URL")
    ed.add_argument(
        "--authorized-origin",
        action="append",
        required=True,
        help="Explicitly authorized destination origin (e.g. http://127.0.0.1:8787)",
    )
    cap_src = ed.add_mutually_exclusive_group(required=True)
    cap_src.add_argument("--capabilities-url", help="Receiver capabilities endpoint URL")
    cap_src.add_argument("--capabilities-file", type=Path, help="Local ReceiverCapabilities JSON")
    ed.add_argument("--token-env", help="Env var holding bearer/header token (never printed)")
    ed.add_argument(
        "--keyring",
        type=Path,
        help="Optional TrustedKeyRing JSON for pre-delivery signed-manifest verification",
    )
    ed.add_argument("--dry-run", action="store_true")
    ed.add_argument("--json", action="store_true")

    ce = sub.add_parser(
        "contracts-export", help="Export JSON Schema artifacts for public contracts"
    )
    ce.add_argument("--out-dir", type=Path, default=Path("docs/contracts"))
    ce.add_argument("--json", action="store_true")


def run(args: argparse.Namespace) -> int:
    try:
        if args.command == "evidence-keygen":
            return _cmd_keygen(args)
        if args.command == "campaign-sign":
            return _cmd_sign(args)
        if args.command == "campaign-verify":
            return _cmd_verify(args)
        if args.command == "evidence-deliver":
            return _cmd_deliver(args)
        if args.command == "contracts-export":
            return _cmd_contracts_export(args)
    except (OSError, PermissionError, RuntimeError, ValueError) as exc:
        print(
            json.dumps({"error": type(exc).__name__, "message": str(exc)}, indent=2),
            file=sys.stderr,
        )
        return 2
    return 2


def _cmd_keygen(args: argparse.Namespace) -> int:
    priv_path, pub_path, rec = generate_signing_keypair(args.out_dir, producer_id=args.producer_id)
    if args.keyring_out is not None:
        if args.keyring_out.is_file():
            existing = TrustedKeyRing.model_validate_json(
                args.keyring_out.read_text(encoding="utf-8")
            )
            ring = existing.model_copy(update={"keys": [*existing.keys, rec]})
        else:
            ring = TrustedKeyRing(keys=[rec])
        args.keyring_out.parent.mkdir(parents=True, exist_ok=True)
        args.keyring_out.write_text(ring.model_dump_json(indent=2) + "\n", encoding="utf-8")
    payload = {
        "key_id": rec.key_id,
        "producer_id": rec.producer_id,
        "private_key_path": str(priv_path),
        "public_key_path": str(pub_path),
        "keyring_path": str(args.keyring_out) if args.keyring_out else None,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Generated Ed25519 keypair {rec.key_id} for {rec.producer_id} in {args.out_dir}")
    return 0


def _cmd_sign(args: argparse.Namespace) -> int:
    export = CampaignEvidenceExport.model_validate_json(args.export.read_text(encoding="utf-8"))
    manifest = build_campaign_manifest(
        export_bundle=export,
        export_path=args.export,
        producer_id=args.producer_id,
        base_dir=args.out.parent,
    )
    signed = sign_manifest(
        manifest,
        private_key_path=args.private_key,
        producer_id=args.producer_id,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(signed.model_dump_json(indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(signed.model_dump_json(indent=2))
    else:
        kid = signed.signature.key_id if signed.signature else "unsigned"
        print(f"Signed manifest {signed.manifest_id} with key {kid} -> {args.out}")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    keyring = (
        TrustedKeyRing.model_validate_json(args.keyring.read_text(encoding="utf-8"))
        if args.keyring is not None
        else None
    )
    result = verify_campaign_bundle(
        args.target,
        keyring=keyring,
        require_signature=bool(args.require_signature),
    )
    if args.json:
        print(result.model_dump_json(indent=2))
    else:
        print(
            f"status={result.status} exit_code={result.exit_code} "
            f"campaign={result.campaign_id} signer={result.signer_key_id or 'none'}"
        )
        for issue in result.issues:
            print(f"  [{issue.code}] {issue.message}")
    return result.exit_code


def _cmd_deliver(args: argparse.Namespace) -> int:
    token = os.environ.get(args.token_env) if args.token_env else None
    if args.capabilities_file is not None:
        caps = ReceiverCapabilities.model_validate_json(
            args.capabilities_file.read_text(encoding="utf-8")
        )
    else:
        caps = discover_receiver_capabilities(
            args.capabilities_url,
            authorized_origins=args.authorized_origin,
            bearer_token=token,
        )
    keyring = (
        TrustedKeyRing.model_validate_json(args.keyring.read_text(encoding="utf-8"))
        if args.keyring is not None
        else None
    )
    res = deliver_evidence(
        artifact_path=args.artifact,
        destination_url=args.url,
        authorized_origins=args.authorized_origin,
        capabilities=caps,
        keyring=keyring,
        bearer_token=token,
        dry_run=bool(args.dry_run),
    )
    if args.json:
        print(res.model_dump_json(indent=2))
    else:
        print(
            f"delivery={res.status} id={res.delivery_id} schema={res.selected_schema}: {res.detail}"
        )
    return 0 if res.status in ("delivered", "duplicate", "dry_run_ready") else 1


def _cmd_contracts_export(args: argparse.Namespace) -> int:
    paths = export_all_schemas(args.out_dir)
    if args.json:
        print(json.dumps({"count": len(paths), "files": [str(p) for p in paths]}, indent=2))
    else:
        print(f"Exported {len(paths)} JSON Schema artifacts to {args.out_dir}")
    return 0
