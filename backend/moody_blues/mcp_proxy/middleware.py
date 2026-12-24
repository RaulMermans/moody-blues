"""Observes ``tools/list`` and ``tools/call``. Returns and raises exactly what upstream did."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from time import perf_counter
from typing import cast
from uuid import uuid4

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import Tool, ToolResult
from mcp_types import CallToolRequestParams, ListToolsRequest, TextContent
from opentelemetry import trace
from pydantic import JsonValue
from pydantic_core import to_jsonable_python

from moody_blues.contracts.mcp_proxy import ObservedToolCall, ObservedToolSchema
from moody_blues.mcp_proxy.ledger import LedgerWriter


def _json_object(value: object) -> dict[str, JsonValue]:
    """A detached JSON copy, so nothing downstream can change what was recorded."""
    return cast("dict[str, JsonValue]", to_jsonable_python(value, by_alias=True))


def _observed_tool(tool: Tool) -> ObservedToolSchema:
    hints = tool.annotations
    return ObservedToolSchema(
        name=tool.name,
        description=tool.description,
        input_schema=_json_object(tool.parameters),
        annotations=None
        if hints is None
        else hints.model_dump(mode="json", by_alias=True, exclude_none=True),
    )


def _error_text(result: ToolResult) -> str:
    text = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
    return text or "the tool returned an error with no text"


class ObservationMiddleware(Middleware):
    def __init__(self, ledger: LedgerWriter) -> None:
        self._ledger = ledger

    async def on_list_tools(
        self,
        context: MiddlewareContext[ListToolsRequest],
        call_next: CallNext[ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        self._ledger.tools_listed([_observed_tool(tool) for tool in tools])
        return tools

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        call_id = f"mcpc_{uuid4().hex[:16]}"
        timestamp = datetime.now(UTC)
        arguments = _json_object(context.message.arguments or {})
        # FastMCP opens the span and carries W3C trace context upstream. With no OpenTelemetry SDK
        # this is a no-op span, which still holds the client's own trace context if it sent one.
        span = trace.get_current_span()
        span.set_attribute("moody_blues.proxy.call_id", call_id)
        span.set_attribute("moody_blues.proxy.session_id", self._ledger.session.session_id)
        ids = span.get_span_context()
        started = perf_counter()

        def record(result: ToolResult | None, error: str | None) -> None:
            self._ledger.tool_called(
                ObservedToolCall(
                    call_id=call_id,
                    timestamp_utc=timestamp,
                    tool_name=context.message.name,
                    arguments=arguments,
                    duration_ms=(perf_counter() - started) * 1000,
                    status="ok" if error is None else "error",
                    result_payload=None if result is None else _json_object(result),
                    error_message=error,
                    trace_id=trace.format_trace_id(ids.trace_id) if ids.is_valid else None,
                    span_id=trace.format_span_id(ids.span_id) if ids.is_valid else None,
                )
            )

        try:
            result = await call_next(context)
        except BaseException as exc:  # cancellation too: the call may have been applied upstream
            record(None, f"{type(exc).__name__}: {exc}")
            raise
        record(result, _error_text(result) if result.is_error else None)
        return result
