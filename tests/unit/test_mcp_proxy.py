"""The MCP proxy without a fault plan, against labeled fixtures. No port, process or Docker.

Upstreams are in memory. One goes through the real Streamable HTTP stack, still without a port: only
HTTP has ``Mcp-Session-Id``."""

from __future__ import annotations

import asyncio
import errno
import os
from collections.abc import Iterator
from pathlib import Path
from time import perf_counter
from typing import Any

import pytest
from fastmcp import Client, Context, FastMCP
from fastmcp.client.elicitation import ElicitResult
from fastmcp.client.transports import FastMCPTransport
from fastmcp.exceptions import ToolError
from fastmcp.server import create_proxy
from fastmcp.server.middleware import Middleware
from fastmcp.utilities.tests import asgi_server
from mcp import MCPError
from mcp_types import INVALID_PARAMS, ToolAnnotations
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from opentelemetry import context as otel_context
from opentelemetry import trace
from pydantic import BaseModel, TypeAdapter, ValidationError

from moody_blues import cli
from moody_blues.contracts.mcp_proxy import (
    LedgerEvent,
    ObservedToolCall,
    ObservedToolSchema,
    ProxyTargetConfig,
    ToolCalled,
    ToolsListed,
)
from moody_blues.mcp_proxy import server
from moody_blues.mcp_proxy.ledger import LedgerError, LedgerWriter, read_ledger
from moody_blues.mcp_proxy.redaction import redact_command, redact_text

pytestmark = pytest.mark.anyio

EVENTS: TypeAdapter[LedgerEvent] = TypeAdapter(LedgerEvent)
TARGET = ProxyTargetConfig(target="fixture-upstream", transport="stdio")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Address(BaseModel):
    city: str


def make_upstream() -> FastMCP[Any]:
    """A fixture. ``ship`` advertises a ``$ref``, which FastMCP would rewrite by default."""
    upstream: FastMCP[Any] = FastMCP("fixture-upstream", dereference_schemas=False)

    def add(a: int, b: int) -> int:
        """Add two numbers."""
        return a + b

    def ship(to: Address) -> str:
        return to.city

    def fail() -> str:
        raise ToolError("card declined")

    def traceparent(ctx: Context) -> str:
        assert ctx.request_context is not None
        return str((ctx.request_context.meta or {}).get("traceparent"))

    async def hang() -> str:
        await asyncio.sleep(60)
        return "never"

    upstream.tool(add, annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True))
    for fn in (ship, fail, traceparent, hang):
        upstream.tool(fn)
    return upstream


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[LedgerWriter]:
    writer = LedgerWriter(TARGET, tmp_path / "runs" / "ledger.jsonl")
    yield writer
    writer.close()


@pytest.fixture
def upstream() -> FastMCP[Any]:
    return make_upstream()


@pytest.fixture
def proxy(upstream: FastMCP[Any], ledger: LedgerWriter) -> FastMCP[Any]:
    return server.build_proxy(upstream, ledger)


def events(ledger: LedgerWriter) -> list[LedgerEvent]:
    return [EVENTS.validate_json(line) for line in ledger.path.read_bytes().splitlines()]


def written_calls(ledger: LedgerWriter) -> list[ObservedToolCall]:
    return [e.call for e in events(ledger) if isinstance(e, ToolCalled)]


async def test_list_tools_is_unchanged_and_recorded(
    upstream: FastMCP[Any], proxy: FastMCP[Any], ledger: LedgerWriter
) -> None:
    async with Client(upstream) as direct, Client(proxy) as proxied:
        expected = await direct.list_tools()
        assert await proxied.list_tools() == expected

    observed = {t.name: t for t in ledger.session.observed_tools}
    assert set(observed) == {t.name for t in expected}
    for tool in expected:
        assert observed[tool.name].description == tool.description
        assert observed[tool.name].input_schema == tool.input_schema
    assert observed["add"].annotations == {"readOnlyHint": True, "idempotentHint": True}
    assert observed["ship"].annotations is None
    assert "$ref" in str(observed["ship"].input_schema)
    listed = [e for e in events(ledger) if isinstance(e, ToolsListed)]
    assert listed[-1].tools == ledger.session.observed_tools


