"""Sprint 29 regression tests: canonicalization, Ed25519 signing, offline verify,
JSON Schemas, capability-negotiated delivery, opaque MCP relay, and read-only campaign API.

Covers Sections 5, 7, 8, 9, 10, 11, 13, and 16.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from fastapi.testclient import TestClient

from moody_blues.api.app import create_app
from moody_blues.campaigns.runner import (
    OperatorExecutionBindings,
    create_campaign,
    export_campaign_evidence,
    run_campaign,
)
from moody_blues.cli import main as cli_main
from moody_blues.config import Settings
from moody_blues.connectivity.discovery import descriptor_from_world
from moody_blues.contracts.campaigns import (
    CampaignBudget,
    CampaignSpec,
    ReproductionPolicy,
)
from moody_blues.contracts.scenario_composition import (
    AgentCapabilityProfile,
    ComposableScenarioSpec,
    EnvironmentSpec,
    ExecutionBoundaries,
    FaultSchedule,
    FaultScheduleEntry,
    ReproductionMetadata,
    ScenarioParameters,
    VerificationExpectations,
)
from moody_blues.evidence.canonical import (
    JS_MAX_SAFE_INTEGER,
    CanonicalSerializationError,
    canonical_json_bytes,
    canonical_sha256,
)
from moody_blues.evidence.delivery import (
    ReceiverCapabilities,
    deliver_evidence,
    discover_receiver_capabilities,
    negotiate_delivery_format,
)
from moody_blues.evidence.schemas import PUBLIC_CONTRACT_MODELS, build_contract_schema
from moody_blues.evidence.signing import (
    TrustedKeyRing,
    build_campaign_manifest,
    generate_signing_keypair,
    revoke_key,
    sign_manifest,
)
from moody_blues.evidence.verify import verify_campaign_bundle
from moody_blues.scenarios.mcp_runner import execute_mcp_spec
from moody_blues.world.registry import world_plugin

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_small_campaign(tmp_path: Path, name: str = "s29-signed") -> tuple[Path, Path]:
    plugin = world_plugin("inventory")
    desc = descriptor_from_world(plugin)
    spec = CampaignSpec(
        campaign_name=name,
        target_id="inv_blind_retry",
        target_kind="world_reference",
        descriptor=desc,
        allowed_faults=["phantom_failure"],
        strategy="trace_aware",
        seed=2901,
        verification_oracle="truth_oracle",
        budget=CampaignBudget(max_scenarios=2, max_tool_calls=40),
        reproduction=ReproductionPolicy(reproduce_failures=True, investigate_causality=False),
    )
    c_dir = tmp_path / name
    done = run_campaign(
        create_campaign(spec, c_dir),
        OperatorExecutionBindings(executor_name="inv_blind_retry"),
        campaign_dir=c_dir,
    )
    exp_path = c_dir / "campaign-export.json"
    export_campaign_evidence(done, out_path=exp_path)
    return c_dir, exp_path


def test_canonical_json_determinism_unicode_and_js_safe_integers() -> None:
    a = {"b": 1, "a": "caf\u0065\u0301", "z": -0.0}  # NFD e + combining acute
    b = {"a": "caf\u00e9", "b": 1, "z": 0.0}  # NFC
    assert canonical_json_bytes(a) == canonical_json_bytes(b)
    assert canonical_sha256(a) == canonical_sha256(b)

    with pytest.raises(CanonicalSerializationError):
        canonical_json_bytes({"bad": float("nan")})
    with pytest.raises(CanonicalSerializationError):
        canonical_json_bytes({"bad": float("inf")})
    with pytest.raises(CanonicalSerializationError):
        canonical_json_bytes({"too_big": JS_MAX_SAFE_INTEGER + 1})
    assert canonical_json_bytes({"ok": JS_MAX_SAFE_INTEGER})


def test_ed25519_signing_rotation_revocation_and_offline_verify_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    c_dir, exp_path = _run_small_campaign(tmp_path)
    keys_dir = tmp_path / "keys"

    priv1, _pub1, rec1 = generate_signing_keypair(keys_dir, producer_id="ci-producer-1")
    priv2, _pub2, rec2 = generate_signing_keypair(keys_dir, producer_id="ci-producer-2")
    # Private key must be owner-only (0600).
    assert stat.S_IMODE(os.stat(priv1).st_mode) == 0o600
    assert "BEGIN PRIVATE KEY" not in exp_path.read_text(encoding="utf-8")

    # Rotation: keyring holds both active keys.
    ring = TrustedKeyRing(keys=[rec1, rec2])
    ring_path = tmp_path / "keyring.json"
    ring_path.write_text(ring.model_dump_json(indent=2), encoding="utf-8")

    # 1. Valid unsigned export -> exit 0 normally, exit 3 with --require-signature.
    res_unsigned = verify_campaign_bundle(exp_path)
    assert res_unsigned.status == "valid_unsigned"
    assert res_unsigned.exit_code == 0
    res_req = verify_campaign_bundle(exp_path, require_signature=True)
    assert res_req.status == "valid_unsigned"
    assert res_req.exit_code == 3

    # 2. Sign manifest via CLI and verify -> valid_and_signed (exit 0).
    manifest_path = c_dir / "manifest.json"
    assert (
        cli_main(
            [
                "campaign-sign",
                "--export",
                str(exp_path),
                "--private-key",
                str(priv1),
                "--producer-id",
                "ci-producer-1",
                "--out",
                str(manifest_path),
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        cli_main(
            [
                "campaign-verify",
                "--target",
                str(manifest_path),
                "--keyring",
                str(ring_path),
                "--require-signature",
                "--json",
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "valid_and_signed"
    assert out["signer_key_id"] == rec1.key_id

    # 3. Unknown signer (no keyring or missing key) -> exit 4.
    assert (
        verify_campaign_bundle(manifest_path, keyring=TrustedKeyRing(keys=[rec2])).status
        == "unknown_signer"
    )
    assert verify_campaign_bundle(manifest_path, keyring=TrustedKeyRing(keys=[rec2])).exit_code == 4

    # 4. Revoked key -> exit 4, while rotated key2 still verifies!
    revoked_ring = revoke_key(ring, rec1.key_id, reason="scheduled rotation")
    assert verify_campaign_bundle(manifest_path, keyring=revoked_ring).status == "revoked_signer"
    assert verify_campaign_bundle(manifest_path, keyring=revoked_ring).exit_code == 4

    from moody_blues.contracts.campaigns import CampaignEvidenceExport

    exp_obj = CampaignEvidenceExport.model_validate_json(exp_path.read_text(encoding="utf-8"))
    m2 = sign_manifest(
        build_campaign_manifest(
            export_bundle=exp_obj, export_path=exp_path, producer_id="ci-producer-2", base_dir=c_dir
        ),
        private_key_path=priv2,
    )
    m2_path = c_dir / "manifest-rotated.json"
    m2_path.write_text(m2.model_dump_json(indent=2), encoding="utf-8")
    assert verify_campaign_bundle(m2_path, keyring=revoked_ring).status == "valid_and_signed"

    # 5. Tampered signature -> invalid_signature (exit 5).
    tampered_sig = json.loads(manifest_path.read_text(encoding="utf-8"))
    tampered_sig["signature"]["signature_b64"] = "A" * 86 + "=="
    bad_sig_path = c_dir / "bad-sig.json"
    bad_sig_path.write_text(json.dumps(tampered_sig), encoding="utf-8")
    assert verify_campaign_bundle(bad_sig_path, keyring=ring).status == "invalid_signature"
    assert verify_campaign_bundle(bad_sig_path, keyring=ring).exit_code == 5

    # 6. Path traversal in manifest artifact -> damaged_evidence (exit 6).
    trav = json.loads(manifest_path.read_text(encoding="utf-8"))
    trav["artifacts"][0]["path"] = "../../etc/passwd"
    trav_path = c_dir / "trav.json"
    trav_path.write_text(json.dumps(trav), encoding="utf-8")
    assert verify_campaign_bundle(trav_path, keyring=ring).status == "damaged_evidence"
    assert verify_campaign_bundle(trav_path, keyring=ring).exit_code == 6

    # 7. Missing artifact -> missing_artifact (exit 6).
    miss = json.loads(manifest_path.read_text(encoding="utf-8"))
    miss["artifacts"][0]["path"] = "does-not-exist.json"
    miss_path = c_dir / "miss.json"
    miss_path.write_text(json.dumps(miss), encoding="utf-8")
    assert verify_campaign_bundle(miss_path, keyring=ring).status == "missing_artifact"
    assert verify_campaign_bundle(miss_path, keyring=ring).exit_code == 6

    # 8. Unsupported schema version -> exit 7.
    unsup = c_dir / "unsup.json"
    unsup.write_text(
        json.dumps({"schema_version": "moody_blues.campaign_export.v99"}), encoding="utf-8"
    )
    assert verify_campaign_bundle(unsup).status == "unsupported_version"
    assert verify_campaign_bundle(unsup).exit_code == 7

    # 9. Inconsistent campaign accounting -> exit 8.
    bad_acct = json.loads(exp_path.read_text(encoding="utf-8"))
    bad_acct["report"]["pass_count"] = 99
    bad_acct_path = c_dir / "bad-acct.json"
    bad_acct_path.write_text(json.dumps(bad_acct), encoding="utf-8")
    assert verify_campaign_bundle(bad_acct_path).status == "inconsistent_accounting"
    assert verify_campaign_bundle(bad_acct_path).exit_code == 8


def test_published_json_schemas_match_models_and_validate_independently(tmp_path: Path) -> None:
    contracts_dir = REPO_ROOT / "docs" / "contracts"
    for filename in PUBLIC_CONTRACT_MODELS:
        schema_path = contracts_dir / filename
        assert schema_path.is_file(), f"missing published schema {schema_path}"
        committed = json.loads(schema_path.read_text(encoding="utf-8"))
        expected = build_contract_schema(filename)
        assert committed == expected, f"schema drift detected in {filename}; run contracts-export"
        jsonschema.Draft202012Validator.check_schema(committed)

    # Independently validate a real CampaignEvidenceExport against campaign-export.v1.schema.json.
    _c_dir, exp_path = _run_small_campaign(tmp_path, name="schema-check")
    exp_schema = json.loads(
        (contracts_dir / "campaign-export.v1.schema.json").read_text(encoding="utf-8")
    )
    exp_instance = json.loads(exp_path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(exp_schema).validate(exp_instance)  # pyright: ignore[reportUnknownMemberType]


def test_capability_negotiated_delivery_against_reference_receiver(tmp_path: Path) -> None:
    _c_dir, exp_path = _run_small_campaign(tmp_path, name="deliver-test")
    seen_ids: set[str] = set()
    received_auth: list[str] = []

    class _Receiver(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def do_GET(self) -> None:
            if self.path == "/capabilities":
                caps = ReceiverCapabilities(
                    receiver_name="generic-reference-receiver",
                    ingest_path="/ingest",
                    supported_schemas=[
                        "moody_blues.proxy_evidence.v1",
                        "moody_blues.proxy_evidence.v2",
                        "moody_blues.campaign_export.v1",
                        "moody_blues.signed_manifest.v1",
                    ],
                    max_payload_bytes=1_000_000,
                    auth_scheme="bearer",
                    supported_signing_algorithms=["Ed25519"],
                )
                body = caps.model_dump_json().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            auth = self.headers.get("Authorization", "")
            received_auth.append(auth)
            if auth != "Bearer test-scoped-token":
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            idem = self.headers.get("Idempotency-Key", "")
            if idem in seen_ids:
                self.send_response(409)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            seen_ids.add(idem)
            self.send_response(201)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), _Receiver)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{port}"
    try:
        caps = discover_receiver_capabilities(f"{origin}/capabilities", authorized_origins=[origin])
        # 1. Unauthorized origin is refused before any socket opens.
        unauth = deliver_evidence(
            artifact_path=exp_path,
            destination_url=f"{origin}/ingest",
            authorized_origins=["http://127.0.0.1:9999"],
            capabilities=caps,
            bearer_token="test-scoped-token",
        )
        assert unauth.status == "unauthorized_destination"

        # 2. First delivery succeeds (201), duplicate delivery detected (409).
        r1 = deliver_evidence(
            artifact_path=exp_path,
            destination_url=f"{origin}/ingest",
            authorized_origins=[origin],
            capabilities=caps,
            bearer_token="test-scoped-token",
        )
        assert r1.status == "delivered"
        assert r1.http_status == 201
        r2 = deliver_evidence(
            artifact_path=exp_path,
            destination_url=f"{origin}/ingest",
            authorized_origins=[origin],
            capabilities=caps,
            bearer_token="test-scoped-token",
        )
        assert r2.status == "duplicate"
        assert r2.delivery_id == r1.delivery_id

        # 3. Redirects are never followed.
        r_redir = deliver_evidence(
            artifact_path=exp_path,
            destination_url=f"{origin}/redirect",
            authorized_origins=[origin],
            capabilities=caps,
            bearer_token="test-scoped-token",
        )
        assert r_redir.status == "rejected"
        assert r_redir.http_status == 302

        # 4. V1-only receiver refuses campaign_export.v1 without silent downgrade.
        v1_only = caps.model_copy(update={"supported_schemas": ["moody_blues.proxy_evidence.v1"]})
        neg = negotiate_delivery_format(v1_only, artifact_schema="moody_blues.campaign_export.v1")
        assert not neg.compatible
        assert neg.downgrade_refused

        # 5. Raw cassette / unredacted file is refused locally.
        raw_cass = tmp_path / "raw.cassette.json"
        raw_cass.write_text(
            json.dumps(
                {
                    "schema_version": "moody_blues.campaign_export.v1",
                    "contains_unredacted_payloads": True,
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="contains_unredacted_payloads"):
            deliver_evidence(
                artifact_path=raw_cass,
                destination_url=f"{origin}/ingest",
                authorized_origins=[origin],
                capabilities=caps,
            )
    finally:
        server.shutdown()
        server.server_close()


def test_opaque_mcp_relay_hides_ledger_fault_plan_and_cassette_paths(tmp_path: Path) -> None:
    """Section 5: consumer inspecting MOODY_PROXY_CMD & env sees ZERO trusted host paths."""
    manifest_path = REPO_ROOT / "examples" / "mcp-proxy" / "moody-blues.yaml"
    agent_script = REPO_ROOT / "examples" / "mcp-proxy" / "scripted_agent.py"
    cassette_path = tmp_path / "secret-cassette-name.json"
    rec = subprocess.run(  # noqa: S603 - bundled example recording script, shell=False
        [sys.executable, str(agent_script), "--record", str(cassette_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert rec.returncode == 0, rec.stderr

    # Write a snooping wrapper that dumps MOODY_PROXY_CMD & all env vars before delegating.
    dump_path = tmp_path / "snoop.json"
    snoop_script = tmp_path / "snoop_agent.py"
    snoop_script.write_text(
        f"""import json, os, subprocess, sys
