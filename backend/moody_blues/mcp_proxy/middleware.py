"""Observes ``tools/list`` and ``tools/call``.

Without a fault plan it returns and raises exactly what upstream did. With one, ``chaos.py`` decides
what the client is told, and both that and what upstream really did are recorded.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from time import perf_counter
from typing import cast
from uuid import uuid4

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import Tool, ToolResult
from mcp_types import CallToolRequestParams, ListToolsRequest
from opentelemetry import trace
from pydantic import JsonValue
from pydantic_core import to_jsonable_python

from moody_blues.contracts.mcp_proxy import ObservedToolCall, ObservedToolSchema
from moody_blues.mcp_proxy.cassette import CassetteRecorder, ReplayNote, take_replay_meta
from moody_blues.mcp_proxy.chaos import CallTrace, FaultInjector, error_text
from moody_blues.mcp_proxy.ledger import LedgerWriter
from moody_blues.mcp_proxy.redaction import cap_depth


def _json_object(value: object) -> dict[str, JsonValue]:
    """A detached JSON copy, so nothing downstream can change what was recorded."""
    return cast("dict[str, JsonValue]", to_jsonable_python(value, by_alias=True))


def _capped_object(value: Mapping[str, object] | None) -> dict[str, JsonValue]:
    """The same for what may nest too deep to convert, or to read back."""
    return _json_object(cap_depth(cast(JsonValue, value or {})))


def _recorded_result(result: ToolResult) -> dict[str, JsonValue]:
    deep = {"structured_content": result.structured_content, "meta": result.meta}
    capped = {name: None if v is None else _capped_object(v) for name, v in deep.items()}
    return _json_object(result.model_copy(update=capped))


def _observed_tool(tool: Tool) -> ObservedToolSchema:
    hints = tool.annotations
    return ObservedToolSchema(
        name=tool.name,
        description=tool.description,
        input_schema=_json_object(tool.parameters),
        annotations=None
        if hints is None
        else hints.model_dump(mode="json", by_alias=True, exclude_none=True),
        output_schema=None if tool.output_schema is None else _json_object(tool.output_schema),
    )


class ObservationMiddleware(Middleware):
    def __init__(
        self,
        ledger: LedgerWriter,
        chaos: FaultInjector | None = None,
        recorder: CassetteRecorder | None = None,
    ) -> None:
        self._ledger = ledger
        self._chaos = chaos
        self._recorder = recorder

    async def on_list_tools(
        self,
        context: MiddlewareContext[ListToolsRequest],
        call_next: CallNext[ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        observed = [_observed_tool(tool) for tool in tools]
        self._ledger.tools_listed(observed)
        if self._recorder:
            self._recorder.tools_seen(observed)
        return tools

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        call_id = f"mcpc_{uuid4().hex[:16]}"
        timestamp = datetime.now(UTC)
        name = context.message.name
        given = cast("dict[str, JsonValue]", context.message.arguments or {})
        arguments = _capped_object(given)
        # FastMCP opens the span and carries W3C trace context upstream. With no OpenTelemetry SDK
        # this is a no-op span, which still holds the client's own trace context if it sent one.
        span = trace.get_current_span()
        span.set_attribute("moody_blues.proxy.call_id", call_id)
        span.set_attribute("moody_blues.proxy.session_id", self._ledger.session.session_id)
        ids = span.get_span_context()
        started = perf_counter()
        actual = CallTrace()
        replaying = self._ledger.config.replay_path is not None
        note: ReplayNote | None = None
        replayed_upstream_error = False

        async def upstream() -> ToolResult:
            nonlocal note, replayed_upstream_error
            result = await call_next(context)
            if replaying:
                result, note, replayed_upstream_error = take_replay_meta(result)
            return result

        def record(result: ToolResult | None, error: str | None) -> None:
            match = None if note == "invalid_arguments" else note
            if replaying and actual.upstream_executed and note is None:
                match = "miss"  # it reached the replay and got nothing recorded: an unknown tool
            self._ledger.tool_called(
                ObservedToolCall(
                    call_id=call_id,
                    timestamp_utc=timestamp,
                    tool_name=name,
                    arguments=arguments,
                    duration_ms=(perf_counter() - started) * 1000,
                    status="ok" if error is None else "error",
                    result_payload=None if result is None else _recorded_result(result),
                    error_message=error,
                    trace_id=trace.format_trace_id(ids.trace_id) if ids.is_valid else None,
                    span_id=trace.format_span_id(ids.span_id) if ids.is_valid else None,
                    injected_fault_id=actual.fault_id,
                    injected_fault_kind=actual.fault_kind,
                    upstream_executed=actual.upstream_executed,
                    upstream_status=actual.upstream_status,
                    # Only where the client was told something else.
                    upstream_result_payload=None
                    if actual.fault_id is None or actual.upstream_result is None
                    else _recorded_result(actual.upstream_result),
                    upstream_error_message=None
                    if actual.fault_id is None
                    else actual.upstream_error,
                    injected_canary=actual.canary,
                    replay_match_kind=match,
                    replay_invalid_arguments=note == "invalid_arguments",
                    replay_upstream_error=replayed_upstream_error,
                )
            )

        server = context.fastmcp_context
        if server is None:  # FastMCP sets it for every request
            raise RuntimeError("the proxy was called outside a FastMCP request")
        try:
            if self._recorder and not self._recorder.knows(name):
                # The client may call without listing. This is the lookup the call makes anyway.
                tool = await server.fastmcp.get_tool(name)
                self._recorder.tools_seen([_observed_tool(tool)] if tool else [])
            if self._chaos is None:
                result = await actual.forward(upstream)
            else:
                result = await self._chaos.call(
                    actual,
                    name,
                    given,
                    await server.fastmcp.get_tool(name),
                    upstream,
                )
        except BaseException as exc:  # cancellation too: the call may have been applied upstream
            record(None, f"{type(exc).__name__}: {exc}")
            if self._recorder and actual.upstream_executed:
                self._recorder.failed(name, given, exc)
            raise
        record(result, error_text(result) if result.is_error else None)
        if self._recorder:
            self._recorder.answered(name, given, result)
        return result