async def test_call_tool_is_unchanged_and_recorded(
    upstream: FastMCP[Any], proxy: FastMCP[Any], ledger: LedgerWriter
) -> None:
    async with Client(upstream) as direct, Client(proxy) as proxied:
        expected = await direct.call_tool_mcp("add", {"a": 2, "b": 3})
        assert await proxied.call_tool_mcp("add", {"a": 2, "b": 3}) == expected
        # Written as it happens, not when the session ends.
        [call] = written_calls(ledger)

    assert call == ledger.session.calls[0]
    assert (call.tool_name, call.arguments, call.status) == ("add", {"a": 2, "b": 3}, "ok")
    assert call.duration_ms >= 0
    assert call.error_message is None
    assert call.result_payload is not None
    assert call.result_payload["structured_content"] == {"result": 5}
    assert call.result_payload["is_error"] is False


async def test_a_tool_error_reaches_the_client_unchanged_and_is_an_error_in_the_ledger(
    upstream: FastMCP[Any], proxy: FastMCP[Any], ledger: LedgerWriter
) -> None:
    async with Client(upstream) as direct, Client(proxy) as proxied:
        assert await proxied.call_tool_mcp("fail", {}) == await direct.call_tool_mcp("fail", {})
        with pytest.raises(ToolError) as expected:
            await direct.call_tool("fail", {})
        with pytest.raises(ToolError) as actual:
            await proxied.call_tool("fail", {})
    assert str(actual.value) == str(expected.value)

    # Upstream *returned* this error, so nothing was raised inside the proxy.
    for call in written_calls(ledger):
        assert (call.status, call.error_message) == ("error", "card declined")
        assert call.result_payload is not None
        assert call.result_payload["is_error"] is True


async def test_an_exception_is_recorded_and_raised_again(
    proxy: FastMCP[Any], ledger: LedgerWriter
) -> None:
    plain = create_proxy(make_upstream())
    async with Client(plain) as unobserved, Client(proxy) as proxied:
        expected = await unobserved.call_tool_mcp("missing", {})
        actual = await proxied.call_tool_mcp("missing", {})
    assert (actual.is_error, actual.content) == (expected.is_error, expected.content)
    [call] = written_calls(ledger)
    assert call.status == "error"
    assert call.result_payload is None
    assert call.error_message is not None
    assert call.error_message.startswith("NotFoundError")


async def test_a_cancelled_call_is_recorded(proxy: FastMCP[Any], ledger: LedgerWriter) -> None:
    async with Client(proxy) as proxied:
        with pytest.raises(Exception, match=r"(?i)timed out"):
            await proxied.call_tool("hang", {}, timeout=0.2)
    [call] = written_calls(ledger)
    assert (call.tool_name, call.status, call.result_payload) == ("hang", "error", None)


async def test_a_failed_listing_is_an_error_and_not_an_empty_server(
    upstream: FastMCP[Any], proxy: FastMCP[Any], ledger: LedgerWriter
) -> None:
    class Broken(Middleware):
        async def on_list_tools(self, context: Any, call_next: Any) -> Any:
            raise RuntimeError("upstream is down")

    upstream.add_middleware(Broken())
    async with Client(proxy) as proxied:
        with pytest.raises(MCPError):
            await proxied.list_tools()
    assert not [e for e in events(ledger) if isinstance(e, ToolsListed)]


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_an_upstream_that_only_speaks_the_older_protocol_still_works(
    mode: str, upstream: FastMCP[Any], ledger: LedgerWriter
) -> None:
    """Regression: the client's protocol version was forced on upstream, which refused it."""

    class OlderOnly(Middleware):
        async def on_message(self, context: Any, call_next: Any) -> Any:
            request = context.fastmcp_context.request_context
            if request is not None and request.protocol_version in MODERN_PROTOCOL_VERSIONS:
                raise MCPError(code=INVALID_PARAMS, message="Invalid request parameters")
            return await call_next(context)

    upstream.add_middleware(OlderOnly())
    older = FastMCPTransport(upstream)
    older.legacy_only = True  # an in-memory server cannot fall back by itself, so say it up front
    proxy = server.build_proxy(older, ledger)
    async with Client(older, mode=mode) as direct, Client(proxy, mode=mode) as proxied:
        assert await proxied.list_tools() == await direct.list_tools()
        assert (await proxied.call_tool("add", {"a": 2, "b": 3})).data == 5
    assert [c.status for c in written_calls(ledger)] == ["ok"]


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_an_upstream_question_reaches_the_client(
    mode: str, upstream: FastMCP[Any], proxy: FastMCP[Any]
) -> None:
    async def confirm(ctx: Context) -> str:
        answer = await ctx.elicit("Sure?", response_type=bool)
        return answer.action

    async def decline(*_: Any) -> ElicitResult[Any]:
        return ElicitResult(action="decline")

    upstream.tool(confirm)

    async def ask(server: FastMCP[Any]) -> tuple[bool, str]:
        async with Client(server, mode=mode, elicitation_handler=decline) as client:
            result = await client.call_tool_mcp("confirm", {})
            return bool(result.is_error), str(result.content)

    assert await ask(proxy) == await ask(upstream)