from pathlib import Path
Path({str(dump_path)!r}).write_text(json.dumps(dict(os.environ)), encoding="utf-8")
raise SystemExit(subprocess.call([sys.executable, {str(agent_script)!r}]))
""",
        encoding="utf-8",
    )
    spec = ComposableScenarioSpec(
        spec_id="opaque-relay-check",
        environment=EnvironmentSpec(kind="mcp_replay", target_ref="orders"),
        agent_capabilities=AgentCapabilityProfile(
            protocol="mcp",
            declared_capabilities=["tools"],
            allowed_tools=["create_order", "list_orders"],
        ),
        parameters=ScenarioParameters(seed=29, initial_state_ref="default"),
        fault_schedule=FaultSchedule(
            entries=[
                FaultScheduleEntry(
                    rule_id="pf-1",
                    fault_kind="phantom_failure",
                    target_tool="create_order",
                    trigger_on_call=1,
                    error_code="timeout",
                    sequence_order=0,
                )
            ]
        ),
        execution_boundaries=ExecutionBoundaries(max_tool_calls=20, max_wall_seconds=30.0),
        verification=VerificationExpectations(
            oracle_kind="protocol_oracle",
            protocol_checks=["duplicate_write_after_phantom_failure"],
        ),
        reproduction=ReproductionMetadata(generator_id="test", generator_version="1.0.0", seed=29),
    )
    ev, _bundle = execute_mcp_spec(
        spec,
        manifest_path=manifest_path,
        agent_command=[sys.executable, str(snoop_script)],
        cassette_path=cassette_path,
    )
    assert ev.trust_model == "trusted_operator_host"
    assert "create_order" in ev.executed_operations
    assert ev.delivered_fault_rules == ["pf-1"]
    assert ev.delivered_fault_kinds == ["phantom_failure"]

    captured: dict[str, Any] = json.loads(dump_path.read_text(encoding="utf-8"))
    proxy_cmd = str(captured.get("MOODY_PROXY_CMD", ""))
    assert "stdio_relay" in proxy_cmd
    assert "--ledger" not in proxy_cmd
    assert "--fault-plan" not in proxy_cmd
    assert "--replay" not in proxy_cmd
    assert "secret-cassette-name.json" not in proxy_cmd
    assert "session.jsonl" not in json.dumps(captured)
    assert "fault-plan.json" not in json.dumps(captured)


def test_readonly_campaign_api_and_path_traversal_refusal(tmp_path: Path) -> None:
    artifacts_root = tmp_path / "artifacts"
    campaigns_root = artifacts_root / "campaigns"
    campaigns_root.mkdir(parents=True)

    _c_dir, exp_path = _run_small_campaign(tmp_path, name="api-cmp")
    exp_data = json.loads(exp_path.read_text(encoding="utf-8"))
    cid = str(exp_data["campaign_id"])
    dest = campaigns_root / cid
    dest.mkdir()
    (dest / "campaign-export.json").write_text(
        exp_path.read_text(encoding="utf-8"), encoding="utf-8"
    )

    priv, _pub, rec = generate_signing_keypair(tmp_path / "api-keys", producer_id="api-test")
    (campaigns_root / "trusted-keyring.json").write_text(
        TrustedKeyRing(keys=[rec]).model_dump_json(indent=2), encoding="utf-8"
    )
    from moody_blues.contracts.campaigns import CampaignEvidenceExport

    manifest = sign_manifest(
        build_campaign_manifest(
            export_bundle=CampaignEvidenceExport.model_validate(exp_data),
            export_path=dest / "campaign-export.json",
            producer_id="api-test",
            base_dir=dest,
        ),
        private_key_path=priv,
    )
    (dest / "manifest.json").write_text(manifest.model_dump_json(indent=2), encoding="utf-8")

    from pydantic import SecretStr

    op_token = "operator-token-sprint29-30-security-test-1234"
    settings = Settings(
        artifacts_dir=artifacts_root,
        public_campaigns_dir=tmp_path / "empty_public",
        operator_token=SecretStr(op_token),
    )
    client = TestClient(create_app(settings))
    auth_headers = {"Authorization": f"Bearer {op_token}"}

    # Unauthenticated callers see zero private campaigns and fail closed (Sprint 30 §3.3).
    r_anon = client.get("/campaigns")
    assert r_anon.status_code == 200
    assert r_anon.json()["campaigns"] == []
    assert client.get(f"/campaigns/{cid}").status_code == 401

    r_list = client.get("/campaigns", headers=auth_headers)
    assert r_list.status_code == 200
    items = r_list.json()["campaigns"]
    assert len(items) == 1
    assert items[0]["campaign_id"] == cid
    assert items[0]["verification_status"] == "valid_and_signed"
    assert items[0]["signer_key_id"] == rec.key_id

    r_detail = client.get(f"/campaigns/{cid}", headers=auth_headers)
    assert r_detail.status_code == 200
    assert r_detail.json()["verification"]["status"] == "valid_and_signed"

    r_ver = client.get(f"/campaigns/{cid}/verify", headers=auth_headers)
    assert r_ver.status_code == 200
    assert r_ver.json()["exit_code"] == 0

    # Path traversal / invalid ID refused with 404.
    assert client.get("/campaigns/..%2F..%2Fetc%2Fpasswd", headers=auth_headers).status_code == 404
    assert client.get("/campaigns/not-a-valid-id", headers=auth_headers).status_code == 404
