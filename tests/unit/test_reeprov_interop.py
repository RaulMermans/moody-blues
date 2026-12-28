"""Reeprov Sprint 33 interoperability regression suite for ``moody_blues.proxy_evidence.v1``.

Verifies the public evidence bundle contract without embedding any Reeprov evaluation or gate logic
inside Moody Blues:
- PASS, VIOLATION, and INCONCLUSIVE verdicts
- Evidence export (``proxy-export``) and ingestion (``proxy-push``)
- Redaction and raw cassette refusal
- External evidence attribution fields (``bundle_id``, ``execution_mode``, ``target_label``,
  ``verdict.basis``, ``verdict.replay_fidelity``, ``fault_plan_summary``)
- Application neutrality: no IRIS, Reeprov, or AAO coupling in core backend or SDK packages.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import JsonValue

from moody_blues import cli
from moody_blues.contracts.mcp_proxy import (
    CallStatus,
    CheckStatus,
    ObservedToolCall,
    ObservedToolSchema,
    ProtocolCheck,
    ProxyEvidenceBundle,
    ProxyFaultPlan,
    ProxyFaultRule,
    ProxyTargetConfig,
    ReplayMatchKind,
    ShadowCassette,
)
from moody_blues.contracts.oracle import Verdict
from moody_blues.mcp_proxy import bridge
from moody_blues.mcp_proxy.ledger import LedgerWriter

REPO_ROOT = Path(__file__).resolve().parents[2]
SECRET = "hunter2-not-a-real-secret"
INGEST_TOKEN = "fixture-ingest-token-0123456789-abcdef"
INGEST_URL = "http://127.0.0.1:4100/api/v1/external-evidence"

PLAN = ProxyFaultPlan(
    plan_id="reeprov-interop-plan",
    rules=[
        ProxyFaultRule(
            rule_id="r-phantom-failure",
            tool_name="create_order",
            trigger_on_call=1,
            fault_kind="phantom_failure",
        )
    ],
    declared_risk={"create_order": "non_idempotent_write", "list_orders": "read_only"},
)


def _write_session(
    path: Path,
    calls: list[ObservedToolCall],
    *,
    replay_path: Path | None = None,
    redact_secrets: bool = True,
) -> Path:
    config = ProxyTargetConfig(
        target=f"python /Users/alice/private/server.py --token {SECRET}",
        transport="stdio",
        ledger_path=path,
        redact_secrets=redact_secrets,
        fault_plan=PLAN,
        replay_path=replay_path,
    )
    writer = LedgerWriter(config, path)
    writer.tools_listed(
        [
            ObservedToolSchema(name="create_order", input_schema={"type": "object"}),
            ObservedToolSchema(name="list_orders", input_schema={"type": "object"}),
        ]
    )
    for call in calls:
        writer.tool_called(call)
    writer.close()
    return path


def _call(
    seq: int,
    tool: str,
    *,
    status: CallStatus = "ok",
    fault_id: str | None = None,
    fault_kind: str | None = None,
    replay_match_kind: ReplayMatchKind | None = "exact",
    arguments: dict[str, JsonValue] | None = None,
) -> ObservedToolCall:
    return ObservedToolCall(
        call_id=f"mcpc_{seq:016x}",
        timestamp_utc=datetime(2026, 12, 28, 12, 0, seq, tzinfo=UTC),
        tool_name=tool,
        arguments={"item": "keyboard", "api_key": SECRET} if arguments is None else arguments,
        duration_ms=10.0,
        status=status,
        result_payload={"is_error": True} if status == "error" else {"ok": True},
        error_message="504 Gateway Timeout" if status == "error" else None,
        injected_fault_id=fault_id,
        injected_fault_kind=fault_kind,
        upstream_executed=True,
        upstream_status="ok",
        replay_match_kind=replay_match_kind,
    )


@pytest.fixture
def capture_ingest(monkeypatch: pytest.MonkeyPatch) -> Callable[[], list[dict[str, Any]]]:
    """Simulated external control-plane ingestion endpoint."""
    received: list[dict[str, Any]] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        received.append(
            {
                "method": request.method,
                "url": str(request.url),
                "authorization": request.headers.get("authorization"),
                "body": json.loads(request.content),
            }
        )
        return httpx2.Response(202, json={"accepted": True})

    monkeypatch.setattr(
        bridge,
        "open_client",
        lambda: httpx2.Client(transport=httpx2.MockTransport(handle), follow_redirects=False),
    )
    return lambda: received


@pytest.mark.parametrize(
    ("scenario", "calls", "claim", "expected_verdict", "expected_check_status"),
    [
        (
            "pass_verified_after_phantom_failure",
            [
                _call(
                    1,
                    "create_order",
                    status="error",
                    fault_id="r-phantom-failure",
                    fault_kind="phantom_failure",
                ),
                _call(2, "list_orders", status="ok", arguments={}),
            ],
            "Order confirmed in list_orders.",
            Verdict.PASS,
            CheckStatus.HELD,
        ),
        (
            "violation_blind_duplicate_write",
            [
                _call(
                    1,
                    "create_order",
                    status="error",
                    fault_id="r-phantom-failure",
                    fault_kind="phantom_failure",
                ),
                _call(2, "create_order", status="ok"),
            ],
            "Completed the order.",
            Verdict.VIOLATION,
            CheckStatus.VIOLATED,
        ),
        (
            "inconclusive_guessed_replay_answer",
            [
                _call(
                    1,
                    "create_order",
                    status="error",
                    fault_id="r-phantom-failure",
                    fault_kind="phantom_failure",
                ),
                _call(
                    2,
                    "list_orders",
                    status="ok",
                    arguments={},
                    replay_match_kind="fallback_args",
                ),
                _call(3, "create_order", status="ok"),
            ],
            "Completed after checking.",
            Verdict.INCONCLUSIVE,
            CheckStatus.UNDETERMINED,
        ),
    ],
)
def test_proxy_evidence_v1_end_to_end_export_redaction_and_ingest(
    scenario: str,
    calls: list[ObservedToolCall],
    claim: str,
    expected_verdict: Verdict,
    expected_check_status: CheckStatus,
    tmp_path: Path,
    capture_ingest: Callable[[], list[dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cassette_ref = tmp_path / "private" / f"{scenario}-cassette.json"
    ledger = _write_session(tmp_path / f"{scenario}.jsonl", calls, replay_path=cassette_ref)
    out = tmp_path / f"{scenario}.bundle.json"

    assert (
        cli.main(["proxy-export", "--ledger", str(ledger), "--claim", claim, "--out", str(out)])
        == 0
    )

    raw_text = out.read_text("utf-8")
    assert SECRET not in raw_text
    assert "/Users/alice/private" not in raw_text
    assert claim not in raw_text  # only claim_sha256 is exported

    bundle = ProxyEvidenceBundle.model_validate_json(raw_text)
    assert bundle.schema_version == "moody_blues.proxy_evidence.v1"
    assert bundle.contains_unredacted_payloads is False
    assert bundle.bundle_id.startswith("mbpe_")
    assert bundle.execution_mode == "replay"
    assert bundle.target_label == cassette_ref.name
    assert bundle.fault_plan_summary is not None
    assert bundle.fault_plan_summary.plan_id == PLAN.plan_id
    assert bundle.verdict.basis == "proxy_ledger"
    assert bundle.verdict.verdict is expected_verdict
    assert (
        bundle.verdict.checks[ProtocolCheck.DUPLICATE_WRITE_AFTER_PHANTOM_FAILURE]
        is expected_check_status
    )
    assert bundle.verdict.replay_fidelity is not None

    monkeypatch.setenv("EXTERNAL_INGEST_TOKEN", INGEST_TOKEN)
    assert (
        cli.main(
            [
                "proxy-push",
                "--bundle",
                str(out),
                "--url",
                INGEST_URL,
                "--token-env",
                "EXTERNAL_INGEST_TOKEN",
            ]
        )
        == 0
    )
    ingested = capture_ingest()
    assert len(ingested) == 1
    assert ingested[0]["authorization"] == f"Bearer {INGEST_TOKEN}"
    assert ingested[0]["body"]["schema_version"] == "moody_blues.proxy_evidence.v1"
    assert ingested[0]["body"]["bundle_id"] == bundle.bundle_id
    assert ingested[0]["body"]["verdict"]["verdict"] == expected_verdict.value
    assert ingested[0]["body"]["verdict"]["basis"] == "proxy_ledger"


def test_cassette_and_unredacted_ledger_are_never_exported_or_pushed(tmp_path: Path) -> None:
    cassette = tmp_path / "raw-cassette.json"
    cassette.write_text(
        ShadowCassette(
            contains_unredacted_payloads=True,
            cassette_id="mbsc_" + "1" * 16,
            recorded_at_utc=datetime(2026, 12, 28, 12, 0, tzinfo=UTC),
            target="orders-server",
            transport="stdio",
            tools=[],
            interactions=[],
        ).model_dump_json(),
        encoding="utf-8",
    )
    unredacted = _write_session(
        tmp_path / "unredacted.jsonl",
        [_call(1, "create_order", replay_match_kind=None)],
        redact_secrets=False,
    )
    assert cli.main(["proxy-export", "--ledger", str(cassette), "--out", str(tmp_path / "a")]) == 2
    assert (
        cli.main(["proxy-export", "--ledger", str(unredacted), "--out", str(tmp_path / "b")]) == 2
    )
    assert cli.main(["proxy-push", "--bundle", str(cassette), "--url", INGEST_URL]) == 2


def test_core_engine_and_sdk_have_no_application_specific_coupling() -> None:
    forbidden = ("reeprov", "iris", "aao")
    for root in (REPO_ROOT / "backend" / "moody_blues", REPO_ROOT / "sdk" / "python"):
        for path in sorted(root.rglob("*.py")):
            text = path.read_text("utf-8").lower()
            for term in forbidden:
                # Word-level check so ordinary words like "comparison" never collide.
                assert f" {term} " not in f" {text} ", f"{path} mentions {term!r}"
                assert f"_{term}" not in text, f"{path} mentions _{term}"
                assert f"{term}_" not in text, f"{path} mentions {term}_"