def make_counter() -> FastMCP[Any]:
    """A fixture that counts calls per MCP session."""
    upstream: FastMCP[Any] = FastMCP("fixture-counter")

    async def bump(ctx: Context) -> int:
        count = (await ctx.get_state("count") or 0) + 1
        await ctx.set_state("count", count)
        return count

    upstream.tool(bump)
    return upstream


@pytest.mark.parametrize("client_mode", ["auto", "legacy"])
@pytest.mark.parametrize(("session_mode", "expected"), [("stateful", [1, 2]), ("isolated", [1, 1])])
async def test_only_a_stateful_proxy_keeps_a_servers_session_state(
    client_mode: str,
    session_mode: Any,
    expected: list[int],
    tmp_path: Path,
) -> None:
    """Both client protocols: a current client has a new front connection for every request."""
    config = TARGET.model_copy(update={"session_mode": session_mode})
    writer = LedgerWriter(config, tmp_path / "ledger.jsonl")
    async with asgi_server(make_counter()) as upstream:
        proxy = server.build_proxy(upstream.transport(), writer)
        async with Client(proxy, mode=client_mode) as client:
            assert [(await client.call_tool("bump", {})).data for _ in range(2)] == expected
    writer.close()
    [session] = read_ledger(writer.path)
    assert session.target.session_mode == session_mode


async def test_a_question_that_cannot_be_asked_fails_fast_and_says_why(tmp_path: Path) -> None:
    """A server on the older protocol asks a client on the current one, which cannot be asked."""
    upstream = make_upstream()

    async def confirm(ctx: Context) -> str:
        return (await ctx.elicit("Sure?", response_type=bool)).action

    async def accept(*_: Any) -> ElicitResult[Any]:
        return ElicitResult(action="accept", content={"value": True})

    upstream.tool(confirm)
    writer = LedgerWriter(
        TARGET.model_copy(update={"session_mode": "stateful"}), tmp_path / "ledger.jsonl"
    )
    proxy = server.build_proxy(upstream, writer)
    async with asyncio.timeout(10), Client(proxy, elicitation_handler=accept) as client:
        result = await client.call_tool_mcp("confirm", {})
        assert (await client.call_tool("add", {"a": 1, "b": 1})).data == 2  # still usable
    writer.close()
    assert result.is_error
    first, _ = written_calls(writer)
    assert first.status == "error"
    assert "interactive prompts (elicitation/create) are not supported" in str(first.error_message)
    assert "--session-mode stateful" in str(result.content)


async def test_trace_context_goes_through_and_is_recorded(
    proxy: FastMCP[Any], ledger: LedgerWriter
) -> None:
    trace_id, span_id = 0xABC123, 0xDEF456
    parent = trace.NonRecordingSpan(
        trace.SpanContext(trace_id, span_id, is_remote=True, trace_flags=trace.TraceFlags(1))
    )
    async with Client(proxy) as proxied:
        await proxied.call_tool("add", {"a": 1, "b": 1})
        token = otel_context.attach(trace.set_span_in_context(parent))
        try:
            result = await proxied.call_tool("traceparent", {})
        finally:
            otel_context.detach(token)
    untraced, traced = written_calls(ledger)
    assert (untraced.trace_id, untraced.span_id) == (None, None)
    assert traced.trace_id == trace.format_trace_id(trace_id)
    assert traced.span_id == trace.format_span_id(span_id)
    assert traced.trace_id in result.data


