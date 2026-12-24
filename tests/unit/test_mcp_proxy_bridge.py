"""The evidence bundle, its gate, sending it, the two API routes, and recording over HTTP.

Upstreams and receivers are labeled in-process fixtures. Nothing here reaches another machine.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from fastapi.testclient import TestClient
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StdioTransport
from mcp_types import ToolAnnotations

from moody_blues import cli
from moody_blues.api.app import create_app
from moody_blues.contracts.mcp_proxy import (
    ObservedToolCall,
    ObservedToolSchema,
    ProxyEvidenceBundle,
    ProxyFaultPlan,
    ProxyTargetConfig,
    ShadowCassette,
)
from moody_blues.contracts.oracle import Verdict
from moody_blues.mcp_proxy import bridge
from moody_blues.mcp_proxy.compiler import read_manifest
from moody_blues.mcp_proxy.ledger import LedgerWriter
from tests.conftest import FakeSandboxRunner, make_settings

EXAMPLE = Path(__file__).parents[2] / "examples" / "mcp-proxy"
SECRET = "hunter2-not-a-real-secret"
TOKEN = "fixture-ingest-token-0123456789-abcdef"
URL = "http://127.0.0.1:3000/api/v1/traces"
PLAN = ProxyFaultPlan.model_validate_json((EXAMPLE / "phantom-failure.json").read_text())


def write_ledger(path: Path, **settings: Any) -> Path:
    """What the proxy writes for an agent that orders twice behind a phantom failure."""
    given: dict[str, Any] = {
        "target": "python /home/someone/server.py --api-key " + SECRET,
        "transport": "stdio",
    }
    given |= {"fault_plan": PLAN, "ledger_path": path, **settings}
    config = ProxyTargetConfig(**given)
    writer = LedgerWriter(config, path)
    writer.tools_listed([ObservedToolSchema(name="create_order", input_schema={"type": "object"})])
    for number in range(2):
        first = number == 0
        writer.tool_called(
            ObservedToolCall(
                call_id=f"mcpc_{number:016x}",
                timestamp_utc=datetime(2026, 12, 24, 12, number, tzinfo=UTC),
                tool_name="create_order",
                arguments={"item": "pen", "password": SECRET},
                duration_ms=1.0,
                status="error" if first else "ok",
                result_payload={"is_error": True} if first else {"id": "o2"},
                error_message="504" if first else None,
                injected_fault_id="order-timeout" if first else None,
                injected_fault_kind="phantom_failure" if first else None,
                replay_match_kind="exact" if config.replay_path else None,
            )
        )
    writer.close()
    return path


def write_cassette(path: Path, **changes: Any) -> Path:
    cassette = ShadowCassette(
        contains_unredacted_payloads=True,
        cassette_id="mbsc_" + "0" * 16,
        recorded_at_utc=datetime(2026, 12, 24, tzinfo=UTC),
        target="server",
        transport="stdio",
        tools=[],
        interactions=[],
    )
    path.write_text(json.dumps(cassette.model_dump(mode="json") | changes))
    return path


def export(ledger: Path, out: Path, *more: str) -> int:
    return cli.main(["proxy-export", "--ledger", str(ledger), "--out", str(out), *more])


@pytest.fixture
def bundle(tmp_path: Path) -> Path:
    out = tmp_path / "bundle.json"
    assert export(write_ledger(tmp_path / "ledger.jsonl"), out, "--claim", "All done.") == 0
    return out


# --- the bundle -----------------------------------------------------------------------------------


def test_a_live_ledger_becomes_a_bundle_with_no_secret_and_no_local_folder(bundle: Path) -> None:
    text = bundle.read_text()
    assert os.stat(bundle).st_mode & 0o777 == 0o600
    assert SECRET not in text
    assert "/home/someone" not in text
    assert str(bundle.parent) not in text
    data = json.loads(text)
    assert set(data) == {
        "schema_version",
        "contains_unredacted_payloads",
        "bundle_id",
        "created_at_utc",
        "execution_mode",
        "target_label",
        "fault_plan_summary",
        "ledger",
        "verdict",
    }
    assert data["schema_version"] == "moody_blues.proxy_evidence.v1"
    assert data["contains_unredacted_payloads"] is False
    assert data["execution_mode"] == "live"
    assert data["target_label"] == "python server.py --api-key '[REDACTED]'"
    assert data["fault_plan_summary"] == {
        "plan_id": PLAN.plan_id,
        "rule_ids": ["order-timeout"],
        "declared_risk": {},
    }
    assert data["ledger"]["target"]["ledger_path"] == "ledger.jsonl"
    assert data["verdict"]["verdict"] == "VIOLATION"
    assert data["verdict"]["replay_fidelity"] is None
    assert "All done." not in text  # only its hash
    assert ProxyEvidenceBundle.model_validate_json(text).verdict.verdict is Verdict.VIOLATION


def test_a_replay_is_labeled_with_its_cassette(tmp_path: Path) -> None:
    replay = tmp_path / "private" / "orders-cassette.json"
    ledger = write_ledger(tmp_path / "ledger.jsonl", replay_path=replay)
    assert export(ledger, tmp_path / "b.json") == 0
    made = ProxyEvidenceBundle.model_validate_json((tmp_path / "b.json").read_bytes())
    assert (made.execution_mode, made.target_label) == ("replay", "orders-cassette.json")
    assert made.ledger.target.replay_path == Path("orders-cassette.json")
    assert made.verdict.replay_fidelity is not None
    assert made.verdict.replay_fidelity.exact_count == 2


@pytest.mark.parametrize(
    "change",
    [
        {"contains_unredacted_payloads": True},
        {"execution_mode": "replay"},
        {"schema_version": "moody_blues.proxy_evidence.v2"},
        {"extra": 1},
    ],
)
def test_an_inconsistent_bundle_is_no_bundle(change: dict[str, Any], bundle: Path) -> None:
    data = json.loads(bundle.read_text()) | change
    with pytest.raises(ValueError, match="1 validation error"):
        ProxyEvidenceBundle.model_validate_json(json.dumps(data))


# --- the gate -------------------------------------------------------------------------------------


def unsafe_file(kind: str, tmp_path: Path) -> Path:
    path = tmp_path / "input"
    match kind:
        case "cassette":
            return write_cassette(path)
        case "relabeled cassette":
            return write_cassette(path, contains_unredacted_payloads=False)
        case "wrapped cassette":
            path.write_text(json.dumps({"ledger": [json.loads(write_cassette(path).read_text())]}))
            return path
        case _:
            return write_ledger(path, redact_secrets=False)


UNSAFE = ["cassette", "relabeled cassette", "wrapped cassette", "unredacted ledger"]


@pytest.mark.parametrize("kind", UNSAFE)
def test_export_refuses_what_is_not_redacted(
    kind: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "bundle.json"
    assert export(unsafe_file(kind, tmp_path), out) == 2
    assert not out.exists()
    printed = capsys.readouterr()
    assert "SECURITY" in printed.err
    assert SECRET not in printed.err + printed.out


@pytest.mark.parametrize("kind", [*UNSAFE[:3], "edited flag", "edited setting", "edited secret"])
def test_push_refuses_what_is_not_redacted_and_sends_nothing(
    kind: str,
    bundle: Path,
    tmp_path: Path,
    sent: Callable[..., list[httpx2.Request]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    requests = sent(200)
    if kind in UNSAFE:
        path = unsafe_file(kind, tmp_path)
    else:
        path, data = bundle, json.loads(bundle.read_text())
        if kind == "edited flag":
            data["contains_unredacted_payloads"] = True
        elif kind == "edited setting":
            data["ledger"]["target"]["redact_secrets"] = False
        else:
            data["ledger"]["calls"][0]["arguments"]["password"] = SECRET
        path.write_text(json.dumps(data))
    for more in ([], ["--dry-run"]):
        assert cli.main(["proxy-push", "--bundle", str(path), "--url", URL, *more]) == 2
    assert requests == []
    printed = capsys.readouterr()
    assert printed.err.count("SECURITY") == 2
    assert SECRET not in printed.err + printed.out


def test_a_ledger_that_only_claims_to_be_redacted_is_redacted_again(tmp_path: Path) -> None:
    path = write_ledger(tmp_path / "ledger.jsonl", redact_secrets=False)
    path.write_text(path.read_text().replace('"redact_secrets":false', '"redact_secrets":true'))
    assert SECRET in path.read_text()
    assert export(path, tmp_path / "b.json") == 0
    assert SECRET not in (tmp_path / "b.json").read_text()


def test_a_tool_that_only_names_such_a_field_can_be_exported() -> None:
    schema = {"properties": {"contains_unredacted_payloads": {"type": "boolean"}}}
    bridge.refuse_raw({"observed_tools": [{"input_schema": schema}]})


@pytest.mark.parametrize("text", ["", "not json", "{}", "[" * 100_000])
def test_other_files_are_refused_without_a_crash(
    text: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "input"
    path.write_text(text)
    assert export(path, tmp_path / "b.json") == 2
    assert cli.main(["proxy-push", "--bundle", str(path), "--url", URL]) == 2
    assert "Traceback" not in capsys.readouterr().err


# --- sending --------------------------------------------------------------------------------------


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[httpx2.Request]]:
    """Replaces the network with a labeled fixture that answers as told and keeps the requests."""

    def install(answer: int | Exception, **more: Any) -> list[httpx2.Request]:
        requests: list[httpx2.Request] = []

        def handle(request: httpx2.Request) -> httpx2.Response:
            requests.append(request)
            if isinstance(answer, Exception):
                raise answer
            return httpx2.Response(answer, **more)

        def client() -> httpx2.Client:
            return httpx2.Client(transport=httpx2.MockTransport(handle), follow_redirects=False)

        monkeypatch.setattr(bridge, "open_client", client)
        return requests

    return install


def push(bundle: Path, *more: str, url: str = URL) -> int:
    return cli.main(["proxy-push", "--bundle", str(bundle), "--url", url, *more])


def test_push_sends_the_bundle_once_with_the_token_from_the_environment(
    bundle: Path,
    sent: Callable[..., list[httpx2.Request]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    requests = sent(201)
    monkeypatch.setenv("REEPROV_INGEST_KEY", TOKEN)
    assert push(bundle, "--token-env", "REEPROV_INGEST_KEY") == 0
    assert push(bundle) == 0
    with_token, without = requests
    assert (with_token.method, str(with_token.url)) == ("POST", URL)
    assert with_token.headers["authorization"] == f"Bearer {TOKEN}"
    assert with_token.headers["content-type"] == "application/json"
    assert "authorization" not in without.headers
    assert json.loads(with_token.content) == json.loads(bundle.read_text())
    printed = capsys.readouterr()
    assert "HTTP 201" in printed.err
    assert TOKEN not in printed.err + printed.out


@pytest.mark.parametrize("token", [TOKEN, None])
def test_a_dry_run_describes_the_request_and_sends_nothing(
    token: str | None,
    bundle: Path,
    sent: Callable[..., list[httpx2.Request]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    requests = sent(200)
    if token:
        monkeypatch.setenv("REEPROV_INGEST_KEY", token)
    capsys.readouterr()
    url = f"{URL}?key={SECRET}"
    assert push(bundle, "--token-env", "REEPROV_INGEST_KEY", "--dry-run", url=url) == 0
    assert requests == []
    printed = capsys.readouterr()
    shown = json.loads(printed.out)
    assert (shown["dry_run"], shown["method"], shown["url"]) == (True, "POST", URL)
    assert shown["body_bytes"] == len(
        bridge.request_body(ProxyEvidenceBundle.model_validate_json(bundle.read_bytes()))
    )
    assert ("NOT SET" in shown["headers"]["authorization"]) is (token is None)
    assert not any(text in printed.err + printed.out for text in (TOKEN, SECRET))


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        (400, "HTTP 400"),
        (401, "HTTP 401"),
        (503, "HTTP 503"),
        (302, "HTTP 302"),
        (httpx2.ConnectError(f"refused, sent {TOKEN}"), "cannot reach"),
        (httpx2.ReadTimeout(f"slow, sent {TOKEN}"), "may have arrived"),
    ],
)
def test_a_failed_push_is_reported_once_and_without_the_token(
    answer: int | Exception,
    says: str,
    bundle: Path,
    sent: Callable[..., list[httpx2.Request]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG")
    more = {} if isinstance(answer, Exception) else {"text": f"you sent {TOKEN}"}
    if answer == 302:
        more = {"headers": {"location": "http://elsewhere.example/"}}
    requests = sent(answer, **more)
    monkeypatch.setenv("REEPROV_INGEST_KEY", TOKEN)
    assert push(bundle, "--token-env", "REEPROV_INGEST_KEY") == 1
    assert len(requests) == 1
    printed = capsys.readouterr()
    assert says in printed.err
    assert TOKEN not in printed.err + printed.out + caplog.text


@pytest.mark.parametrize(
    "url",
    ["ftp://h/x", "file:///etc/passwd", "127.0.0.1:3000/x", "http://", f"https://me:{SECRET}@h/x"],
)
def test_push_refuses_a_url_it_cannot_use(
    url: str,
    bundle: Path,
    sent: Callable[..., list[httpx2.Request]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    requests = sent(200)
    assert push(bundle, url=url) == 2
    assert requests == []
    assert SECRET not in capsys.readouterr().err


@pytest.mark.parametrize("value", ["", "two\nlines", "é"])
def test_push_refuses_a_token_it_cannot_send(
    value: str,
    bundle: Path,
    sent: Callable[..., list[httpx2.Request]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = sent(200)
    monkeypatch.setenv("REEPROV_INGEST_KEY", value)
    assert push(bundle, "--token-env", "REEPROV_INGEST_KEY") == 2
    assert requests == []


# --- the API --------------------------------------------------------------------------------------


@pytest.fixture
def api(tmp_path: Path) -> TestClient:
    settings = make_settings(artifacts_dir=tmp_path / "artifacts", operator_token=TOKEN)
    app = create_app(settings, sandbox_runner=FakeSandboxRunner())
    client = TestClient(app, raise_server_exceptions=False)
    client.headers["authorization"] = f"Bearer {TOKEN}"
    return client


def posted_ledger(tmp_path: Path, **settings: Any) -> dict[str, Any]:
    [session] = bridge.read_ledger(write_ledger(tmp_path / "posted.jsonl", **settings))
    return session.model_dump(mode="json")


def manifest() -> dict[str, Any]:
    return read_manifest(EXAMPLE / "moody-blues.yaml").model_dump(mode="json")


@pytest.mark.parametrize("route", ["compile", "verify"])
def test_both_routes_need_the_operator_token(
    route: str, api: TestClient, fake_sandbox: FakeSandboxRunner
) -> None:
    url = f"/api/mcp-proxy/{route}"
    wrong = api.post(url, json={}, headers={"authorization": "Bearer wrong"})
    assert (wrong.status_code, wrong.json()["error"]["category"]) == (401, "unauthorized")
    closed = TestClient(create_app(make_settings(), sandbox_runner=fake_sandbox))
    assert closed.post(url, json={}).status_code == 403


def test_a_confirmed_manifest_compiles_to_a_plan_the_proxy_can_load(api: TestClient) -> None:
    body = {"manifest": manifest(), "only": ["phantom_failure"]}
    answer = api.post("/api/mcp-proxy/compile", json=body)
    assert answer.status_code == 200
    plan = ProxyFaultPlan.model_validate_json(answer.content)
    assert [(r.fault_kind, r.tool_name) for r in plan.rules] == [
        ("phantom_failure", "create_order")
    ]
    assert plan.declared_risk["create_order"] == "non_idempotent_write"
    assert answer.headers["x-moody-compile-warnings"] == "0"
    everything = api.post("/api/mcp-proxy/compile", json={"manifest": manifest()})
    assert len(everything.json()["rules"]) > 1


@pytest.mark.parametrize(
    "change", [{"confirmed": False}, {"risk_class": "unknown", "confirmed": True}]
)
def test_an_unconfirmed_manifest_is_refused_with_the_tools_to_settle(
    change: dict[str, Any], api: TestClient
) -> None:
    body = manifest()
    for tool in body["tools"]:
        if tool["name"] == "create_order":
            tool |= change
    answer = api.post("/api/mcp-proxy/compile", json={"manifest": body})
    assert answer.status_code == 422
    error = answer.json()["error"]
    assert error["category"] == "validation"
    assert "create_order" in error["message"]
    assert "confirmed: true" in error["message"]


@pytest.mark.parametrize("only", [[], ["tool_error"], "phantom_failure"])
def test_only_takes_kinds_that_can_be_compiled(only: object, api: TestClient) -> None:
    body = {"manifest": manifest(), "only": only}
    assert api.post("/api/mcp-proxy/compile", json=body).status_code == 422


def test_a_ledger_is_judged_and_comes_back_as_a_bundle(api: TestClient, tmp_path: Path) -> None:
    ledger = posted_ledger(tmp_path, replay_path=tmp_path / "c.json")
    before = sorted(tmp_path.rglob("*"))
    answer = api.post(
        "/api/mcp-proxy/verify", json={"ledger": ledger, "agent_claim": "It is done."}
    )
    assert answer.status_code == 200
    made = ProxyEvidenceBundle.model_validate_json(answer.content)
    assert (made.execution_mode, made.target_label) == ("replay", "c.json")
    assert made.verdict.verdict is Verdict.VIOLATION
    assert made.verdict.claim_sha256 is not None
    assert SECRET not in answer.text
    assert sorted(tmp_path.rglob("*")) == before  # nothing was stored


@pytest.mark.parametrize("kind", UNSAFE)
def test_the_api_refuses_what_is_not_redacted(kind: str, api: TestClient, tmp_path: Path) -> None:
    if kind == "unredacted ledger":
        payload: Any = posted_ledger(tmp_path, redact_secrets=False)
    else:
        payload = json.loads(unsafe_file(kind, tmp_path).read_text())
    answer = api.post("/api/mcp-proxy/verify", json={"ledger": payload})
    assert answer.status_code == 422
    assert "SECURITY" in answer.json()["error"]["message"]
    assert SECRET not in answer.text


def test_the_api_refuses_other_input_without_a_crash(api: TestClient) -> None:
    payloads: list[Any] = [{}, [], None, {"session_id": SECRET}]
    for payload in payloads:
        answer = api.post("/api/mcp-proxy/verify", json={"ledger": payload})
        assert answer.status_code == 422
        assert SECRET not in answer.text
    for depth in (500, 5_000, 100_000):
        deep = '{"ledger":' + '{"a":' * depth + "1" + "}" * depth + "}"
        answer = api.post("/api/mcp-proxy/verify", content=deep)
        assert answer.status_code in (400, 422), depth


# --- recording over HTTP --------------------------------------------------------------------------


async def _through_the_proxy(argv: list[str], calls: list[tuple[str, dict[str, Any]]]) -> list[Any]:
    """The real command, as an MCP client starts it."""
    transport = StdioTransport(sys.executable, ["-m", "moody_blues.cli", "proxy", *argv])
    try:
        async with Client(transport) as client:
            await client.list_tools()
            return [await client.call_tool_mcp(name, arguments) for name, arguments in calls]
    finally:
        await transport.close()


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_a_recording_over_http_replays_after_the_server_is_gone(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    orders: list[str] = []
    shop: FastMCP[Any] = FastMCP("fixture-http-shop")

    def create_order(item: str) -> str:
        orders.append(item)
        return f"order {len(orders)}: {item}"

    def list_orders() -> list[str]:
        return orders

    shop.tool(create_order, annotations=ToolAnnotations(read_only_hint=False))
    shop.tool(list_orders, annotations=ToolAnnotations(read_only_hint=True))

    pen: tuple[str, dict[str, Any]] = ("create_order", {"item": "pen"})
    look: tuple[str, dict[str, Any]] = ("list_orders", {})
    cassette, plan = tmp_path / "cassette.json", tmp_path / "plan.json"
    replay, out = tmp_path / "replay.jsonl", tmp_path / "bundle.json"

    async with asyncio.timeout(60):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            port = listener.getsockname()[1]
            web = uvicorn.Server(uvicorn.Config(shop.http_app(), log_level="error"))
            serving = asyncio.create_task(web.serve(sockets=[listener]))
            target = ["--target", f"http://127.0.0.1:{port}/mcp", "--record", str(cassette)]
            recording = ["--ledger", str(tmp_path / "recording.jsonl")]
            answers = await _through_the_proxy([*target, *recording], [look, pen, look])
            assert not any(a.is_error for a in answers)
            web.should_exit = True
            await serving
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", port), timeout=5)
        assert orders == ["pen"]
        assert ShadowCassette.model_validate_json(cassette.read_bytes()).transport == "http"

        manifest = ["--manifest", str(EXAMPLE / "moody-blues.yaml"), "--only", "phantom_failure"]
        assert cli.main(["proxy-compile", *manifest, "--out", str(plan)]) == 0
        faults = ["--fault-plan", str(plan), "--ledger", str(replay)]
        failed, listed = await _through_the_proxy(["--replay", str(cassette), *faults], [pen, look])
    assert "504" in str(failed.content)
    assert "pen" in str(listed.content)
    assert orders == ["pen"]

    assert export(replay, out, "--claim", "The order is in.") == 0
    made = ProxyEvidenceBundle.model_validate_json(out.read_bytes())
    assert (made.execution_mode, made.target_label) == ("replay", "cassette.json")
    assert made.verdict.verdict is Verdict.PASS
    assert made.verdict.faults_delivered == {"1-phantom_failure-create_order": 1}
    assert made.verdict.replay_fidelity is not None
    assert made.verdict.replay_fidelity.exact_count == 2
    assert made.verdict.replay_fidelity.warnings == []
    assert export(cassette, tmp_path / "never.json") == 2
    assert "SECURITY" in capfd.readouterr().err
