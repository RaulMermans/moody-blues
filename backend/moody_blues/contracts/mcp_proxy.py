"""Contracts for the observational MCP proxy: its target, and what it saw.

Everything recorded here was written by an MCP client or server outside this repository. It is
untrusted data: never instructions, and never evidence for a verdict.
"""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit, urlunsplit

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    model_validator,
)

ProxyTransport = Literal["stdio", "http"]
CallStatus = Literal["ok", "error"]

SessionId = Annotated[str, StringConstraints(pattern=r"^mcps_[0-9a-f]{16}$")]
CallId = Annotated[str, StringConstraints(pattern=r"^mcpc_[0-9a-f]{16}$")]
TraceId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
SpanId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]


class _Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class ProxyTargetConfig(_Contract):
    """The upstream MCP server. ``transport`` is how the proxy reaches it, not how it is served."""

    target: str = Field(min_length=1)
    transport: ProxyTransport
    ledger_path: Path | None = None

    @model_validator(mode="after")
    def _target_fits_transport(self) -> Self:
        if self.transport == "http":
            url = urlsplit(self.target)
            if url.scheme not in {"http", "https"} or not url.hostname:
                raise ValueError("an http target must be an http:// or https:// URL")
        elif not self.command():
            raise ValueError("a stdio target must be a command")
        return self

    @classmethod
    def from_cli(
        cls, target: str, transport: ProxyTransport | None, ledger_path: Path | None
    ) -> Self:
        """Without an explicit transport, a URL is ``http`` and anything else is a command."""
        is_url = target.lower().startswith(("http://", "https://"))
        return cls(
            target=target,
            transport=transport or ("http" if is_url else "stdio"),
            ledger_path=ledger_path,
        )

    def command(self) -> list[str]:
        """The stdio argv. Split like a shell would, but no shell ever runs it."""
        return shlex.split(self.target)

    def redacted(self) -> Self:
        """For the ledger: a URL loses its userinfo, query and fragment, where tokens travel."""
        if self.transport != "http":
            return self
        url = urlsplit(self.target)
        host = url.netloc.rpartition("@")[2]
        return self.model_copy(update={"target": urlunsplit((url.scheme, host, url.path, "", ""))})


class ObservedToolSchema(_Contract):
    """One tool as the upstream server advertised it."""

    name: str
    description: str | None = None
    input_schema: dict[str, JsonValue]
    # Wire names, as sent: readOnlyHint, destructiveHint, idempotentHint, openWorldHint, title.
    # Hints from the server about itself, not facts.
    annotations: dict[str, JsonValue] | None = None


class ObservedToolCall(_Contract):
    """One ``tools/call``, written once its outcome is known."""

    call_id: CallId
    timestamp_utc: AwareDatetime  # when the proxy received the call
    tool_name: str
    arguments: dict[str, JsonValue]
    duration_ms: float = Field(ge=0)
    status: CallStatus
    # A tool that fails usually *returns* a result marked ``is_error``. That is status "error" with
    # both fields set. Only a raised exception leaves no payload.
    result_payload: dict[str, JsonValue] | None = None
    error_message: str | None = None
    trace_id: TraceId | None = None
    span_id: SpanId | None = None

    @model_validator(mode="after")
    def _outcome_is_consistent(self) -> Self:
        if self.status == "ok" and (self.result_payload is None or self.error_message is not None):
            raise ValueError("an ok call has a result_payload and no error_message")
        if self.status == "error" and self.error_message is None:
            raise ValueError("a failed call has an error_message")
        return self


class ProxySessionLedger(_Contract):
    """Everything one proxy process observed. ``observed_tools`` is the latest listing."""

    session_id: SessionId
    target: ProxyTargetConfig
    started_at: AwareDatetime
    observed_tools: list[ObservedToolSchema] = Field(default_factory=list[ObservedToolSchema])
    calls: list[ObservedToolCall] = Field(default_factory=list[ObservedToolCall])


# --- the JSONL file: one event per line --------------------------------------------------------


class _Event(_Contract):
    session_id: SessionId


class SessionStarted(_Event):
    event: Literal["session_started"] = "session_started"
    started_at: AwareDatetime
    target: ProxyTargetConfig


class ToolsListed(_Event):
    event: Literal["tools_listed"] = "tools_listed"
    timestamp_utc: AwareDatetime
    tools: list[ObservedToolSchema]


class ToolCalled(_Event):
    event: Literal["tool_call"] = "tool_call"
    call: ObservedToolCall


LedgerEvent = Annotated[SessionStarted | ToolsListed | ToolCalled, Field(discriminator="event")]