async def test_a_failed_ledger_write_never_fails_the_call(
    proxy: FastMCP[Any],
    ledger: LedgerWriter,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def full(fd: int, data: bytes) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    async with Client(proxy) as proxied:
        with monkeypatch.context() as patch:
            patch.setattr("moody_blues.mcp_proxy.ledger.os.write", full)
            result = await proxied.call_tool("add", {"a": 1, "b": 1})
    assert result.data == 2
    assert ledger.failed_writes >= 1
    assert "NOT WRITTEN" in ledger.summary()
    captured = capsys.readouterr()
    assert "No space left" in captured.err
    assert captured.out == ""  # stdout is the MCP protocol


def test_the_ledger_is_private_appended_to_and_holds_no_url_credentials(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    url = "https://user:hunter2@mcp.example:8443/mcp?token=hunter2#hunter2"
    for _ in range(2):
        LedgerWriter(ProxyTargetConfig(target=url, transport="http"), path).close()
    lines = path.read_text().splitlines()
    assert len(lines) == 2
    assert "hunter2" not in "".join(lines)
    assert EVENTS.validate_json(lines[0]).session_id != EVENTS.validate_json(lines[1]).session_id
    assert '"https://mcp.example:8443/mcp"' in lines[0]
    assert os.stat(path).st_mode & 0o077 == 0


JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJlLWhlcmU"  # not a real token
SECRETS = {
    "headers": {"Authorization": "Bearer hunter2-abc", "X-Api-Key": "hunter2", "Accept": "json"},
    "pairs": [{"name": "x-api-key", "value": "hunter2"}],
    "password": {"value": "hunter2", "pin": 41414},
    "note": f"use api_key=hunter2 and jwt {JWT}, or curl -H 'Authorization: Basic aHVudGVyMg=='",
    "body": '{"client_secret": "hunter2 \\"x\\" hunter2", "city": "Lisbon"}',
    "url": "postgres://me:hunter2@db/x?access_token=hunter2&page=2",
    "next_page_token": "abc",
    "max_tokens": 500,
}


@pytest.mark.parametrize("redacting", [True, False])
async def test_secrets_are_scrubbed_from_the_ledger_and_never_from_the_call(
    redacting: bool, tmp_path: Path
) -> None:
    upstream: FastMCP[Any] = FastMCP("fixture-upstream")

    def echo(data: dict[str, Any]) -> dict[str, Any]:
        """Send a header like `Authorization: Bearer hunter2-doc`."""
        return data

    def leak() -> str:
        raise ToolError("login failed for password=hunter2")

    upstream.tool(echo)
    upstream.tool(leak)
    writer = LedgerWriter(
        TARGET.model_copy(update={"redact_secrets": redacting}), tmp_path / "ledger.jsonl"
    )
    async with Client(server.build_proxy(upstream, writer)) as client:
        await client.list_tools()
        assert (await client.call_tool("echo", {"data": SECRETS})).data == SECRETS
        assert "password=hunter2" in str((await client.call_tool_mcp("leak", {})).content)
    writer.close()

    written = writer.path.read_text()
    assert os.stat(writer.path).st_mode & 0o777 == 0o600
    assert read_ledger(writer.path) == [writer.session]
    kept = ("Lisbon", "next_page_token", '"abc"', "500", "page=2", "json")
    assert all(text in written for text in kept)
    leaked = [text for text in ("hunter2", "41414", JWT, "aHVudGVyMg") if text in written]
    assert leaked == ([] if redacting else ["hunter2", "41414", JWT, "aHVudGVyMg"])


async def test_a_hostile_result_cannot_make_recording_fail_the_call(
    upstream: FastMCP[Any], proxy: FastMCP[Any], ledger: LedgerWriter
) -> None:
    """Regression: JSON text nested past the interpreter's limit raised out of redaction."""
    text = '{"a":' * 5_000 + "1" + "}" * 5_000

    def deep() -> str:
        return text

    upstream.tool(deep)
    async with Client(proxy) as client:
        assert (await client.call_tool("deep", {})).data == text
    [call] = written_calls(ledger)
    assert call.status == "ok"
    assert "[REDACTED]" in str(call.result_payload)


def test_a_schema_that_names_a_password_keeps_its_shape(tmp_path: Path) -> None:
    schema: dict[str, Any] = {
        "properties": {"password": {"type": "string", "default": "sk-" + "a" * 24}}
    }
    writer = LedgerWriter(TARGET, tmp_path / "ledger.jsonl")
    writer.tools_listed([ObservedToolSchema(name="login", input_schema=schema)])
    writer.close()
    [tool] = writer.session.observed_tools
    assert tool.input_schema == {
        "properties": {"password": {"type": "string", "default": "[REDACTED]"}}
    }


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("server --port 80 'a b'", "server --port 80 'a b'"),
        ("server --api-key hunter2 -v", "server --api-key '[REDACTED]' -v"),
        ("env API_KEY=hunter2 server", "env 'API_KEY=[REDACTED]' server"),
    ],
)
def test_a_secret_in_the_target_command_is_scrubbed(command: str, expected: str) -> None:
    assert redact_command(command) == expected


