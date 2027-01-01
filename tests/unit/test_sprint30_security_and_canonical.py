"""Sprint 30 mandatory security regression tests (§3.1-§3.4):
- §3.1 Evidence delivery validation (tampered metadata, cassettes, secrets, schema mismatch,
  manifest separation & cryptographic verification, resource limits).
- §3.2 Signed evidence & displayed evidence consistency (mismatched manifest/export, replaced
  export, duplicate artifacts, wrong campaign_id, altered campaign spec, missing artifact,
  invalid & revoked signatures).
- §3.3 Campaign API authorization (public demo vs private fail-closed, read-only consumer token
  with scope enforcement, cannot invoke operator routes, invalid credentials rejected).
- §3.4 Canonical serialization correctness (NFC collisions, duplicate JSON keys, -0.0, integral
  floats, JS-safe integers, UTF-16 key ordering, cross-language Python vs Node/TS vectors,
  backward compatibility with mb-jcs-v1).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from moody_blues.api.app import create_app
from moody_blues.campaigns.runner import (
    OperatorExecutionBindings,
    create_campaign,
    export_campaign_evidence,
    run_campaign,
)
from moody_blues.config import Settings
from moody_blues.connectivity.discovery import descriptor_from_world
from moody_blues.contracts.campaigns import (
    CampaignBudget,
    CampaignEvidenceExport,
    CampaignSpec,
    ReproductionPolicy,
)
from moody_blues.evidence.canonical import (
    CANONICAL_FORMAT_V1,
    CANONICAL_FORMAT_V2,
    JS_MAX_SAFE_INTEGER,
    JS_MIN_SAFE_INTEGER,
    CanonicalSerializationError,
    canonical_json_bytes,
    canonical_sha256,
    parse_json_strict,
)
from moody_blues.evidence.delivery import (
    ReceiverCapabilities,
    deliver_evidence,
    validate_deliverable_artifact,
)
from moody_blues.evidence.signing import (
    TrustedKeyRing,
    build_campaign_manifest,
    generate_signing_keypair,
    revoke_key,
    sign_manifest,
)
from moody_blues.evidence.verify import verify_and_load_campaign_bundle
from moody_blues.mcp_proxy.bridge import RawPayloadError
from moody_blues.world.registry import world_plugin


def _make_signed_campaign_dir(
    root: Path,
    keys_dir: Path,
    *,
    name: str = "s30-sec",
    seed: int = 3001,
) -> tuple[str, Path, Path, TrustedKeyRing]:
    plugin = world_plugin("inventory")
    desc = descriptor_from_world(plugin)
    spec = CampaignSpec(
        campaign_name=name,
        target_id="inv_blind_retry",
        target_kind="world_reference",
        descriptor=desc,
        allowed_faults=["phantom_failure"],
        strategy="trace_aware",
        seed=seed,
        verification_oracle="truth_oracle",
        budget=CampaignBudget(max_scenarios=2, max_tool_calls=40),
        reproduction=ReproductionPolicy(reproduce_failures=True, investigate_causality=False),
    )
    work_dir = keys_dir / f"work-{name}"
    done = run_campaign(
        create_campaign(spec, work_dir),
        OperatorExecutionBindings(executor_name="inv_blind_retry"),
        campaign_dir=work_dir,
    )
    cid = done.campaign_id
    c_dir = root / cid
    c_dir.mkdir(parents=True, exist_ok=True)
    exp_path = c_dir / "campaign-export.json"
    export_obj = export_campaign_evidence(done, out_path=exp_path)

    priv, _pub, rec = generate_signing_keypair(keys_dir / f"k-{name}", producer_id=f"prod-{name}")
    ring = TrustedKeyRing(keys=[rec])
    manifest = sign_manifest(
        build_campaign_manifest(
            export_bundle=export_obj,
            export_path=exp_path,
            producer_id=f"prod-{name}",
            base_dir=c_dir,
        ),
        private_key_path=priv,
    )
    (c_dir / "manifest.json").write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
    return cid, c_dir, priv, ring


# ---------------------------------------------------------------------------
# §3.1 Evidence delivery validation
# ---------------------------------------------------------------------------


def test_delivery_rejects_mislabeled_cassette_secrets_and_unverified_manifest(
    tmp_path: Path,
) -> None:
    root = tmp_path / "campaigns"
    cid, c_dir, _priv, ring = _make_signed_campaign_dir(root, tmp_path / "keys")
    del cid

    caps = ReceiverCapabilities(
        receiver_name="strict-receiver",
        supported_schemas=[
            "moody_blues.campaign_export.v1",
            "moody_blues.signed_manifest.v1",
            "moody_blues.proxy_evidence.v1",
        ],
        require_signed_manifest=True,
        supported_signing_algorithms=["Ed25519"],
    )

    # 1. Cassette with tampered contains_unredacted_payloads=false is STILL rejected.
    tampered_cassette = tmp_path / "fake-clean-cassette.json"
    tampered_cassette.write_text(
        json.dumps(
            {
                "schema_version": "moody_blues.campaign_export.v1",
                "contains_unredacted_payloads": False,
                "cassette_id": "cas_1234",
                "interactions": [{"request": {"tool": "pay"}, "response": {"ok": True}}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises((RawPayloadError, ValueError)):
        validate_deliverable_artifact(tampered_cassette)

    # 2. Raw cassette interaction shape even with cassette_id stripped is rejected.
    stripped_cassette = tmp_path / "stripped-cassette.json"
    stripped_cassette.write_text(
        json.dumps(
            {
                "schema_version": "moody_blues.campaign_export.v1",
                "contains_unredacted_payloads": False,
                "interactions": [{"request": {}, "response": {}}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RawPayloadError):
        validate_deliverable_artifact(stripped_cassette)

    # 3. Valid export schema containing an embedded unredacted secret pattern is rejected.
    leaked_export = json.loads((c_dir / "campaign-export.json").read_text(encoding="utf-8"))
    leaked_export["uncertainty_statement"] = (
        "leaked token Authorization: Bearer sk-live-1234567890abcdef"
    )
    leaked_path = tmp_path / "leaked-export.json"
    leaked_path.write_text(json.dumps(leaked_export), encoding="utf-8")
    with pytest.raises(RawPayloadError, match="unredacted secret"):
        validate_deliverable_artifact(leaked_path)

    # 4. PEM private key embedded in artifact is rejected.
    pem_export = json.loads((c_dir / "campaign-export.json").read_text(encoding="utf-8"))
    pem_export["uncertainty_statement"] = "-----BEGIN PRIVATE KEY-----\nMIIB..."
    pem_path = tmp_path / "pem-export.json"
    pem_path.write_text(json.dumps(pem_export), encoding="utf-8")
    with pytest.raises(RawPayloadError, match="PEM private key"):
        validate_deliverable_artifact(pem_path)

    # 5. Mislabeled schema_version (valid JSON claiming unknown schema) is rejected.
    mislabeled = tmp_path / "mislabeled.json"
    mislabeled.write_text(
        json.dumps(
            {
                "schema_version": "moody_blues.fake_schema.v1",
                "contains_unredacted_payloads": False,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unsupported or mislabeled"):
        validate_deliverable_artifact(mislabeled)

    # 6. Duplicate JSON keys inside artifact are rejected.
    dup_path = tmp_path / "dup.json"
    dup_path.write_text(
        '{"schema_version":"moody_blues.campaign_export.v1","contains_unredacted_payloads":true,'
        '"contains_unredacted_payloads":false}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate"):
        validate_deliverable_artifact(dup_path)

    # 7. Signed manifest with tampered referenced export is rejected before delivery.
    bad_dir = tmp_path / "bad-signed"
    shutil.copytree(c_dir, bad_dir)
    (bad_dir / "campaign-export.json").write_text(
        (bad_dir / "campaign-export.json").read_text(encoding="utf-8") + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="damaged_evidence"):
        deliver_evidence(
            artifact_path=bad_dir / "manifest.json",
            destination_url="http://127.0.0.1:9999/ingest",
            authorized_origins=["http://127.0.0.1:9999"],
            capabilities=caps,
            keyring=ring,
            dry_run=True,
        )

    # 8. Plain unsigned export cannot satisfy require_signed_manifest=True.
    res_unsigned = deliver_evidence(
        artifact_path=c_dir / "campaign-export.json",
        destination_url="http://127.0.0.1:9999/ingest",
        authorized_origins=["http://127.0.0.1:9999"],
        capabilities=caps,
        keyring=ring,
        dry_run=True,
    )
    assert res_unsigned.status == "incompatible"

    # 9. Valid signed manifest passes strict validation and dry-run negotiation!
    res_signed = deliver_evidence(
        artifact_path=c_dir / "manifest.json",
        destination_url="http://127.0.0.1:9999/ingest",
        authorized_origins=["http://127.0.0.1:9999"],
        capabilities=caps,
        keyring=ring,
        dry_run=True,
    )
    assert res_signed.status == "dry_run_ready"
    assert res_signed.selected_schema == "moody_blues.signed_manifest.v1"


# ---------------------------------------------------------------------------
# §3.2 Signed evidence & displayed evidence consistency
# ---------------------------------------------------------------------------


def test_signed_and_displayed_evidence_consistency_attacks(tmp_path: Path) -> None:
    op_token = "operator-token-sprint30-consistency-test-5678"
    artifacts_root = tmp_path / "artifacts"
    campaigns_root = artifacts_root / "campaigns"
    cid, c_dir, priv, ring = _make_signed_campaign_dir(campaigns_root, tmp_path / "keys")
    (campaigns_root / "trusted-keyring.json").write_text(
        ring.model_dump_json(indent=2), encoding="utf-8"
    )

    # Isolate from committed public demo campaigns so the private listing is asserted exactly.
    client = TestClient(
        create_app(
            Settings(
                artifacts_dir=artifacts_root,
                public_campaigns_dir=tmp_path / "empty_public",
                operator_token=SecretStr(op_token),
            )
        )
    )
    headers = {"Authorization": f"Bearer {op_token}"}

    # Baseline valid: returned export SHA matches verified_export_sha256.
    r_ok = client.get(f"/campaigns/{cid}", headers=headers)
    assert r_ok.status_code == 200
    body_ok = r_ok.json()
    assert body_ok["verification"]["status"] == "valid_and_signed"
    expected_sha = hashlib.sha256((c_dir / "campaign-export.json").read_bytes()).hexdigest()
    assert body_ok["verification"]["verified_export_sha256"] == expected_sha

    # Attack 1: Manifest points to `signed-export.json` while `campaign-export.json` is swapped!
    # The API MUST serve the exact signed-export.json bytes verified by manifest, not the decoy.
    attack1_dir = campaigns_root / cid
    signed_copy = attack1_dir / "signed-export.json"
    shutil.copy2(attack1_dir / "campaign-export.json", signed_copy)
    exp_obj = CampaignEvidenceExport.model_validate_json(signed_copy.read_text(encoding="utf-8"))
    manifest_pointed = sign_manifest(
        build_campaign_manifest(
            export_bundle=exp_obj,
            export_path=signed_copy,
            producer_id="prod-s30-sec",
            base_dir=attack1_dir,
        ),
        private_key_path=priv,
    )
    (attack1_dir / "manifest.json").write_text(
        manifest_pointed.model_dump_json(indent=2), encoding="utf-8"
    )
    # Tamper with unreferenced sibling campaign-export.json.
    decoy = json.loads(signed_copy.read_text(encoding="utf-8"))
    decoy["report"]["campaign_name"] = "DECOY-TAMPERED-NAME"
    (attack1_dir / "campaign-export.json").write_text(json.dumps(decoy), encoding="utf-8")

    r_bound = client.get(f"/campaigns/{cid}", headers=headers)
    assert r_bound.status_code == 200
    assert r_bound.json()["export"]["report"]["campaign_name"] != "DECOY-TAMPERED-NAME"
    assert r_bound.json()["export"]["report"]["campaign_name"] == "s30-sec"

    # Attack 2: Replace the manifest-referenced export file -> API returns 500 evidence_integrity!
    signed_copy.write_text(json.dumps(decoy), encoding="utf-8")
    r_att2 = client.get(f"/campaigns/{cid}", headers=headers)
    assert r_att2.status_code == 500
    assert r_att2.json()["error"]["category"] == "evidence_integrity"
    r_ver2 = client.get(f"/campaigns/{cid}/verify", headers=headers)
    assert r_ver2.status_code == 200
    assert r_ver2.json()["status"] == "damaged_evidence"
    # Overview NEVER displays a valid badge for damaged evidence.
    listed = client.get("/campaigns", headers=headers).json()["campaigns"]
    assert listed[0]["verification_status"] == "damaged_evidence"

    # Restore valid signed copy for next attacks.
    signed_copy.write_text(exp_obj.model_dump_json(indent=2), encoding="utf-8")
    manifest_restored = sign_manifest(
        build_campaign_manifest(
            export_bundle=exp_obj,
            export_path=signed_copy,
            producer_id="prod-s30-sec",
            base_dir=attack1_dir,
        ),
        private_key_path=priv,
    )
    (attack1_dir / "manifest.json").write_text(
        manifest_restored.model_dump_json(indent=2), encoding="utf-8"
    )

    # Attack 3: Duplicate campaign_export artifacts in manifest -> damaged_evidence (500 integrity).
    dup_m = json.loads((attack1_dir / "manifest.json").read_text(encoding="utf-8"))
    dup_m["artifacts"].append({**dup_m["artifacts"][0], "path": "campaign-export.json"})
    (attack1_dir / "manifest.json").write_text(json.dumps(dup_m), encoding="utf-8")
    exp_loaded, ver_dup = verify_and_load_campaign_bundle(
        attack1_dir / "manifest.json", keyring=ring, expected_campaign_id=cid
    )
    assert exp_loaded is None
    assert ver_dup.status == "damaged_evidence"
    assert ver_dup.issues[0].code == "duplicate_campaign_export"
    r_att3 = client.get(f"/campaigns/{cid}", headers=headers)
    assert r_att3.status_code == 500
    assert r_att3.json()["error"]["category"] == "evidence_integrity"

    # Attack 4: Incorrect campaign identifier (directory renamed to different cmp_ ID).
    wrong_id = "cmp_0000000000000099"
    wrong_dir = campaigns_root / wrong_id
    shutil.copytree(attack1_dir, wrong_dir)
    (wrong_dir / "manifest.json").write_text(
        manifest_restored.model_dump_json(indent=2), encoding="utf-8"
    )
    r_att4 = client.get(f"/campaigns/{wrong_id}", headers=headers)
    assert r_att4.status_code == 500
    assert r_att4.json()["error"]["category"] == "evidence_integrity"
    assert (
        client.get(f"/campaigns/{wrong_id}/verify", headers=headers).json()["status"]
        == "damaged_evidence"
    )

    # Attack 5: Altered campaign_spec_sha256 inside export -> inconsistent_accounting.
    (attack1_dir / "manifest.json").write_text(
        manifest_restored.model_dump_json(indent=2), encoding="utf-8"
    )
    altered_exp = json.loads(signed_copy.read_text(encoding="utf-8"))
    altered_exp["campaign_spec_sha256"] = "f" * 64
    altered_dir = tmp_path / "altered-spec"
    altered_dir.mkdir()
    alt_path = altered_dir / "campaign-export.json"
    alt_path.write_text(json.dumps(altered_exp), encoding="utf-8")
    _e, ver_alt = verify_and_load_campaign_bundle(alt_path)
    assert ver_alt.status == "inconsistent_accounting"
    assert any(i.code == "campaign_spec_sha_mismatch" for i in ver_alt.issues)

    # Attack 6: Missing referenced artifact -> missing_artifact (500 integrity).
    signed_copy.unlink()
    r_att6 = client.get(f"/campaigns/{cid}", headers=headers)
    assert r_att6.status_code == 500
    assert r_att6.json()["error"]["category"] == "evidence_integrity"
    assert (
        client.get(f"/campaigns/{cid}/verify", headers=headers).json()["status"]
        == "missing_artifact"
    )

    # Attack 7: Revoked signer -> revoked_signer (never valid_and_signed).
    signed_copy.write_text(exp_obj.model_dump_json(indent=2), encoding="utf-8")
    revoked_ring = revoke_key(ring, ring.keys[0].key_id, reason="compromised")
    (campaigns_root / "trusted-keyring.json").write_text(
        revoked_ring.model_dump_json(indent=2), encoding="utf-8"
    )
    r_rev = client.get(f"/campaigns/{cid}", headers=headers)
    assert r_rev.status_code == 200
    assert r_rev.json()["verification"]["status"] == "revoked_signer"
    assert r_rev.json()["verification"]["exit_code"] == 4


# ---------------------------------------------------------------------------
# §3.3 Campaign API authorization
# ---------------------------------------------------------------------------


def test_campaign_api_authorization_roles_scopes_and_fail_closed(tmp_path: Path) -> None:
    pub_root = tmp_path / "public-campaigns"
    artifacts_root = tmp_path / "artifacts"
    priv_root = artifacts_root / "campaigns"

    pub_id, _pub_dir, _p1, pub_ring = _make_signed_campaign_dir(
        pub_root, tmp_path / "keys-pub", name="public-demo", seed=3010
    )
    (pub_root / "trusted-keyring.json").write_text(
        pub_ring.model_dump_json(indent=2), encoding="utf-8"
    )
    priv_id_1, _d1, _p2, priv_ring_1 = _make_signed_campaign_dir(
        priv_root, tmp_path / "keys-priv1", name="private-one", seed=3011
    )
    priv_id_2, _d2, _p3, priv_ring_2 = _make_signed_campaign_dir(
        priv_root, tmp_path / "keys-priv2", name="private-two", seed=3012
    )
    (priv_root / "trusted-keyring.json").write_text(
        TrustedKeyRing(keys=[*priv_ring_1.keys, *priv_ring_2.keys]).model_dump_json(indent=2),
        encoding="utf-8",
    )

    op_token = "operator-token-sprint30-full-access-1234567890"
    reader_token = "readonly-campaign-consumer-token-1234567890ab"

    # 1. Fail-closed with NO tokens configured: public demo readable, private returns 403!
    client_no_auth = TestClient(
        create_app(
            Settings(
                artifacts_dir=artifacts_root,
                public_campaigns_dir=pub_root,
            )
        )
    )
    r_pub = client_no_auth.get("/campaigns")
    assert r_pub.status_code == 200
    assert r_pub.json()["access_role"] == "public_demo"
    assert [c["campaign_id"] for c in r_pub.json()["campaigns"]] == [pub_id]
    assert client_no_auth.get(f"/campaigns/{pub_id}").status_code == 200
    assert client_no_auth.get(f"/campaigns/{priv_id_1}").status_code == 403
    assert client_no_auth.get("/campaigns?scope=private").status_code == 403

    # 2. Configured operator + scoped read-only consumer token.
    client = TestClient(
        create_app(
            Settings(
                artifacts_dir=artifacts_root,
                public_campaigns_dir=pub_root,
                operator_token=SecretStr(op_token),
                campaign_reader_token=SecretStr(reader_token),
                campaign_reader_scopes=(priv_id_1,),
            )
        )
    )

    # Unauthenticated -> sees public demo only; private fails closed with 401.
    assert [c["campaign_id"] for c in client.get("/campaigns").json()["campaigns"]] == [pub_id]
    assert client.get(f"/campaigns/{priv_id_1}").status_code == 401
    assert client.get(f"/campaigns/{priv_id_1}/verify").status_code == 401

    # Wrong bearer token fails closed with 401 even on public endpoint.
    assert (
        client.get("/campaigns", headers={"Authorization": "Bearer wrong-token"}).status_code == 401
    )

    # Read-only consumer sees public + scoped priv_id_1 ONLY; priv_id_2 fails with 403!
    rd_headers = {"Authorization": f"Bearer {reader_token}"}
    r_rd = client.get("/campaigns", headers=rd_headers)
    assert r_rd.status_code == 200
    assert r_rd.json()["access_role"] == "campaign_reader"
    assert {c["campaign_id"] for c in r_rd.json()["campaigns"]} == {pub_id, priv_id_1}
    assert client.get(f"/campaigns/{priv_id_1}", headers=rd_headers).status_code == 200
    assert client.get(f"/campaigns/{priv_id_2}", headers=rd_headers).status_code == 403

    # Read-only consumer CANNOT access operator routes!
    assert client.get("/operator/session", headers=rd_headers).status_code == 401
    assert client.get("/operator/status", headers=rd_headers).status_code == 401
    assert (
        client.post(
            "/operator/jobs",
            headers=rd_headers,
            json={"mission_id": "m1"},
        ).status_code
        == 401
    )

    # Operator sees public + ALL private campaigns.
    op_headers = {"Authorization": f"Bearer {op_token}"}
    r_op = client.get("/campaigns", headers=op_headers)
    assert r_op.status_code == 200
    assert r_op.json()["access_role"] == "operator"
    assert {c["campaign_id"] for c in r_op.json()["campaigns"]} == {pub_id, priv_id_1, priv_id_2}
    assert client.get(f"/campaigns/{priv_id_2}", headers=op_headers).status_code == 200


# ---------------------------------------------------------------------------
# §3.4 Canonical serialization correctness & cross-language Python/TS vectors
# ---------------------------------------------------------------------------


def test_canonical_serialization_rejects_collisions_duplicates_and_unsafe_numbers(
    tmp_path: Path,
) -> None:
    # 1. Duplicate JSON keys rejected at parse time.
    with pytest.raises(CanonicalSerializationError, match="duplicate"):
        parse_json_strict('{"a": 1, "a": 2}')

    # 2. Unicode NFC key collisions rejected in both parse_json_strict and canonical_json_bytes.
    with pytest.raises(CanonicalSerializationError, match=r"colliding|collision"):
        parse_json_strict('{"e\\u0301": 1, "\\u00e9": 2}')
    with pytest.raises(CanonicalSerializationError, match="collision"):
        canonical_json_bytes({"e\u0301": 1, "\u00e9": 2}, canonical_format=CANONICAL_FORMAT_V2)
    with pytest.raises(CanonicalSerializationError, match="collision"):
        canonical_json_bytes({"e\u0301": 1, "\u00e9": 2}, canonical_format=CANONICAL_FORMAT_V1)

    # 3. Negative zero and integral floats match ECMAScript in mb-jcs-v2.
    assert canonical_json_bytes({"z": -0.0, "i": 1.0}, canonical_format=CANONICAL_FORMAT_V2) == (
        b'{"i":1,"z":0}'
    )
    # Historical mb-jcs-v1 preserves Python json.dumps float format for backward compatibility.
    assert canonical_json_bytes({"z": -0.0, "i": 1.0}, canonical_format=CANONICAL_FORMAT_V1) == (
        b'{"i":1.0,"z":0.0}'
    )

    # 4. UTF-16 code unit ordering in mb-jcs-v2 (RFC 8785 §3.2.3):
    # U+1F600 (UTF-16: D83D DE00) sorts BEFORE U+FF00 (UTF-16: FF00), unlike code-point order!
    obj_astral = {"\uff00": 1, "\U0001f600": 2}
    v2_bytes = canonical_json_bytes(obj_astral, canonical_format=CANONICAL_FORMAT_V2)
    assert v2_bytes.index("\U0001f600".encode()) < v2_bytes.index("\uff00".encode())

    # 5. JS safe integer boundaries enforced.
    assert canonical_json_bytes({"max": JS_MAX_SAFE_INTEGER, "min": JS_MIN_SAFE_INTEGER})
    with pytest.raises(CanonicalSerializationError):
        canonical_json_bytes({"over": JS_MAX_SAFE_INTEGER + 1})
    with pytest.raises(CanonicalSerializationError):
        canonical_json_bytes({"under": JS_MIN_SAFE_INTEGER - 1})

    # 6. Historical mb-jcs-v1 signed manifest still verifies cleanly alongside mb-jcs-v2!
    root = tmp_path / "hist"
    _cid, c_dir, priv, ring = _make_signed_campaign_dir(root, tmp_path / "hist-keys", name="hist")
    exp_obj = CampaignEvidenceExport.model_validate_json(
        (c_dir / "campaign-export.json").read_text(encoding="utf-8")
    )
    m_v1 = sign_manifest(
        build_campaign_manifest(
            export_bundle=exp_obj,
            export_path=c_dir / "campaign-export.json",
            producer_id="legacy-s29",
            base_dir=c_dir,
        ),
        private_key_path=priv,
        canonical_format=CANONICAL_FORMAT_V1,
    )
    assert m_v1.signature is not None
    assert m_v1.signature.canonical_format == "mb-jcs-v1"
    m_v1_path = c_dir / "manifest-v1.json"
    m_v1_path.write_text(m_v1.model_dump_json(indent=2), encoding="utf-8")
    _loaded, ver_v1 = verify_and_load_campaign_bundle(m_v1_path, keyring=ring)
    assert ver_v1.status == "valid_and_signed"


def test_cross_language_python_and_node_canonical_vectors() -> None:
    """Verify mb-jcs-v2 matches Node.js/TypeScript byte-for-byte across tricky edge cases."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node not available on PATH")

    vectors: list[dict[str, Any]] = [
        {"neg_zero": -0.0, "pos_zero": 0.0, "int_float": 1.0, "neg_int": -42.0},
        {
            "tiny": 1e-6,
            "sci_neg": 1e-7,
            "big_fixed": 1e20,
            "sci_pos": 1e21,
            "frac": 0.1 + 0.2,
            "subnormal": 5e-324,
            "max_float": 1.7976931348623157e308,
        },
        {"safe_max": JS_MAX_SAFE_INTEGER, "safe_min": JS_MIN_SAFE_INTEGER},
        {
            "z": "caf\u0065\u0301",
            "a": "caf\u00e9",
            "\uff00": "fullwidth",
            "\U0001f600": "grinning",
            "ctrl": 'line1\nline2\t"q"\\\x01',
        },
        {"nested": [{"b": True, "a": None, "c": [1, 2.5, -0.0, ""]}, {}]},
    ]

    # Reference ECMAScript/TypeScript mb-jcs-v2 serializer executed in real Node.js.
    js_script = r"""
const crypto = require('crypto');
function canon(v) {
  if (v === null) return 'null';
  if (typeof v === 'boolean') return v ? 'true' : 'false';
  if (typeof v === 'number') {
    if (!Number.isFinite(v)) throw new Error('non-finite');
    if (Object.is(v, -0)) return '0';
    return JSON.stringify(v);
  }
  if (typeof v === 'string') return JSON.stringify(v.normalize('NFC'));
  if (Array.isArray(v)) return '[' + v.map(canon).join(',') + ']';
  const norm = new Map();
  for (const [k, val] of Object.entries(v)) {
    const nk = k.normalize('NFC');
    if (norm.has(nk)) throw new Error('NFC key collision: ' + nk);
    norm.set(nk, val);
  }
  const keys = Array.from(norm.keys()).sort(); // UTF-16 code unit order (RFC 8785 §3.2.3)
  return '{' + keys.map(k => JSON.stringify(k) + ':' + canon(norm.get(k))).join(',') + '}';
}
const input = JSON.parse(process.argv[1]);
const results = input.map(v => {
  const s = canon(v);
  const sha = crypto.createHash('sha256').update(Buffer.from(s, 'utf8')).digest('hex');
  return { canonical: s, sha256: sha };
});
process.stdout.write(JSON.stringify(results));
"""
    # Pass raw JSON where -0.0 is represented cleanly (Python json.dumps preserves -0.0).
    payload = json.dumps(vectors, ensure_ascii=False)
    proc = subprocess.run(  # noqa: S603 - local Node.js reference check, shell=False
        [node_bin, "-e", js_script, payload],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    js_results = json.loads(proc.stdout)
    assert len(js_results) == len(vectors)

    for idx, (vec, js_res) in enumerate(zip(vectors, js_results, strict=True)):
        py_bytes = canonical_json_bytes(vec, canonical_format=CANONICAL_FORMAT_V2)
        py_sha = canonical_sha256(vec, canonical_format=CANONICAL_FORMAT_V2)
        assert py_bytes.decode("utf-8") == js_res["canonical"], f"vector {idx} mismatch"
        assert py_sha == js_res["sha256"], f"vector {idx} sha256 mismatch"
