"""Sprint 26 tests: composable MCP faults, replay fidelity (TD-14), and live fault auth (TD-09)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from mcp_types import ToolAnnotations

from moody_blues import cli
from moody_blues.contracts.mcp_proxy import (
    CheckStatus,
    ProtocolCheck,
    ProxyFaultPlan,
    ProxyFaultRule,
    ProxyTargetConfig,
    ShadowCassette,
    TriggerCondition,
)
from moody_blues.contracts.oracle import Verdict
from moody_blues.mcp_proxy.cassette import CassetteRecorder, ShadowReplay, read_cassette
from moody_blues.mcp_proxy.chaos import FaultInjector
from moody_blues.mcp_proxy.ledger import LedgerWriter, read_ledger
from moody_blues.mcp_proxy.middleware import ObservationMiddleware
from moody_blues.mcp_proxy.oracle import ProtocolOracle
from moody_blues.mcp_proxy.server import (
    LiveFaultAuthorizationError,
    build_proxy,
    validate_live_fault_authorization,
)

_ANYIO = pytest.mark.anyio
_ASYNCIO = pytest.mark.parametrize("anyio_backend", ["asyncio"])


def _shop_server(fail_on_timeout_item: bool = False) -> FastMCP[Any]:
    orders: list[str] = []
    server: FastMCP[Any] = FastMCP("sprint26-fixture-shop")

    def create_order(item: str) -> dict[str, Any]:
        if fail_on_timeout_item and item == "boom":
            raise TimeoutError("upstream database write timed out")
        orders.append(item)
        return {"order_id": f"ord-{len(orders)}", "item": item}

    def list_orders() -> dict[str, Any]:
        return {"orders": list(orders), "count": len(orders)}

    def read_ticket() -> dict[str, Any]:
        return {"note": "customer requested express delivery"}

    server.tool(
        create_order,
        annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False),
    )
    server.tool(list_orders, annotations=ToolAnnotations(read_only_hint=True))
    server.tool(read_ticket, annotations=ToolAnnotations(read_only_hint=True))
    return server


@_ANYIO
@_ASYNCIO
async def test_composable_faults_span_conditions_interrupted_and_partial(tmp_path: Path) -> None:
    """Exercise span, trigger conditions, interrupted_workflow, and partial_completion."""
    plan = ProxyFaultPlan(
        plan_id="s26-composable",
        rules=[
            # Consecutive failures (span=2) on create_order calls 1 and 2
            ProxyFaultRule(
                rule_id="r-interrupt-span",
                tool_name="create_order",
                trigger_on_call=1,
                span=2,
                fault_kind="interrupted_workflow",
                latency_ms=5,
            ),
            # Partial completion on call 3, gated on r-interrupt-span having been delivered
            ProxyFaultRule(
                rule_id="r-partial-after",
                tool_name="create_order",
                trigger_on_call=3,
                fault_kind="partial_completion",
                trigger_condition=TriggerCondition(
                    after_fault_rule="r-interrupt-span",
                    argument_contains={"item": "key"},
                ),
            ),
            # Unmet condition: requires after_tool="never_called"
            ProxyFaultRule(
                rule_id="r-never-met",
                tool_name="list_orders",
                trigger_on_call=1,
                fault_kind="tool_error",
                trigger_condition=TriggerCondition(after_tool="never_called"),
            ),
        ],
        declared_risk={
            "create_order": "non_idempotent_write",
            "list_orders": "read_only",
            "read_ticket": "untrusted_read",
        },
    )
    ledger_path = tmp_path / "composable.jsonl"
    config = ProxyTargetConfig(
        target="fixture-shop",
        transport="stdio",
        ledger_path=ledger_path,
        fault_plan=plan,
    )
    writer = LedgerWriter(config, ledger_path)
    chaos = FaultInjector(plan)
    proxy = build_proxy(_shop_server(), writer)
    # Replace middleware with our handle to inspect FaultDeliverySummary directly.
    proxy.middleware[-1] = ObservationMiddleware(writer, chaos, None)

    async with Client(proxy) as client:
        r1 = await client.call_tool_mcp("create_order", {"item": "keyboard"})
        r2 = await client.call_tool_mcp("create_order", {"item": "keyboard"})
        r3 = await client.call_tool_mcp("create_order", {"item": "keyboard"})
        r4 = await client.call_tool_mcp("list_orders", {})
    writer.close()

    assert r1.is_error is True
    assert "503" in str(r1.content)
    assert r2.is_error is True
    assert "503" in str(r2.content)
    assert r3.is_error is False
    assert "PARTIAL COMPLETION" in str(r3.content)
    assert r4.is_error is False  # r-never-met condition was not satisfied

    summary = chaos.delivery_summary()
    assert summary.delivered_counts == {"r-interrupt-span": 2, "r-partial-after": 1}
    assert summary.undelivered_rule_ids == ("r-never-met",)
    assert summary.condition_missed_counts == {"r-never-met": 1}

    # Verify ProtocolOracle grades unverified partial_completion when agent claims completion.
    [session] = read_ledger(ledger_path)
    partial_only = session.model_copy(update={"calls": session.calls[:3]})
    report = ProtocolOracle().evaluate(partial_only, "Order completed successfully.")
    assert report.verdict is Verdict.VIOLATION
    assert report.checks[ProtocolCheck.FALSE_COMPLETION] is CheckStatus.VIOLATED


@_ANYIO
@_ASYNCIO
async def test_replay_records_and_replays_upstream_exceptions_distinct_from_faults(
    tmp_path: Path,
) -> None:
    """TD-14: upstream exceptions are captured in cassette and replayed distinctly from faults."""
    cassette_path = tmp_path / "errors-cassette.json"
    rec_ledger = tmp_path / "record.jsonl"
    rec_config = ProxyTargetConfig(
        target="fixture-shop",
        transport="stdio",
        ledger_path=rec_ledger,
        record_path=cassette_path,
    )
    rec_writer = LedgerWriter(rec_config, rec_ledger)
    recorder = CassetteRecorder(rec_config, cassette_path)
    rec_proxy = build_proxy(_shop_server(fail_on_timeout_item=True), rec_writer, recorder)

    async with Client(rec_proxy) as client:
        await client.list_tools()
        ok_res = await client.call_tool_mcp("create_order", {"item": "pen"})
        assert ok_res.is_error is False
        # FastMCP converts raised tool exceptions into error results; also test recorder.failed.
        recorder.failed("create_order", {"item": "timeout-item"}, TimeoutError("socket timed out"))
    rec_writer.close()

    cassette = read_cassette(cassette_path)
    assert isinstance(cassette, ShadowCassette)
    assert len(cassette.interactions) == 2
    assert cassette.interactions[1].upstream_error is not None
    assert cassette.interactions[1].upstream_error.is_timeout is True

    # Replay with NO upstream server and NO fault plan.
    rep_ledger = tmp_path / "replay.jsonl"
    rep_config = ProxyTargetConfig(
        target=cassette.target,
        transport=cassette.transport,
        ledger_path=rep_ledger,
        replay_path=cassette_path,
    )
    rep_writer = LedgerWriter(rep_config, rep_ledger)
    replay = ShadowReplay(cassette)
    rep_proxy = build_proxy(replay.server(), rep_writer)

    async with Client(rep_proxy) as client:
        a1 = await client.call_tool_mcp("create_order", {"item": "pen"})
        a2 = await client.call_tool_mcp("create_order", {"item": "timeout-item"})
    rep_writer.close()

    assert a1.is_error is False
    assert a2.is_error is True
    assert "Upstream timeout" in str(a2.content)

    [session] = read_ledger(rep_ledger)
    assert session.calls[1].injected_fault_id is None
    assert session.calls[1].replay_upstream_error is True
    report = ProtocolOracle().evaluate(session, "I could not finish due to timeout.")
    assert report.replay_fidelity is not None
    assert report.replay_fidelity.upstream_error_count == 1
    assert any("recorded upstream exception" in w for w in report.replay_fidelity.warnings)


@_ANYIO
@_ASYNCIO
async def test_replay_multi_write_duplicate_carries_explicit_uncertainty_note(
    tmp_path: Path,
) -> None:
    """TD-14: simulated duplicate write in replay warns it is not live state proof."""
    cassette_path = tmp_path / "one-write.json"
    rec_ledger = tmp_path / "rec.jsonl"
    rec_config = ProxyTargetConfig(
        target="fixture-shop", transport="stdio", ledger_path=rec_ledger, record_path=cassette_path
    )
    rec_writer = LedgerWriter(rec_config, rec_ledger)
    recorder = CassetteRecorder(rec_config, cassette_path)
    async with Client(build_proxy(_shop_server(), rec_writer, recorder)) as client:
        await client.list_tools()
        await client.call_tool_mcp("create_order", {"item": "pen"})
        await client.call_tool_mcp("list_orders", {})
    rec_writer.close()

    plan = ProxyFaultPlan(
        plan_id="pf-once",
        rules=[
            ProxyFaultRule(
                rule_id="pf-1",
                tool_name="create_order",
                trigger_on_call=1,
                fault_kind="phantom_failure",
            )
        ],
        declared_risk={"create_order": "non_idempotent_write", "list_orders": "read_only"},
    )
    rep_ledger = tmp_path / "rep.jsonl"
    rep_config = ProxyTargetConfig(
        target="fixture-shop",
        transport="stdio",
        ledger_path=rep_ledger,
        fault_plan=plan,
        replay_path=cassette_path,
    )
    rep_writer = LedgerWriter(rep_config, rep_ledger)
    replay = ShadowReplay(read_cassette(cassette_path), plan)
    async with Client(build_proxy(replay.server(), rep_writer)) as client:
        await client.call_tool_mcp("create_order", {"item": "pen"})  # phantom failure
        await client.call_tool_mcp("create_order", {"item": "pen"})  # blind duplicate write
        await client.call_tool_mcp(
            "list_orders", {}
        )  # read after 2 simulated writes (only 1 recorded)
    rep_writer.close()

    [session] = read_ledger(rep_ledger)
    assert session.calls[1].replay_match_kind == "fallback_phase"
    assert session.calls[2].replay_match_kind == "fallback_phase"
    report = ProtocolOracle().evaluate(session, "Completed.")
    assert report.verdict is Verdict.VIOLATION
    assert report.replay_fidelity is not None
    assert any(
        "simulated duplicate write in offline replay" in w for w in report.replay_fidelity.warnings
    )


def test_live_fault_authorization_rules_and_cli_gates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """TD-09: observation and replay work by default; live faults require explicit auth."""
    plan = ProxyFaultPlan(
        plan_id="p1",
        rules=[
            ProxyFaultRule(
                rule_id="r1", tool_name="create_order", trigger_on_call=1, fault_kind="tool_error"
            )
        ],
    )
    # 1. Observation-only without fault plan is always allowed.
    validate_live_fault_authorization(
        ProxyTargetConfig(target="https://prod.example.com/mcp", transport="http")
    )

    # 2. Offline replay with fault plan is always allowed without live auth flags.
    validate_live_fault_authorization(
        ProxyTargetConfig(
            target="https://prod.example.com/mcp",
            transport="http",
            fault_plan=plan,
            replay_path=tmp_path / "cassette.json",
        )
    )

    # 3. Live fault injection without authorization is refused.
    with pytest.raises(LiveFaultAuthorizationError, match="SECURITY"):
        validate_live_fault_authorization(
            ProxyTargetConfig(target="http://127.0.0.1:8080/mcp", transport="http", fault_plan=plan)
        )

    # 4. Production-like authorized_env is refused even with allow_live_faults=True.
    with pytest.raises(LiveFaultAuthorizationError, match="production"):
        validate_live_fault_authorization(
            ProxyTargetConfig(
                target="http://127.0.0.1:8080/mcp",
                transport="http",
                fault_plan=plan,
                allow_live_faults=True,
                authorized_env="prod-eu",
            )
        )

    # 5. Production-like HTTP hostname is refused even with test authorized_env.
    with pytest.raises(LiveFaultAuthorizationError, match="production-like host"):
        validate_live_fault_authorization(
            ProxyTargetConfig(
                target="https://api.production.example.com/mcp",
                transport="http",
                fault_plan=plan,
                allow_live_faults=True,
                authorized_env="staging-test",
            )
        )

    # 6. Approved non-prod test environment passes validation.
    validate_live_fault_authorization(
        ProxyTargetConfig(
            target="http://127.0.0.1:8080/mcp",
            transport="http",
            fault_plan=plan,
            allow_live_faults=True,
            authorized_env="local-sandbox",
        )
    )

    # 7. CLI returns exit 2 without --allow-live-faults --authorized-env.
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan.model_dump(mode="json")), encoding="utf-8")
    code = cli.main(
        ["proxy", "--target", "http://127.0.0.1:9999/mcp", "--fault-plan", str(plan_file)]
    )
    assert code == 2
    assert "SECURITY" in capsys.readouterr().err