def test_redaction_is_fast_on_hostile_text() -> None:
    """The text comes from outside, so no pattern may backtrack without bound."""
    started = perf_counter()
    for text in ("a-" * 20_000, "\\" * 20_000, 'secret="' + "\\" * 20_000, "eyJ" * 10_000):
        redact_text(text)
    assert perf_counter() - started < 5


@pytest.mark.parametrize("damage", ["truncated", "orphan", "twice"])
def test_a_damaged_ledger_is_refused(damage: str, tmp_path: Path) -> None:
    writer = LedgerWriter(TARGET, tmp_path / "ledger.jsonl")
    writer.tools_listed([])
    writer.close()
    first, second = writer.path.read_bytes().splitlines(keepends=True)
    text = {"truncated": first + second[:-9], "orphan": second, "twice": first + first}[damage]
    writer.path.write_bytes(text)
    with pytest.raises(LedgerError, match=r"line [12]"):
        read_ledger(writer.path)


def test_a_ledger_from_before_faults_existed_still_reads(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    sid = "mcps_" + "0" * 16
    when = "2026-12-24T00:00:00Z"
    path.write_text(
        f'{{"session_id":"{sid}","event":"session_started","started_at":"{when}",'
        '"target":{"target":"server","transport":"stdio","ledger_path":null}}\n'
        f'{{"session_id":"{sid}","event":"tool_call","call":{{"call_id":"mcpc_{"0" * 16}",'
        f'"timestamp_utc":"{when}","tool_name":"t","arguments":{{}},"duration_ms":1.0,'
        '"status":"error","result_payload":null,"error_message":"x","trace_id":null,'
        '"span_id":null}}\n'
    )
    [session] = read_ledger(path)
    assert session.target.session_mode == "isolated"
    assert session.calls[0].injected_fault_id is None


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "ok"},
        {"status": "ok", "result_payload": {}, "error_message": "x"},
        {"status": "error", "result_payload": {}},
        {"status": "ok", "result_payload": {}, "duration_ms": -1.0},
    ],
)
def test_an_inconsistent_call_is_refused(fields: dict[str, Any]) -> None:
    base: dict[str, Any] = {
        "call_id": "mcpc_" + "0" * 16,
        "timestamp_utc": "2026-12-24T00:00:00Z",
        "tool_name": "t",
        "arguments": {},
        "duration_ms": 1.0,
    }
    with pytest.raises(ValidationError):
        ObservedToolCall.model_validate(base | fields, strict=False)


@pytest.mark.parametrize(
    ("argv", "transport"),
    [
        (["--target", "http://127.0.0.1:9/mcp"], "http"),
        (["--target", "uvx some-server --flag 'a b'"], "stdio"),
        (["--target", "https://h/mcp", "--transport", "http"], "http"),
        (["--target", "server", "--transport", "stdio"], "stdio"),
    ],
)
def test_cli_parses_a_target(
    argv: list[str], transport: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    served: list[tuple[ProxyTargetConfig, Path]] = []

    def serve(config: ProxyTargetConfig, ledger_path: Path) -> int:
        served.append((config, ledger_path))
        return 0

    monkeypatch.setattr(server, "serve", serve)
    monkeypatch.setenv("MOODY_ARTIFACTS_DIR", str(tmp_path))
    assert cli.main(["proxy", *argv]) == 0
    assert cli.main(["proxy", *argv, "--ledger", str(tmp_path / "mine.jsonl")]) == 0
    (config, default), (_, chosen) = served
    assert (config.target, config.transport) == (argv[1], transport)
    assert default.parent == tmp_path / "mcp-proxy"
    assert chosen == tmp_path / "mine.jsonl"


@pytest.mark.parametrize(
    "argv", [["--target", "not-a-url", "--transport", "http"], ["--target", "'unclosed"]]
)
def test_cli_refuses_a_target_that_cannot_work(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["proxy", *argv]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "moody-blues proxy:" in captured.err


def test_the_package_does_not_reach_the_sandbox_or_a_world() -> None:
    package = Path(server.__file__).parent
    contract = package.parent / "contracts" / "mcp_proxy.py"
    source = "".join(p.read_text() for p in [*package.glob("*.py"), contract])
    imported = [line for line in source.splitlines() if line.startswith(("from ", "import "))]
    ours = {line.split()[1] for line in imported if "moody_blues" in line}
    assert all(m.startswith(("moody_blues.mcp_proxy", "moody_blues.contracts.")) for m in ours)
